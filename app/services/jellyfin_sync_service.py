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
from datetime import datetime, timezone
from typing import Any, Optional
from urllib.parse import urlparse

from sqlalchemy import delete, select, update
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.models.database import JellyfinMediaItem, JellyfinServer, JellyfinSyncStatus
from app.services.jellyfin_api_service import (
    JellyfinApiError,
    jellyfin_api_service,
    normalize_base_url,
)
from app.utils.db_retry import run_with_retry
from app.utils.server_id import build_jellyfin_server_id, parse_jellyfin_server_id
from app.utils.time import now_ms

logger = logging.getLogger("plexhub.jellyfin_sync")

_PAGE_SIZE = 500
_SYNC_BATCH_SIZE = 200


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


async def _upsert_items(db: AsyncSession, rows: list[dict[str, Any]]) -> None:
    if not rows:
        return
    for i in range(0, len(rows), _SYNC_BATCH_SIZE):
        chunk = rows[i:i + _SYNC_BATCH_SIZE]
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


def _env_server_id(base_url: str) -> str:
    digest = hashlib.sha1(base_url.encode("utf-8")).hexdigest()[:12]
    return f"env_{digest}"


async def ensure_env_server_seeded(db: AsyncSession) -> Optional[JellyfinServer]:
    """Seed or update the default Jellyfin server from `.env` if configured."""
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

    hostname = urlparse(norm_url).hostname or norm_url
    srv = JellyfinServer(
        id=_env_server_id(norm_url),
        name=hostname,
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
    ts = now_ms()

    existing = await db.get(JellyfinServer, auth.server_id)
    if existing is None:
        existing = (
            await db.execute(select(JellyfinServer).where(JellyfinServer.base_url == norm_url))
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
        await db.commit()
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
    db.add(srv)
    await db.commit()
    return srv


async def delete_server(db: AsyncSession, server_id: str) -> bool:
    """Delete a Jellyfin server and all its synced media items."""
    raw_id = parse_jellyfin_server_id(server_id) or server_id
    srv = await db.get(JellyfinServer, raw_id)
    if srv is None:
        return False
    full_server_id = build_jellyfin_server_id(srv.id)
    await db.execute(delete(JellyfinMediaItem).where(JellyfinMediaItem.server_id == full_server_id))
    await db.execute(delete(JellyfinServer).where(JellyfinServer.id == srv.id))
    await db.commit()
    return True


async def _ensure_status_row(db: AsyncSession) -> None:
    stmt = sqlite_insert(JellyfinSyncStatus).values(id=1, state="idle").on_conflict_do_nothing(
        index_elements=["id"]
    )
    await db.execute(stmt)
    await db.commit()


async def _claim_sync(db: AsyncSession) -> bool:
    await _ensure_status_row(db)
    ts = now_ms()
    res = await db.execute(
        update(JellyfinSyncStatus)
        .where(JellyfinSyncStatus.id == 1, JellyfinSyncStatus.state == "idle")
        .values(state="running", started_at=ts, error=None)
    )
    await db.commit()
    return (res.rowcount or 0) > 0


async def _finish_sync(db: AsyncSession, *, error: Optional[str] = None) -> None:
    await db.execute(
        update(JellyfinSyncStatus)
        .where(JellyfinSyncStatus.id == 1)
        .values(state="idle", finished_at=now_ms(), error=error)
    )
    await db.commit()


async def reap_sync_status(session_factory) -> None:
    """Reset stale `running` status back to `idle` on master startup."""
    async with session_factory() as db:
        await _ensure_status_row(db)
        await db.execute(
            update(JellyfinSyncStatus)
            .where(JellyfinSyncStatus.id == 1, JellyfinSyncStatus.state == "running")
            .values(state="idle", finished_at=now_ms(), error="interrompu au redémarrage")
        )
        await db.commit()


async def _ensure_authed(db: AsyncSession, srv: JellyfinServer) -> None:
    if srv.access_token and srv.user_id:
        return
    if not srv.password:
        raise JellyfinApiError("Mot de passe manquant pour l'authentification")
    auth = await jellyfin_api_service.authenticate(srv.base_url, srv.username, srv.password)
    srv.access_token = auth.access_token
    srv.user_id = auth.user_id
    if srv.from_env and auth.server_name:
        srv.name = auth.server_name
    await run_with_retry(db.commit, op="jellyfin_auth_commit")


async def _sync_one_server(db: AsyncSession, srv: JellyfinServer) -> None:
    full_server_id = build_jellyfin_server_id(srv.id)
    run_ts = now_ms()
    await _ensure_authed(db, srv)

    async def _fetch_page(jf_type: str, start: int) -> tuple[list[dict[str, Any]], int]:
        try:
            return await jellyfin_api_service.list_items(
                srv.base_url,
                srv.access_token,
                srv.user_id,
                jf_type,
                start_index=start,
                limit=_PAGE_SIZE,
            )
        except JellyfinApiError as exc:
            if "HTTP 401" in str(exc) and srv.password:
                auth = await jellyfin_api_service.authenticate(
                    srv.base_url, srv.username, srv.password
                )
                srv.access_token = auth.access_token
                srv.user_id = auth.user_id
                await run_with_retry(db.commit, op="jellyfin_reauth_commit")
                return await jellyfin_api_service.list_items(
                    srv.base_url,
                    srv.access_token,
                    srv.user_id,
                    jf_type,
                    start_index=start,
                    limit=_PAGE_SIZE,
                )
            raise

    async def _sync_type_streaming(jf_type: str, local_type: str) -> int:
        first_items, total = await _fetch_page(jf_type, 0)
        count = 0
        first_rows: list[dict[str, Any]] = []
        for raw in first_items:
            first_rows.extend(
                _map_item_to_rows(raw, server_id=full_server_id, item_type=local_type, synced_at=run_ts)
            )
        if first_rows:
            await _upsert_items(db, first_rows)
            await run_with_retry(db.commit, op=f"jellyfin_upsert_{local_type}")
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
                await _upsert_items(db, wave_rows)
                await run_with_retry(db.commit, op=f"jellyfin_upsert_{local_type}")
                count += len(wave_rows)
            if (i + wave_size) % 25 == 0 or i + wave_size >= len(offsets):
                logger.info(
                    "Jellyfin sync server=%s %s: %d/%d",
                    srv.name, local_type, min(offsets[min(i + wave_size - 1, len(offsets) - 1)] + _PAGE_SIZE, total), total,
                )
        return count

    movie_rows = await _sync_type_streaming("Movie", "movie")
    show_rows = await _sync_type_streaming("Series", "show")

    await db.execute(
        delete(JellyfinMediaItem).where(
            JellyfinMediaItem.server_id == full_server_id,
            JellyfinMediaItem.type.in_(("movie", "show")),
            JellyfinMediaItem.synced_at < run_ts,
        )
    )
    srv.is_reachable = True
    srv.last_synced_at = now_ms()
    srv.last_sync_error = None
    srv.updated_at = now_ms()
    await run_with_retry(db.commit, op="jellyfin_sync_finish_server")
    logger.info(
        "Jellyfin sync server=%s complete: %d movie rows, %d shows (episodes fetched on-demand)",
        srv.name, movie_rows, show_rows,
    )


async def ensure_show_episodes_synced(db: AsyncSession, unification_id: str) -> None:
    """Lazy on-demand sync of episodes for a single series (avoids syncing 500k+ episodes upfront)."""
    show_rows = (await db.execute(
        select(JellyfinMediaItem.server_id, JellyfinMediaItem.rating_key).where(
            JellyfinMediaItem.type == "show",
            JellyfinMediaItem.unification_id == unification_id,
        )
    )).all()
    if not show_rows:
        return

    for server_id, show_rk in show_rows:
        existing_count = (await db.execute(
            select(JellyfinMediaItem.rating_key).where(
                JellyfinMediaItem.type == "episode",
                JellyfinMediaItem.server_id == server_id,
                JellyfinMediaItem.grandparent_rating_key == show_rk,
            ).limit(1)
        )).scalar()
        if existing_count is not None:
            continue

        raw_srv_id = parse_jellyfin_server_id(server_id)
        if not raw_srv_id:
            continue
        srv = await db.get(JellyfinServer, raw_srv_id)
        if srv is None:
            continue
        try:
            await _ensure_authed(db, srv)
            raw_eps = await jellyfin_api_service.list_series_episodes(
                srv.base_url, srv.access_token, srv.user_id, show_rk
            )
            ts = now_ms()
            ep_rows: list[dict[str, Any]] = []
            for raw in raw_eps:
                ep_rows.extend(
                    _map_item_to_rows(raw, server_id=server_id, item_type="episode", synced_at=ts)
                )
            if ep_rows:
                await _upsert_items(db, ep_rows)
                await run_with_retry(db.commit, op="jellyfin_upsert_show_episodes")
        except Exception as exc:
            logger.warning(
                "Jellyfin on-demand episode sync failed for show=%s server=%s: %s",
                show_rk, srv.name, _bounded_error(exc),
            )


async def run_full_sync(session_factory) -> dict[str, Any]:
    """Sync all configured Jellyfin servers (including `.env` default server)."""
    async with session_factory() as db:
        await ensure_env_server_seeded(db)
        claimed = await _claim_sync(db)
        if not claimed:
            return {"status": "already_running"}

        try:
            servers = (await db.execute(select(JellyfinServer))).scalars().all()
            if not servers:
                await _finish_sync(db, error=None)
                return {"status": "empty", "servers": 0}

            errors: list[str] = []
            for srv in servers:
                try:
                    await _sync_one_server(db, srv)
                except Exception as exc:
                    err_msg = _bounded_error(exc)
                    logger.warning("Jellyfin sync failed for %s: %s", srv.name, err_msg)
                    srv.is_reachable = False
                    srv.last_sync_error = err_msg
                    srv.updated_at = now_ms()
                    await db.commit()
                    errors.append(f"{srv.name}: {err_msg}")

            summary_err = "; ".join(errors)[:300] if errors else None
            await _finish_sync(db, error=summary_err)
            return {
                "status": "error" if errors and len(errors) == len(servers) else "ok",
                "servers": len(servers),
                "errors": errors,
            }
        except Exception as exc:
            await _finish_sync(db, error=_bounded_error(exc))
            raise
