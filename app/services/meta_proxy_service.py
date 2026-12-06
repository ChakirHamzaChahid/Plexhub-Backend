"""Backend v3 cached read-through proxies for TVDB, OMDb, and Fanart.tv.

Caches upstream responses in `meta_local.db`'s `meta_provider_cache` table so
repeated client requests hit local disk (0 external calls). API keys are never
logged or returned in error messages.
"""
from __future__ import annotations

import asyncio
import time
import json
import logging
import re
from typing import Any, Optional

import httpx

from app.config import settings
from app.services.meta_local_db import normalize_meta_title, open_meta_connection
from app.services.omdb_service import omdb_service
from app.utils.time import now_ms

logger = logging.getLogger("plexhub.meta_proxy")

OMDB_URL = "https://www.omdbapi.com/"
TVDB_BASE = "https://api4.thetvdb.com/v4"
FANART_BASE = "https://webservice.fanart.tv/v3"

_OMDB_TTL_MS = 30 * 86_400_000
_TVDB_TTL_MS = 14 * 86_400_000
_FANART_TTL_MS = 14 * 86_400_000

# Strict formats, enforced BEFORE any cache key, outbound call or URL building.
IMDB_ID_RE = re.compile(r"^tt\d{5,10}$")
# Fanart.tv accepts a TMDb/TVDB numeric id or an IMDb id (movies).
FANART_ID_RE = re.compile(r"^(?:\d{1,10}|tt\d{5,10})$")

_tvdb_token: Optional[str] = None
_tvdb_token_exp_ms: int = 0


class MetaProxyError(Exception):
    def __init__(self, status_code: int, message: str) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.message = message


def _cache_get(provider: str, cache_key: str) -> Optional[dict[str, Any]]:
    now = now_ms()
    conn = None
    try:
        conn = open_meta_connection(readonly=True)
        row = conn.execute(
            "SELECT payload_json, expires_at FROM meta_provider_cache "
            "WHERE provider = ? AND cache_key = ?",
            (provider, cache_key),
        ).fetchone()
        if row is None or int(row["expires_at"]) < now:
            return None
        return json.loads(row["payload_json"])
    except Exception:
        return None
    finally:
        if conn is not None:
            conn.close()


def _cache_put(provider: str, cache_key: str, payload: dict[str, Any], ttl_ms: int) -> None:
    now = now_ms()
    conn = open_meta_connection()  # write path: schema ensured here
    try:
        conn.execute(
            "INSERT OR REPLACE INTO meta_provider_cache "
            "(provider, cache_key, payload_json, fetched_at, expires_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (provider, cache_key, json.dumps(payload, separators=(",", ":")), now, now + ttl_ms),
        )
        conn.commit()
    finally:
        conn.close()


def _check_omdb_quota() -> None:
    """Draw from the SHARED OMDb budget (`omdb_service.real_request_count` vs
    `OMDB_DAILY_LIMIT`, the same counter the enrichment workers use) instead
    of a private counter, then charge this call against it."""
    if omdb_service.budget_exhausted():
        raise MetaProxyError(429, "Quota quotidien OMDb atteint")
    omdb_service.record_external_request()


async def proxy_omdb(
    *,
    imdb_id: Optional[str] = None,
    title: Optional[str] = None,
    year: Optional[int] = None,
) -> dict[str, Any]:
    if imdb_id:
        imdb_id = imdb_id.strip().lower()
        if not IMDB_ID_RE.fullmatch(imdb_id):
            raise MetaProxyError(422, "imdbId invalide (attendu tt + 5 à 10 chiffres)")
        cache_key = f"imdb:{imdb_id}"
    elif title:
        cache_key = f"title:{normalize_meta_title(title)}:{year or ''}"
    else:
        raise MetaProxyError(400, "imdbId ou title requis")

    cached = await asyncio.to_thread(_cache_get, "omdb", cache_key)
    if cached is not None:
        return {"cached": True, "provider": "omdb", "data": cached}

    if not settings.OMDB_API_KEY:
        raise MetaProxyError(503, "OMDB_API_KEY non configurée")

    _check_omdb_quota()
    params: dict[str, Any] = {"apikey": settings.OMDB_API_KEY}
    if imdb_id:
        params["i"] = imdb_id
    else:
        params["t"] = title.strip()
        if year is not None:
            params["y"] = str(year)

    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            resp = await client.get(OMDB_URL, params=params)
            resp.raise_for_status()
            data = resp.json()
    except httpx.HTTPError as exc:
        raise MetaProxyError(502, f"OMDb HTTP error: {type(exc).__name__}") from None

    if not isinstance(data, dict):
        raise MetaProxyError(502, "OMDb invalid payload")

    await asyncio.to_thread(_cache_put, "omdb", cache_key, data, _OMDB_TTL_MS)
    return {"cached": False, "provider": "omdb", "data": data}


