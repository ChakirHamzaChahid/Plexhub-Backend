"""Pure async HTTP client for Jellyfin REST API (unified download source).

Secrets invariant:
  - `password` and `access_token` are NEVER logged or interpolated into URLs.
  - `access_token` is sent exclusively in the `X-Emby-Token` header.
  - Raised `JellyfinApiError` carries a bounded, secret-free message built by
    this module (`raise ... from None`).
"""
from __future__ import annotations

import asyncio
import logging
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Optional
from urllib.parse import urlparse

import httpx

from app.config import settings

logger = logging.getLogger("plexhub.jellyfin_api")

_PAGE_SIZE = 500
_RETRY_DELAYS = (1, 2, 4)
_RETRYABLE = (httpx.TimeoutException, httpx.ConnectError, httpx.RemoteProtocolError)
_RETRYABLE_STATUSES = (429, 502, 503, 504)
_EMBY_AUTH_HEADER = (
    'MediaBrowser Client="PlexHub", Device="PlexHub-Backend", '
    'DeviceId="plexhub-backend", Version="1.0.0"'
)
_FRACTIONAL_RE = re.compile(r"(\.\d{6})\d+")


class JellyfinApiError(Exception):
    """Non-recoverable Jellyfin API failure (secret-free message).

    ``status_code`` carries the upstream HTTP status when the failure came
    from an HTTP response (``None`` for transport errors / local validation),
    so callers can detect an expired token (401) without parsing the message.
    """

    def __init__(self, message: str = "", status_code: Optional[int] = None) -> None:
        super().__init__(message)
        self.status_code = status_code


def is_unauthorized(exc: BaseException) -> bool:
    """True when *exc* is a Jellyfin 401 (expired/revoked token)."""
    return isinstance(exc, JellyfinApiError) and (
        exc.status_code == 401 or "HTTP 401" in str(exc)
    )


@dataclass(frozen=True)
class JellyfinAuthResult:
    access_token: str
    user_id: str
    server_id: str
    server_name: str


def normalize_base_url(raw_url: str) -> str:
    """Validate and normalize a Jellyfin base URL (http/https, no trailing slash)."""
    url = (raw_url or "").strip().rstrip("/")
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise JellyfinApiError("URL Jellyfin invalide (http:// ou https:// requis)")
    if parsed.username or parsed.password:
        raise JellyfinApiError("URL Jellyfin invalide (ne pas inclure d'identifiants dans l'URL)")
    return url


def parse_provider_ids(item: dict) -> dict[str, Optional[str]]:
    """Extract `{imdb_id, tmdb_id, tvdb_id}` from a Jellyfin item's `ProviderIds`."""
    out: dict[str, Optional[str]] = {"imdb_id": None, "tmdb_id": None, "tvdb_id": None}
    if not isinstance(item, dict):
        return out
    pids = item.get("ProviderIds")
    if not isinstance(pids, dict):
        return out
    lowered = {str(k).lower(): v for k, v in pids.items() if v not in (None, "")}
    raw_imdb = lowered.get("imdb")
    if raw_imdb:
        s = str(raw_imdb).strip()
        if s.isdigit():
            s = f"tt{s}"
        if s:
            out["imdb_id"] = s
    raw_tmdb = lowered.get("tmdb")
    if raw_tmdb:
        s = str(raw_tmdb).strip()
        if s:
            out["tmdb_id"] = s
    raw_tvdb = lowered.get("tvdb")
    if raw_tvdb:
        s = str(raw_tvdb).strip()
        if s:
            out["tvdb_id"] = s
    return out


def parse_date_created_ms(raw: Any) -> Optional[int]:
    """Parse Jellyfin ISO-8601 `DateCreated` into epoch milliseconds."""
    if not raw or not isinstance(raw, str):
        return None
    s = raw.strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    s = _FRACTIONAL_RE.sub(r"\1", s)
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return int(dt.timestamp() * 1000)


