"""Jellyfin catalogue sync & server management service.

Mirrors `app.services.plex_sync_service` for Jellyfin servers:
  - Seeds the default server from `.env` (`JELLYFIN_SERVEUR`, `JELLYFIN_USER`,
    `JELLYFIN_PASSWORD`) if configured.
  - Supports adding/removing extra Jellyfin servers from the admin UI.
  - Performs mark-and-sweep sync of Movies, Series, and Episodes into
    `jellyfin_media_item`, computing `unification_id` (`imdb://` / `tmdb://` /
    `jellyfinsrc://`) so titles deduplicate seamlessly with Plex & Xtream.
  - Multi-source support (aligned with PlexHubTV `JellyfinMapper`): when a
    Jellyfin movie or episode exposes multiple `MediaSources`, one row per
    `MediaSource` is emitted (`rating_key = "{item_id}::{source_id}"`, sharing
    `jellyfin_item_id = item_id`) so every quality/version is selectable for
    download.
"""
from __future__ import annotations

import asyncio
import hashlib
import logging
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable, Optional, TypeVar
from urllib.parse import urlparse

from sqlalchemy import delete, select, update
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.models.database import DownloadJob, JellyfinMediaItem, JellyfinServer, JellyfinSyncStatus
from app.services.jellyfin_api_service import (
    JellyfinApiError,
    is_unauthorized,
    jellyfin_api_service,
    normalize_base_url,
)
from app.utils.db_retry import run_with_retry, session_factory_for, write_with_retry
from app.utils.server_id import build_jellyfin_server_id, parse_jellyfin_server_id
from app.utils.time import now_ms

logger = logging.getLogger("plexhub.jellyfin_sync")

_PAGE_SIZE = 500
_SYNC_BATCH_SIZE = 200

T = TypeVar("T")


def _bounded_error(err: Any, max_len: int = 300) -> str:
    msg = str(err or "Erreur inconnue").strip()
    return msg[:max_len] if len(msg) > max_len else msg


def _parse_iso_to_ms(raw: Optional[str]) -> Optional[int]:
    if not raw or not isinstance(raw, str):
        return None
    s = raw.strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    if "." in s:
        head, rest = s.split(".", 1)
        tz = ""
        for sep in ("+", "-"):
            if sep in rest:
                frac, tz_part = rest.split(sep, 1)
                tz = sep + tz_part
                rest = frac
                break
        s = f"{head}.{rest[:6]}{tz}"
    try:
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return int(dt.timestamp() * 1000)
    except ValueError:
        return None


def _extract_provider_ids(raw: dict[str, Any]) -> dict[str, Optional[str]]:
    pids = raw.get("ProviderIds")
    out: dict[str, Optional[str]] = {"imdb_id": None, "tmdb_id": None, "tvdb_id": None}
    if not isinstance(pids, dict):
        return out
    lowered = {str(k).lower(): str(v).strip() for k, v in pids.items() if v not in (None, "")}
    if "imdb" in lowered:
        val = lowered["imdb"]
        out["imdb_id"] = val if val.startswith("tt") else f"tt{val}"
    if "tmdb" in lowered:
        out["tmdb_id"] = lowered["tmdb"]
    if "tvdb" in lowered:
        out["tvdb_id"] = lowered["tvdb"]
    return out


def calculate_jellyfin_unification_id(
    *,
    server_id: str,
    rating_key: str,
    imdb_id: Optional[str],
    tmdb_id: Optional[str],
) -> str:
    """Match `calculate_plex_unification_id` / `calculate_unification_id` rules."""
    if imdb_id:
        clean = imdb_id if imdb_id.startswith("tt") else f"tt{imdb_id}"
        return f"imdb://{clean}"
    if tmdb_id:
        return f"tmdb://{tmdb_id}"
    return f"jellyfinsrc://{server_id}/{rating_key}"


def _extract_source_name(src: dict[str, Any]) -> Optional[str]:
    name = (src.get("Name") or "").strip()
    if name:
        return name[:120]
    raw_path = (src.get("Path") or "").strip()
    if raw_path:
        # Take only the filename stem, never expose full server filesystem paths
        fname = raw_path.replace("\\", "/").rsplit("/", 1)[-1]
        if "." in fname:
            fname = fname.rsplit(".", 1)[0]
        return fname[:120] or None
    return None


def _stream_lang(st: dict[str, Any]) -> Optional[str]:
    lang = (st.get("Language") or "").strip()
    if lang and lang.lower() not in ("und", "unknown"):
        return lang.lower()
    title = (st.get("DisplayTitle") or st.get("Title") or "").strip()
    if title:
        return title[:24]
    return None