async def _get_tvdb_token(client: httpx.AsyncClient) -> str:
    global _tvdb_token, _tvdb_token_exp_ms
    if _tvdb_token and now_ms() < _tvdb_token_exp_ms:
        return _tvdb_token
    body: dict[str, Any] = {"apikey": settings.THETVDB_API_KEY}
    if settings.THETVDB_PIN:
        body["pin"] = settings.THETVDB_PIN
    resp = await client.post(f"{TVDB_BASE}/login", json=body)
    resp.raise_for_status()
    payload = resp.json()
    token = ((payload.get("data") or {}).get("token") if isinstance(payload, dict) else None) or ""
    if not token:
        raise MetaProxyError(502, "TVDB login failed")
    _tvdb_token = token
    _tvdb_token_exp_ms = now_ms() + 20 * 86_400_000
    return token


async def proxy_tvdb(*, media_type: str, tvdb_id: int) -> dict[str, Any]:
    if media_type not in ("movie", "show"):
        raise MetaProxyError(400, "media_type doit être movie ou show")
    cache_key = f"{media_type}:{tvdb_id}"

    cached = await asyncio.to_thread(_cache_get, "tvdb", cache_key)
    if cached is not None:
        return {"cached": True, "provider": "tvdb", "data": cached}

    if not settings.THETVDB_API_KEY:
        raise MetaProxyError(503, "THETVDB_API_KEY non configurée")

    endpoint = "movies" if media_type == "movie" else "series"
    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            token = await _get_tvdb_token(client)
            resp = await client.get(
                f"{TVDB_BASE}/{endpoint}/{tvdb_id}/extended",
                headers={"Authorization": f"Bearer {token}"},
            )
            if resp.status_code == 401:
                global _tvdb_token
                _tvdb_token = None
                token = await _get_tvdb_token(client)
                resp = await client.get(
                    f"{TVDB_BASE}/{endpoint}/{tvdb_id}/extended",
                    headers={"Authorization": f"Bearer {token}"},
                )
            resp.raise_for_status()
            data = resp.json()
    except MetaProxyError:
        raise
    except httpx.HTTPError as exc:
        raise MetaProxyError(502, f"TVDB HTTP error: {type(exc).__name__}") from None

    if not isinstance(data, dict):
        raise MetaProxyError(502, "TVDB invalid payload")

    await asyncio.to_thread(_cache_put, "tvdb", cache_key, data, _TVDB_TTL_MS)
    return {"cached": False, "provider": "tvdb", "data": data}


async def proxy_fanart(*, media_type: str, media_id: str) -> dict[str, Any]:
    if media_type not in ("movie", "show"):
        raise MetaProxyError(400, "media_type doit être movie ou show")
    clean_id = media_id.strip().lower()
    if not FANART_ID_RE.fullmatch(clean_id):
        raise MetaProxyError(422, "media_id invalide (id numérique ou tt + chiffres)")
    cache_key = f"{media_type}:{clean_id}"

    cached = await asyncio.to_thread(_cache_get, "fanart", cache_key)
    if cached is not None:
        return {"cached": True, "provider": "fanart", "data": cached}

    if not settings.FANART_API_KEY:
        raise MetaProxyError(503, "FANART_API_KEY non configurée")

    endpoint = "movies" if media_type == "movie" else "tv"
    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            resp = await client.get(
                f"{FANART_BASE}/{endpoint}/{clean_id}",
                params={"api_key": settings.FANART_API_KEY},
            )
            resp.raise_for_status()
            data = resp.json()
    except httpx.HTTPError as exc:
        raise MetaProxyError(502, f"Fanart HTTP error: {type(exc).__name__}") from None

    if not isinstance(data, dict):
        raise MetaProxyError(502, "Fanart invalid payload")

    await asyncio.to_thread(_cache_put, "fanart", cache_key, data, _FANART_TTL_MS)
    return {"cached": False, "provider": "fanart", "data": data}