def extract_media_info(item: dict) -> dict[str, Any]:
    """Extract video/audio/container/size/duration fields from a Jellyfin item."""
    info: dict[str, Any] = {
        "height": None,
        "width": None,
        "video_codec": None,
        "audio_codec": None,
        "container": None,
        "bitrate": None,
        "media_source_id": None,
        "part_size": None,
        "duration_ms": None,
    }
    if not isinstance(item, dict):
        return info

    ticks = item.get("RunTimeTicks")
    if isinstance(ticks, (int, float)) and ticks > 0:
        info["duration_ms"] = int(ticks // 10_000)

    sources = item.get("MediaSources")
    if not isinstance(sources, list) or not sources:
        return info

    src = next((s for s in sources if isinstance(s, dict)), None)
    if src is None:
        return info

    info["media_source_id"] = str(src.get("Id") or "") or None
    container = src.get("Container")
    if isinstance(container, str) and container.strip():
        info["container"] = container.split(",")[0].strip().lower()
    size = src.get("Size")
    if isinstance(size, int) and size > 0:
        info["part_size"] = size
    bitrate = src.get("Bitrate")
    if isinstance(bitrate, int) and bitrate > 0:
        info["bitrate"] = bitrate
    if info["duration_ms"] is None:
        src_ticks = src.get("RunTimeTicks")
        if isinstance(src_ticks, (int, float)) and src_ticks > 0:
            info["duration_ms"] = int(src_ticks // 10_000)

    streams = src.get("MediaStreams")
    if isinstance(streams, list):
        for st in streams:
            if not isinstance(st, dict):
                continue
            stype = st.get("Type")
            if stype == "Video" and info["video_codec"] is None:
                info["video_codec"] = st.get("Codec") or None
                h = st.get("Height")
                w = st.get("Width")
                if isinstance(h, int) and h > 0:
                    info["height"] = h
                if isinstance(w, int) and w > 0:
                    info["width"] = w
            elif stype == "Audio" and info["audio_codec"] is None:
                info["audio_codec"] = st.get("Codec") or None

    return info


class JellyfinApiService:
    """Async Jellyfin REST client with retry/backoff and strict secret hygiene."""

    def __init__(self) -> None:
        self._client: Optional[httpx.AsyncClient] = None

    def _get_client(self) -> httpx.AsyncClient:
        if self._client is None or self._client.is_closed:
            timeout = float(getattr(settings, "JELLYFIN_PROBE_TIMEOUT", 10) or 10)
            self._client = httpx.AsyncClient(
                timeout=httpx.Timeout(connect=timeout, read=30.0, write=10.0, pool=10.0),
                # The base URL comes from admin input and requests carry the
                # `X-Emby-Token` / credentials: never follow a redirect blindly
                # (SSRF pivot + token leak to the redirect target). A 3xx is
                # surfaced as an explicit error by `_request` instead.
                follow_redirects=False,
            )
        return self._client

    async def close(self) -> None:
        if self._client is not None and not self._client.is_closed:
            await self._client.aclose()
            self._client = None

    async def _request(
        self,
        method: str,
        url: str,
        *,
        op: str,
        headers: Optional[dict[str, str]] = None,
        params: Optional[dict[str, Any]] = None,
        json_body: Optional[dict[str, Any]] = None,
    ) -> httpx.Response:
        client = self._get_client()
        last_exc: Optional[Exception] = None
        for attempt in range(len(_RETRY_DELAYS) + 1):
            try:
                resp = await client.request(
                    method, url, headers=headers, params=params, json=json_body,
                )
            except _RETRYABLE as exc:
                last_exc = exc
                if attempt < len(_RETRY_DELAYS):
                    await asyncio.sleep(_RETRY_DELAYS[attempt])
                    continue
                raise JellyfinApiError(f"{op}: {type(exc).__name__}") from None
            except httpx.HTTPError as exc:
                raise JellyfinApiError(f"{op}: {type(exc).__name__}") from None

            if resp.status_code in _RETRYABLE_STATUSES and attempt < len(_RETRY_DELAYS):
                await asyncio.sleep(_RETRY_DELAYS[attempt])
                continue
            code = resp.status_code
            if 300 <= code < 400:
                raise JellyfinApiError(
                    f"{op}: redirection refusée (HTTP {code}) — renseigne l'URL finale du serveur",
                    status_code=code,
                ) from None
            if code == 401:
                raise JellyfinApiError(f"{op}: identifiants invalides (HTTP 401)", status_code=401) from None
            if code == 403:
                raise JellyfinApiError(f"{op}: accès refusé (HTTP 403)", status_code=403) from None
            if code >= 400:
                raise JellyfinApiError(f"{op}: HTTP {code}", status_code=code) from None
            return resp
        raise JellyfinApiError(f"{op}: {type(last_exc).__name__ if last_exc else 'error'}") from None

    async def probe(self, base_url: str) -> bool:
        """Check whether *base_url* responds on ``/System/Info/Public``. Never raises."""
        try:
            url = f"{normalize_base_url(base_url)}/System/Info/Public"
            client = self._get_client()
            resp = await client.get(url)
            return resp.status_code == 200 and isinstance(resp.json(), dict)
        except Exception:
            return False

    async def check_token(self, base_url: str, access_token: str) -> None:
        """Cheap authenticated call (``/System/Info``) used to detect an
        expired token before handing download URLs to the worker. Raises
        ``JellyfinApiError`` (``status_code=401`` when the token is rejected)."""
        base = normalize_base_url(base_url)
        await self._request(
            "GET",
            f"{base}/System/Info",
            op="jellyfin_check_token",
            headers={"X-Emby-Token": access_token},
        )

    async def get_public_info(self, base_url: str) -> dict[str, Any]:
        """Fetch ``/System/Info/Public`` (ServerName, Id)."""
        base = normalize_base_url(base_url)
        resp = await self._request("GET", f"{base}/System/Info/Public", op="jellyfin_public_info")
        try:
            data = resp.json()
        except ValueError:
            raise JellyfinApiError("jellyfin_public_info: réponse JSON invalide") from None
        if not isinstance(data, dict):
            raise JellyfinApiError("jellyfin_public_info: réponse inattendue") from None
        return data

    async def authenticate(
        self, base_url: str, username: str, password: str,
    ) -> JellyfinAuthResult:
        """Authenticate against Jellyfin ``/Users/AuthenticateByName``."""
        base = normalize_base_url(base_url)
        if not username:
            raise JellyfinApiError("Nom d'utilisateur Jellyfin requis")
        resp = await self._request(
            "POST",
            f"{base}/Users/AuthenticateByName",
            op="jellyfin_auth",
            headers={
                "Authorization": _EMBY_AUTH_HEADER,
                "Content-Type": "application/json",
            },
            json_body={"Username": username, "Pw": password},
        )
        try:
            data = resp.json()
        except ValueError:
            raise JellyfinApiError("jellyfin_auth: réponse JSON invalide") from None
        if not isinstance(data, dict):
            raise JellyfinApiError("jellyfin_auth: réponse inattendue") from None

        token = str(data.get("AccessToken") or "")
        user = data.get("User") if isinstance(data.get("User"), dict) else {}
        user_id = str(user.get("Id") or "")
        server_id = str(data.get("ServerId") or "")
        if not token or not user_id:
            raise JellyfinApiError("jellyfin_auth: AccessToken ou User.Id manquant")

        server_name = ""
        try:
            pub = await self.get_public_info(base)
            server_name = str(pub.get("ServerName") or "").strip()
            if not server_id:
                server_id = str(pub.get("Id") or "").strip()
        except JellyfinApiError:
            pass

        if not server_name:
            server_name = urlparse(base).hostname or "Jellyfin"

        return JellyfinAuthResult(
            access_token=token,
            user_id=user_id,
            server_id=server_id,
            server_name=server_name,
        )

    async def list_items(
        self,
        base_url: str,
        access_token: str,
        user_id: str,
        item_type: str,
        *,
        start_index: int = 0,
        limit: int = _PAGE_SIZE,
    ) -> tuple[list[dict], int]:
        """Fetch one page of items (`Movie`, `Series`, or `Episode`) for *user_id*."""
        base = normalize_base_url(base_url)
        resp = await self._request(
            "GET",
            f"{base}/Users/{user_id}/Items",
            op=f"jellyfin_list_{item_type.lower()}",
            headers={"X-Emby-Token": access_token},
            params={
                "IncludeItemTypes": item_type,
                "Recursive": "true",
                "Fields": "ProviderIds,Genres,MediaSources,DateCreated",
                "StartIndex": start_index,
                "Limit": limit,
            },
        )
        try:
            data = resp.json()
        except ValueError:
            raise JellyfinApiError("jellyfin_list: réponse JSON invalide") from None
        if not isinstance(data, dict):
            return [], 0
        raw_items = data.get("Items")
        items = [it for it in raw_items if isinstance(it, dict)] if isinstance(raw_items, list) else []
        total = data.get("TotalRecordCount")
        total_int = int(total) if isinstance(total, int) else len(items)
        return items, total_int

    async def list_series_episodes(
        self,
        base_url: str,
        access_token: str,
        user_id: str,
        series_id: str,
    ) -> list[dict[str, Any]]:
        """Fetch all episodes for one series via ``/Shows/{series_id}/Episodes``."""
        base = normalize_base_url(base_url)
        resp = await self._request(
            "GET",
            f"{base}/Shows/{series_id}/Episodes",
            op="jellyfin_series_episodes",
            headers={"X-Emby-Token": access_token},
            params={
                "UserId": user_id,
                "Fields": "ProviderIds,Genres,MediaSources,DateCreated",
            },
        )
        try:
            data = resp.json()
        except ValueError:
            raise JellyfinApiError("jellyfin_series_episodes: réponse JSON invalide") from None
        if not isinstance(data, dict):
            return []
        raw_items = data.get("Items")
        return [it for it in raw_items if isinstance(it, dict)] if isinstance(raw_items, list) else []


jellyfin_api_service = JellyfinApiService()