def _extract_source_info(src: dict[str, Any]) -> dict[str, Any]:
    height = None
    width = None
    video_codec = None
    audio_codec = None
    audio_langs: list[str] = []
    sub_langs: list[str] = []
    streams = src.get("MediaStreams")
    if isinstance(streams, list):
        for st in streams:
            if not isinstance(st, dict):
                continue
            stype = st.get("Type")
            if stype == "Video" and video_codec is None:
                video_codec = st.get("Codec")
                h = st.get("Height")
                w = st.get("Width")
                if isinstance(h, int) and h > 0:
                    height = h
                if isinstance(w, int) and w > 0:
                    width = w
            elif stype == "Audio":
                if audio_codec is None:
                    audio_codec = st.get("Codec")
                lang = _stream_lang(st)
                if lang and lang not in audio_langs:
                    audio_langs.append(lang)
            elif stype == "Subtitle":
                lang = _stream_lang(st)
                if lang and lang not in sub_langs:
                    sub_langs.append(lang)
    size = src.get("Size")
    ticks = src.get("RunTimeTicks")
    return {
        "media_source_id": str(src["Id"]) if src.get("Id") else None,
        "source_name": _extract_source_name(src),
        "audio_langs": ", ".join(audio_langs) if audio_langs else None,
        "sub_langs": ", ".join(sub_langs) if sub_langs else None,
        "container": src.get("Container"),
        "part_size": int(size) if isinstance(size, (int, float)) and size >= 0 else None,
        "bitrate": int(src["Bitrate"]) if isinstance(src.get("Bitrate"), (int, float)) else None,
        "duration_ms": int(ticks // 10_000) if isinstance(ticks, (int, float)) and ticks > 0 else None,
        "height": height,
        "width": width,
        "video_codec": video_codec,
        "audio_codec": audio_codec,
    }


def _map_item_to_rows(
    raw: dict[str, Any],
    *,
    server_id: str,
    item_type: str,
    synced_at: int,
) -> list[dict[str, Any]]:
    """Map one Jellyfin API item into 1..N `jellyfin_media_item` rows (one per MediaSource)."""
    item_id = raw.get("Id")
    title = raw.get("Name")
    if not item_id or not title:
        return []

    item_id_str = str(item_id)
    pids = _extract_provider_ids(raw)
    unification_id = (
        calculate_jellyfin_unification_id(
            server_id=server_id,
            rating_key=item_id_str,
            imdb_id=pids["imdb_id"],
            tmdb_id=pids["tmdb_id"],
        )
        if item_type in ("movie", "show")
        else None
    )

    genres_raw = raw.get("Genres")
    genres = ", ".join(str(g).strip() for g in genres_raw if g) if isinstance(genres_raw, list) and genres_raw else None

    year = raw.get("ProductionYear")
    if not isinstance(year, int):
        year = None

    ticks = raw.get("RunTimeTicks")
    item_duration_ms = int(ticks // 10_000) if isinstance(ticks, (int, float)) and ticks > 0 else None

    base_row = {
        "server_id": server_id,
        "jellyfin_item_id": item_id_str,
        "type": item_type,
        "title": str(title),
        "year": year,
        "parent_rating_key": str(raw["SeasonId"]) if raw.get("SeasonId") else None,
        "grandparent_rating_key": str(raw["SeriesId"]) if raw.get("SeriesId") else None,
        "series_title": str(raw["SeriesName"]) if raw.get("SeriesName") else None,
        "parent_index": raw.get("ParentIndexNumber") if isinstance(raw.get("ParentIndexNumber"), int) else None,
        "index": raw.get("IndexNumber") if isinstance(raw.get("IndexNumber"), int) else None,
        "imdb_id": pids["imdb_id"],
        "tmdb_id": pids["tmdb_id"],
        "tvdb_id": pids["tvdb_id"],
        "unification_id": unification_id,
        "genres": genres,
        "added_at": _parse_iso_to_ms(raw.get("DateCreated")),
        "synced_at": synced_at,
    }

    if item_type == "show":
        return [{
            **base_row,
            "rating_key": item_id_str,
            "height": None,
            "width": None,
            "video_codec": None,
            "audio_codec": None,
            "container": None,
            "bitrate": None,
            "media_source_id": None,
            "source_name": None,
            "audio_langs": None,
            "sub_langs": None,
            "part_size": None,
            "duration_ms": item_duration_ms,
        }]

    raw_sources = raw.get("MediaSources")
    valid_sources = [s for s in raw_sources if isinstance(s, dict)] if isinstance(raw_sources, list) else []
    if not valid_sources:
        return [{
            **base_row,
            "rating_key": item_id_str,
            "height": None,
            "width": None,
            "video_codec": None,
            "audio_codec": None,
            "container": None,
            "bitrate": None,
            "media_source_id": None,
            "source_name": None,
            "audio_langs": None,
            "sub_langs": None,
            "part_size": None,
            "duration_ms": item_duration_ms,
        }]

    if len(valid_sources) == 1:
        info = _extract_source_info(valid_sources[0])
        return [{
            **base_row,
            "rating_key": item_id_str,
            "height": info["height"],
            "width": info["width"],
            "video_codec": info["video_codec"],
            "audio_codec": info["audio_codec"],
            "container": info["container"],
            "bitrate": info["bitrate"],
            "media_source_id": info["media_source_id"],
            "source_name": info["source_name"],
            "audio_langs": info["audio_langs"],
            "sub_langs": info["sub_langs"],
            "part_size": info["part_size"],
            "duration_ms": info["duration_ms"] or item_duration_ms,
        }]

    out: list[dict[str, Any]] = []
    seen_keys: set[str] = set()
    for idx, src in enumerate(valid_sources):
        info = _extract_source_info(src)
        src_id = info["media_source_id"] or str(idx)
        rk = f"{item_id_str}::{src_id}"
        if rk in seen_keys:
            rk = f"{item_id_str}::{src_id}_{idx}"
        seen_keys.add(rk)
        out.append({
            **base_row,
            "rating_key": rk,
            "height": info["height"],
            "width": info["width"],
            "video_codec": info["video_codec"],
            "audio_codec": info["audio_codec"],
            "container": info["container"],
            "bitrate": info["bitrate"],
            "media_source_id": info["media_source_id"],
            "source_name": info["source_name"],
            "audio_langs": info["audio_langs"],
            "sub_langs": info["sub_langs"],
            "part_size": info["part_size"],
            "duration_ms": info["duration_ms"] or item_duration_ms,
        })
    return out


# ── Session plumbing ──────────────────────────────────────────────────────
#
# Every DB write below goes through `write_with_retry` (or `run_with_retry`
# around a closure that opens its OWN session) — a FRESH session per attempt,
# never a same-session `run_with_retry(db.commit)` (pitfall 8: a same-session
# retry cannot survive a real `database is locked`, the first failed commit
# invalidates the transaction). Public helpers keep their historical
# `db: AsyncSession` parameter for call-site compatibility, but only use it to
# derive a fresh-session factory bound to the same engine.


def _fresh_factory(db: Any) -> Callable[[], AsyncSession]:
    factory = session_factory_for(db) if db is not None else None
    if factory is None:
        from app.db.database import async_session_factory

        return async_session_factory
    return factory


@dataclass
class _ServerCreds:
    """Detached, plain snapshot of a `JellyfinServer` row (no ORM state shared
    across sessions/coroutines). Mutated in place when the token is refreshed."""

    id: str
    name: str
    base_url: str
    username: str
    password: Optional[str]
    access_token: Optional[str]
    user_id: Optional[str]
    from_env: bool

    @classmethod
    def from_row(cls, srv: JellyfinServer) -> "_ServerCreds":
        return cls(
            id=srv.id,
            name=srv.name,
            base_url=srv.base_url,
            username=srv.username,
            password=srv.password,
            access_token=srv.access_token,
            user_id=srv.user_id,
            from_env=bool(srv.from_env),
        )


async def _load_creds(session_factory, raw_server_id: str) -> Optional[_ServerCreds]:
    async def _do() -> Optional[_ServerCreds]:
        async with session_factory() as db:
            srv = await db.get(JellyfinServer, raw_server_id)
            return _ServerCreds.from_row(srv) if srv is not None else None

    return await run_with_retry(_do, op="jellyfin_load_server")


async def _load_all_creds(session_factory) -> list[_ServerCreds]:
    async def _do() -> list[_ServerCreds]:
        async with session_factory() as db:
            rows = (await db.execute(select(JellyfinServer))).scalars().all()
            return [_ServerCreds.from_row(r) for r in rows]

    return await run_with_retry(_do, op="jellyfin_load_servers")


async def _upsert_items(session_factory, rows: list[dict[str, Any]]) -> None:
    """Chunked upsert, one fresh-session `write_with_retry` per chunk."""
    if not rows:
        return
    for i in range(0, len(rows), _SYNC_BATCH_SIZE):
        chunk = rows[i:i + _SYNC_BATCH_SIZE]

        async def _work(db: AsyncSession, chunk: list[dict[str, Any]] = chunk) -> None:
            stmt = sqlite_insert(JellyfinMediaItem).values(chunk)
            update_cols = {
                c.name: getattr(stmt.excluded, c.name)
                for c in JellyfinMediaItem.__table__.columns
                if c.name not in ("server_id", "rating_key")
            }
            await db.execute(
                stmt.on_conflict_do_update(
                    index_elements=["server_id", "rating_key"],
                    set_=update_cols,
                )
            )
            await db.commit()

        await write_with_retry(_work, session_factory=session_factory, op="jellyfin_upsert_items")


# ── Token refresh (serialized per server) ────────────────────────────────

_REAUTH_LOCKS: dict[str, asyncio.Lock] = {}
# raw_server_id -> (token, monotonic ts) of the last token proven valid by a
# live call; lets `get_valid_token` skip the `/System/Info` probe per job.
_TOKEN_VALIDATED_AT: dict[str, tuple[str, float]] = {}
_TOKEN_VALIDATION_TTL_S = 600.0


def _reauth_lock(raw_server_id: str) -> asyncio.Lock:
    lock = _REAUTH_LOCKS.get(raw_server_id)
    if lock is None:
        lock = asyncio.Lock()
        _REAUTH_LOCKS[raw_server_id] = lock
    return lock


async def _persist_token(session_factory, raw_server_id: str, auth: Any) -> None:
    async def _work(db: AsyncSession) -> None:
        srv = await db.get(JellyfinServer, raw_server_id)
        if srv is None:
            return
        srv.access_token = auth.access_token
        srv.user_id = auth.user_id
        if srv.from_env and auth.server_name:
            srv.name = auth.server_name
        srv.updated_at = now_ms()
        await db.commit()

    await write_with_retry(_work, session_factory=session_factory, op="jellyfin_auth_commit")


async def refresh_server_token(
    session_factory, raw_server_id: str, *, stale_token: Optional[str],
) -> tuple[str, str]:
    """Re-authenticate *raw_server_id* at most once per expiry.

    Serialized by a per-server `asyncio.Lock`: when N coroutines hit a 401
    with the same `stale_token`, the first one re-authenticates and persists
    the new token; the others, once they get the lock, re-read the row, see a
    token different from the one they were rejected with, and reuse it —
    exactly one `/Users/AuthenticateByName` call.
    """
    async with _reauth_lock(raw_server_id):
        creds = await _load_creds(session_factory, raw_server_id)
        if creds is None:
            raise JellyfinApiError("Serveur Jellyfin introuvable")
        if creds.access_token and creds.user_id and creds.access_token != stale_token:
            return creds.access_token, creds.user_id
        if not creds.password:
            raise JellyfinApiError("Mot de passe manquant pour l'authentification")
        auth = await jellyfin_api_service.authenticate(creds.base_url, creds.username, creds.password)
        await _persist_token(session_factory, raw_server_id, auth)
        _TOKEN_VALIDATED_AT[raw_server_id] = (auth.access_token, time.monotonic())
        return auth.access_token, auth.user_id


async def _ensure_authed(session_factory, creds: _ServerCreds) -> None:
    if creds.access_token and creds.user_id:
        return
    token, user_id = await refresh_server_token(
        session_factory, creds.id, stale_token=creds.access_token,
    )
    creds.access_token, creds.user_id = token, user_id


async def _call_with_reauth(session_factory, creds: _ServerCreds, call: Callable[[], Awaitable[T]]) -> T:
    """Run *call* (which reads `creds.access_token`); on a 401, refresh the
    token through the serialized path and retry exactly once."""
    try:
        return await call()
    except JellyfinApiError as exc:
        if not is_unauthorized(exc) or not creds.password:
            raise
        token, user_id = await refresh_server_token(
            session_factory, creds.id, stale_token=creds.access_token,
        )
        creds.access_token, creds.user_id = token, user_id
        return await call()


async def get_valid_token(session_factory, raw_server_id: str) -> Optional[tuple[str, str]]:
    """Return a usable `(access_token, user_id)` for download URL resolution.

    Missing token → authenticate. Existing token not validated recently →
    cheap `/System/Info` probe; a 401 triggers the serialized re-auth. A
    transport error keeps the current token (the transfer surfaces it).
    """
    creds = await _load_creds(session_factory, raw_server_id)
    if creds is None:
        return None
    if not creds.access_token or not creds.user_id:
        return await refresh_server_token(session_factory, raw_server_id, stale_token=creds.access_token)
    cached = _TOKEN_VALIDATED_AT.get(raw_server_id)
    if cached and cached[0] == creds.access_token and time.monotonic() - cached[1] < _TOKEN_VALIDATION_TTL_S:
        return creds.access_token, creds.user_id
    try:
        await jellyfin_api_service.check_token(creds.base_url, creds.access_token)
    except JellyfinApiError as exc:
        if is_unauthorized(exc) and creds.password:
            return await refresh_server_token(session_factory, raw_server_id, stale_token=creds.access_token)
        logger.warning("Jellyfin token check failed for server=%s: %s", creds.name, _bounded_error(exc))
        return creds.access_token, creds.user_id
    _TOKEN_VALIDATED_AT[raw_server_id] = (creds.access_token, time.monotonic())
    return creds.access_token, creds.user_id


def _env_server_id(base_url: str) -> str:
    digest = hashlib.sha1(base_url.encode("utf-8")).hexdigest()[:12]
    return f"env_{digest}"


async def _seed_env_server(session_factory) -> Optional[JellyfinServer]:
    raw_url = settings.JELLYFIN_SERVEUR
    username = settings.JELLYFIN_USER
    password = settings.JELLYFIN_PASSWORD
    if not raw_url or not username or not password:
        return None

    try:
        norm_url = normalize_base_url(raw_url)
    except JellyfinApiError:
        logger.warning("JELLYFIN_SERVEUR invalid, skipping env seed")
        return None

    async def _work(db: AsyncSession) -> JellyfinServer:
        ts = now_ms()
        existing = (
            await db.execute(
                select(JellyfinServer).where(
                    (JellyfinServer.from_env.is_(True)) | (JellyfinServer.base_url == norm_url)
                )
            )
        ).scalars().first()

        if existing is not None:
            changed = False
            if existing.base_url != norm_url:
                existing.base_url = norm_url
                existing.access_token = None
                existing.user_id = None
                changed = True
            if existing.username != username:
                existing.username = username
                existing.access_token = None
                existing.user_id = None
                changed = True
            if existing.password != password:
                existing.password = password
                existing.access_token = None
                changed = True
            if changed:
                existing.updated_at = ts
                await db.commit()
            return existing

        srv = JellyfinServer(
            id=_env_server_id(norm_url),
            name=urlparse(norm_url).hostname or norm_url,
            base_url=norm_url,
            username=username,
            password=password,
            access_token=None,
            user_id=None,
            is_reachable=False,
            from_env=True,
            created_at=ts,
            updated_at=ts,
        )
        db.add(srv)
        await db.commit()
        return srv

    return await write_with_retry(_work, session_factory=session_factory, op="jellyfin_env_seed")


async def ensure_env_server_seeded(db: AsyncSession) -> Optional[JellyfinServer]:
    """Seed or update the default Jellyfin server from `.env` if configured.

    Write path (boot task + `run_full_sync`), never a GET handler. Returns a
    detached row (fresh session, `expire_on_commit=False`)."""
    return await _seed_env_server(_fresh_factory(db))


async def add_server(
    db: AsyncSession,
    *,
    name: Optional[str],
    base_url: str,
    username: str,
    password: str,
) -> JellyfinServer:
    """Validate credentials against a Jellyfin server and save it in DB."""
    norm_url = normalize_base_url(base_url)
    clean_user = (username or "").strip()
    if not clean_user or not password:
        raise JellyfinApiError("Nom d'utilisateur et mot de passe requis")

    auth = await jellyfin_api_service.authenticate(norm_url, clean_user, password)
    clean_name = (name or "").strip() or auth.server_name

    async def _work(s: AsyncSession) -> JellyfinServer:
        ts = now_ms()
        existing = await s.get(JellyfinServer, auth.server_id)
        if existing is None:
            existing = (
                await s.execute(select(JellyfinServer).where(JellyfinServer.base_url == norm_url))
            ).scalars().first()

        if existing is not None:
            existing.name = clean_name
            existing.base_url = norm_url
            existing.username = clean_user
            existing.password = password
            existing.access_token = auth.access_token
            existing.user_id = auth.user_id
            existing.is_reachable = True
            existing.last_sync_error = None
            existing.updated_at = ts
            await s.commit()
            return existing

        srv = JellyfinServer(
            id=auth.server_id,
            name=clean_name,
            base_url=norm_url,
            username=clean_user,
            password=password,
            access_token=auth.access_token,
            user_id=auth.user_id,
            is_reachable=True,
            from_env=False,
            created_at=ts,
            updated_at=ts,
        )
        s.add(srv)
        await s.commit()
        return srv

    srv = await write_with_retry(_work, session_factory=_fresh_factory(db), op="jellyfin_add_server")
    _TOKEN_VALIDATED_AT[srv.id] = (auth.access_token, time.monotonic())
    return srv


async def delete_server(db: AsyncSession, server_id: str) -> bool:
    """Delete a Jellyfin server, its synced items, and cancel its
    non-terminal download jobs — all in ONE write transaction."""
    from app.services.download_service import NON_TERMINAL_STATES

    raw_id = parse_jellyfin_server_id(server_id) or server_id

    async def _work(s: AsyncSession) -> bool:
        srv = await s.get(JellyfinServer, raw_id)
        if srv is None:
            return False
        full_server_id = build_jellyfin_server_id(srv.id)
        ts = now_ms()
        # Cancel (not delete) so the queue keeps its history; a running
        # transfer notices `canceled` cooperatively, like `cancel_job`.
        await s.execute(
            update(DownloadJob)
            .where(
                DownloadJob.server_id == full_server_id,
                DownloadJob.state.in_(NON_TERMINAL_STATES),
            )
            .values(
                state="canceled",
                error="serveur Jellyfin supprimé",
                updated_at=ts,
                finished_at=ts,
            )
        )
        await s.execute(delete(JellyfinMediaItem).where(JellyfinMediaItem.server_id == full_server_id))
        await s.execute(delete(JellyfinServer).where(JellyfinServer.id == srv.id))
        await s.commit()
        return True

    deleted = await write_with_retry(_work, session_factory=_fresh_factory(db), op="jellyfin_delete_server")
    if deleted:
        _TOKEN_VALIDATED_AT.pop(raw_id, None)
    return deleted


# ── Sync status claim / release (single-run guard) ───────────────────────


async def _ensure_status_row(db: AsyncSession) -> None:
    """Insert the singleton status row if missing. Caller commits."""
    stmt = sqlite_insert(JellyfinSyncStatus).values(id=1, state="idle").on_conflict_do_nothing(
        index_elements=["id"]
    )
    await db.execute(stmt)


async def _claim_sync(session_factory) -> bool:
    """Atomic idle→running claim: conditional `UPDATE … WHERE id=1 AND
    state='idle'` in one fresh-session transaction. `True` only if THIS call
    won (rowcount == 1); a concurrent/second claim gets `False`."""

    async def _work(db: AsyncSession) -> bool:
        await _ensure_status_row(db)
        res = await db.execute(
            update(JellyfinSyncStatus)
            .where(JellyfinSyncStatus.id == 1, JellyfinSyncStatus.state == "idle")
            .values(state="running", started_at=now_ms(), finished_at=None, error=None)
        )
        await db.commit()
        return (res.rowcount or 0) == 1

    return await write_with_retry(_work, session_factory=session_factory, op="jellyfin_claim_sync")


async def _finish_sync(session_factory, *, error: Optional[str] = None) -> None:
    async def _work(db: AsyncSession) -> None:
        await _ensure_status_row(db)
        await db.execute(
            update(JellyfinSyncStatus)
            .where(JellyfinSyncStatus.id == 1)
            .values(state="idle", finished_at=now_ms(), error=error)
        )
        await db.commit()

    await write_with_retry(_work, session_factory=session_factory, op="jellyfin_finish_sync")


async def reap_sync_status(session_factory) -> None:
    """Reset stale `running` status back to `idle` on master startup."""

    async def _work(db: AsyncSession) -> None:
        await _ensure_status_row(db)
        await db.execute(
            update(JellyfinSyncStatus)
            .where(JellyfinSyncStatus.id == 1, JellyfinSyncStatus.state == "running")
            .values(state="idle", finished_at=now_ms(), error="interrompu au redémarrage")
        )
        await db.commit()

    await write_with_retry(_work, session_factory=session_factory, op="jellyfin_reap_sync_status")


# ── Catalogue sync ────────────────────────────────────────────────────────


async def _mark_server_error(session_factory, raw_server_id: str, err_msg: str) -> None:
    async def _work(db: AsyncSession) -> None:
        srv = await db.get(JellyfinServer, raw_server_id)
        if srv is None:
            return
        srv.is_reachable = False
        srv.last_sync_error = err_msg
        srv.updated_at = now_ms()
        await db.commit()

    await write_with_retry(_work, session_factory=session_factory, op="jellyfin_mark_server_error")


async def _sync_one_server(session_factory, creds: _ServerCreds) -> None:
    full_server_id = build_jellyfin_server_id(creds.id)
    run_ts = now_ms()
    await _ensure_authed(session_factory, creds)

    async def _fetch_page(jf_type: str, start: int) -> tuple[list[dict[str, Any]], int]:
        return await _call_with_reauth(
            session_factory,
            creds,
            lambda: jellyfin_api_service.list_items(
                creds.base_url,
                creds.access_token,
                creds.user_id,
                jf_type,
                start_index=start,
                limit=_PAGE_SIZE,
            ),
        )

    async def _sync_type_streaming(jf_type: str, local_type: str) -> int:
        first_items, total = await _fetch_page(jf_type, 0)
        count = 0
        first_rows: list[dict[str, Any]] = []
        for raw in first_items:
            first_rows.extend(
                _map_item_to_rows(raw, server_id=full_server_id, item_type=local_type, synced_at=run_ts)
            )
        if first_rows:
            await _upsert_items(session_factory, first_rows)
            count += len(first_rows)

        if total <= len(first_items) or not first_items:
            return count

        offsets = list(range(len(first_items), total, _PAGE_SIZE))
        wave_size = 5
        for i in range(0, len(offsets), wave_size):
            batch_offsets = offsets[i:i + wave_size]
            results = await asyncio.gather(
                *(_fetch_page(jf_type, off) for off in batch_offsets)
            )
            wave_rows: list[dict[str, Any]] = []
            for items, _ in results:
                for raw in items:
                    wave_rows.extend(
                        _map_item_to_rows(raw, server_id=full_server_id, item_type=local_type, synced_at=run_ts)
                    )
            if wave_rows:
                await _upsert_items(session_factory, wave_rows)
                count += len(wave_rows)
            if (i + wave_size) % 25 == 0 or i + wave_size >= len(offsets):
                logger.info(
                    "Jellyfin sync server=%s %s: %d/%d",
                    creds.name, local_type,
                    min(offsets[min(i + wave_size - 1, len(offsets) - 1)] + _PAGE_SIZE, total), total,
                )
        return count

    movie_rows = await _sync_type_streaming("Movie", "movie")
    show_rows = await _sync_type_streaming("Series", "show")

    async def _sweep_and_finish(db: AsyncSession) -> None:
        await db.execute(
            delete(JellyfinMediaItem).where(
                JellyfinMediaItem.server_id == full_server_id,
                JellyfinMediaItem.type.in_(("movie", "show")),
                JellyfinMediaItem.synced_at < run_ts,
            )
        )
        srv = await db.get(JellyfinServer, creds.id)
        if srv is not None:
            ts = now_ms()
            srv.is_reachable = True
            srv.last_synced_at = ts
            srv.last_sync_error = None
            srv.updated_at = ts
        await db.commit()

    await write_with_retry(
        _sweep_and_finish, session_factory=session_factory, op="jellyfin_sync_finish_server",
    )
    logger.info(
        "Jellyfin sync server=%s complete: %d movie rows, %d shows (episodes fetched on-demand)",
        creds.name, movie_rows, show_rows,
    )


# ── Lazy per-show episode sync (bounded) ─────────────────────────────────
#
# Only reachable from POST handlers (explicit "load episodes" / series
# enqueue). Bounded three ways: (1) single-flight per (server, show) — two
# concurrent requests never fetch the same show twice; (2) per-show cooldown
# after an attempt that left the show without episodes (failure or empty
# upstream), so a retried request cannot hammer the server; (3) a hard
# timeout on the network fetch.

EPISODE_SYNC_COOLDOWN_S = 60.0
EPISODE_SYNC_TIMEOUT_S = 90.0
_EPISODE_SYNC_MAX_TRACKED = 2000
_EPISODE_SYNC_LOCKS: dict[tuple[str, str], asyncio.Lock] = {}
_EPISODE_SYNC_LAST_ATTEMPT: dict[tuple[str, str], float] = {}


def _prune_episode_attempts(now: float) -> None:
    if len(_EPISODE_SYNC_LAST_ATTEMPT) <= _EPISODE_SYNC_MAX_TRACKED:
        return
    for key, ts in list(_EPISODE_SYNC_LAST_ATTEMPT.items()):
        if now - ts >= EPISODE_SYNC_COOLDOWN_S:
            _EPISODE_SYNC_LAST_ATTEMPT.pop(key, None)
            lock = _EPISODE_SYNC_LOCKS.get(key)
            if lock is not None and not lock.locked():
                _EPISODE_SYNC_LOCKS.pop(key, None)


async def _show_has_episodes(session_factory, server_id: str, show_rk: str) -> bool:
    async def _do() -> bool:
        async with session_factory() as db:
            hit = (await db.execute(
                select(JellyfinMediaItem.rating_key).where(
                    JellyfinMediaItem.type == "episode",
                    JellyfinMediaItem.server_id == server_id,
                    JellyfinMediaItem.grandparent_rating_key == show_rk,
                ).limit(1)
            )).scalar()
            return hit is not None

    return await run_with_retry(_do, op="jellyfin_show_has_episodes")


async def _fetch_and_store_show_episodes(session_factory, server_id: str, show_rk: str) -> int:
    raw_srv_id = parse_jellyfin_server_id(server_id)
    if not raw_srv_id:
        return 0
    creds = await _load_creds(session_factory, raw_srv_id)
    if creds is None:
        return 0
    await _ensure_authed(session_factory, creds)
    raw_eps = await _call_with_reauth(
        session_factory,
        creds,
        lambda: jellyfin_api_service.list_series_episodes(
            creds.base_url, creds.access_token, creds.user_id, show_rk
        ),
    )
    ts = now_ms()
    ep_rows: list[dict[str, Any]] = []
    for raw in raw_eps:
        ep_rows.extend(_map_item_to_rows(raw, server_id=server_id, item_type="episode", synced_at=ts))
    await _upsert_items(session_factory, ep_rows)
    return len(ep_rows)


async def ensure_show_episodes_synced(db: AsyncSession, unification_id: str) -> None:
    """Lazy on-demand sync of episodes for one series (avoids syncing 500k+
    episodes upfront). WRITE path: call it from POST handlers only."""
    session_factory = _fresh_factory(db)

    async def _load_shows() -> list[tuple[str, str]]:
        async with session_factory() as s:
            rows = (await s.execute(
                select(JellyfinMediaItem.server_id, JellyfinMediaItem.rating_key).where(
                    JellyfinMediaItem.type == "show",
                    JellyfinMediaItem.unification_id == unification_id,
                )
            )).all()
            return [(r[0], r[1]) for r in rows]

    show_rows = await run_with_retry(_load_shows, op="jellyfin_load_shows")
    for server_id, show_rk in show_rows:
        key = (server_id, show_rk)
        lock = _EPISODE_SYNC_LOCKS.get(key)
        if lock is None:
            lock = asyncio.Lock()
            _EPISODE_SYNC_LOCKS[key] = lock
        async with lock:
            if await _show_has_episodes(session_factory, server_id, show_rk):
                continue
            now = time.monotonic()
            last = _EPISODE_SYNC_LAST_ATTEMPT.get(key)
            if last is not None and now - last < EPISODE_SYNC_COOLDOWN_S:
                logger.debug("Jellyfin episode sync for show=%s in cooldown, skipped", show_rk)
                continue
            _EPISODE_SYNC_LAST_ATTEMPT[key] = now
            _prune_episode_attempts(now)
            try:
                await asyncio.wait_for(
                    _fetch_and_store_show_episodes(session_factory, server_id, show_rk),
                    timeout=EPISODE_SYNC_TIMEOUT_S,
                )
            except Exception as exc:
                logger.warning(
                    "Jellyfin on-demand episode sync failed for show=%s server=%s: %s",
                    show_rk, server_id, _bounded_error(exc) or type(exc).__name__,
                )


async def run_full_sync(session_factory) -> dict[str, Any]:
    """Sync all configured Jellyfin servers (including `.env` default server)."""
    await _seed_env_server(session_factory)
    if not await _claim_sync(session_factory):
        return {"status": "already_running"}

    try:
        servers = await _load_all_creds(session_factory)
        if not servers:
            await _finish_sync(session_factory, error=None)
            return {"status": "empty", "servers": 0}

        errors: list[str] = []
        for creds in servers:
            try:
                await _sync_one_server(session_factory, creds)
            except Exception as exc:
                err_msg = _bounded_error(exc)
                logger.warning("Jellyfin sync failed for %s: %s", creds.name, err_msg)
                await _mark_server_error(session_factory, creds.id, err_msg)
                errors.append(f"{creds.name}: {err_msg}")

        summary_err = "; ".join(errors)[:300] if errors else None
        await _finish_sync(session_factory, error=summary_err)
        return {
            "status": "error" if errors and len(errors) == len(servers) else "ok",
            "servers": len(servers),
            "errors": errors,
        }
    except Exception as exc:
        await _finish_sync(session_factory, error=_bounded_error(exc))
        raise