async def proxy_tvmaze(*, tvmaze_id: int) -> dict[str, Any]:
    cache_key = str(tvmaze_id)
    cached = await asyncio.to_thread(_cache_get, "tvmaze", cache_key)
    if cached is not None:
        return {"cached": True, "provider": "tvmaze", "data": cached}

    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            resp = await client.get(f"https://api.tvmaze.com/shows/{tvmaze_id}")
            resp.raise_for_status()
            data = resp.json()
    except httpx.HTTPError as exc:
        raise MetaProxyError(502, f"TVmaze HTTP error: {type(exc).__name__}") from None

    if not isinstance(data, dict):
        raise MetaProxyError(502, "TVmaze invalid payload")

    await asyncio.to_thread(_cache_put, "tvmaze", cache_key, data, _TVDB_TTL_MS)
    return {"cached": False, "provider": "tvmaze", "data": data}


_JIKAN_TIMEOUT_S = 6.0
# After a timeout, skip Jikan for this long instead of waiting on it again.
_JIKAN_COOLDOWN_S = 60.0
_jikan_down_until = 0.0


async def proxy_jikan(*, mal_id: int) -> dict[str, Any]:
    if not settings.META_JIKAN_ENABLED:
        raise MetaProxyError(503, "Jikan proxy is disabled (META_JIKAN_ENABLED=false)")
    cache_key = str(mal_id)
    cached = await asyncio.to_thread(_cache_get, "jikan", cache_key)
    if cached is not None:
        return {"cached": True, "provider": "jikan", "data": cached}

    global _jikan_down_until
    if time.monotonic() < _jikan_down_until:
        raise MetaProxyError(502, "Jikan temporarily skipped after a timeout")

    payload = None
    try:
        # Short timeout and no retry on timeout: a dead Jikan must cost seconds,
        # not ~50 s. One quick retry only for an explicit 429/5xx answer.
        async with httpx.AsyncClient(timeout=_JIKAN_TIMEOUT_S) as client:
            for attempt in range(2):
                resp = await client.get(f"https://api.jikan.moe/v4/anime/{mal_id}")
                if resp.status_code in (429, 502, 503, 504) and attempt == 0:
                    await asyncio.sleep(1.0)
                    continue
                resp.raise_for_status()
                payload = resp.json()
                break
    except httpx.TimeoutException:
        _jikan_down_until = time.monotonic() + _JIKAN_COOLDOWN_S
        raise MetaProxyError(502, "Jikan HTTP error: timeout") from None
    except httpx.HTTPError as exc:
        raise MetaProxyError(502, f"Jikan HTTP error: {type(exc).__name__}") from None

    data = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(data, dict):
        raise MetaProxyError(502, "Jikan invalid payload")

    await asyncio.to_thread(_cache_put, "jikan", cache_key, data, _TVDB_TTL_MS)
    return {"cached": False, "provider": "jikan", "data": data}


_ANILIST_QUERY = """
query ($id: Int) {
  Media(id: $id, type: ANIME) {
    id
    idMal
    title { romaji english native }
    description(asHtml: false)
    episodes
    averageScore
    meanScore
    genres
    isAdult
    coverImage { large extraLarge }
    bannerImage
  }
}
"""


async def proxy_anilist(*, anilist_id: int) -> dict[str, Any]:
    cache_key = str(anilist_id)
    cached = await asyncio.to_thread(_cache_get, "anilist", cache_key)
    if cached is not None:
        return {"cached": True, "provider": "anilist", "data": cached}

    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            resp = await client.post(
                "https://graphql.anilist.co",
                json={"query": _ANILIST_QUERY, "variables": {"id": anilist_id}},
            )
            resp.raise_for_status()
            payload = resp.json()
    except httpx.HTTPError as exc:
        raise MetaProxyError(502, f"AniList HTTP error: {type(exc).__name__}") from None

    media = ((payload.get("data") or {}).get("Media") if isinstance(payload, dict) else None)
    if not isinstance(media, dict):
        raise MetaProxyError(502, "AniList invalid payload")

    await asyncio.to_thread(_cache_put, "anilist", cache_key, media, _TVDB_TTL_MS)
    return {"cached": False, "provider": "anilist", "data": media}
