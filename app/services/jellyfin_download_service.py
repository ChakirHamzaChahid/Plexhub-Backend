"""Jellyfin-sourced download enqueue + worker-time URL resolution.

Mirrors `app.services.plex_download_service`:
  - `enqueue_jellyfin_selection`: turns structured operator selections into
    `DownloadJob` rows, reusing `download_service.compute_dest_path`,
    `find_non_terminal_job`, and `resolve_target_library`.
  - `resolve_job_urls`: called by `download_worker._run_job` at transfer time.
    Returns an ordered list `[download_url, stream_url]` embedding
    `api_key={access_token}` (NEVER logged or persisted).
"""
from __future__ import annotations

import logging
import uuid
from typing import Callable, Optional
from urllib.parse import urlencode

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.database import (
    DownloadBatch,
    DownloadJob,
    JellyfinMediaItem,
    JellyfinServer,
)
from app.services.download_service import (
    EnqueueResult,
    compute_dest_path,
    find_non_terminal_job,
    resolve_series_target_library,
    resolve_target_library,
)
from app.services.jellyfin_api_service import JellyfinApiError
from app.utils.db_retry import run_with_retry, session_factory_for, write_with_retry
from app.utils.server_id import is_jellyfin_server_id, parse_jellyfin_server_id
from app.utils.time import now_ms

logger = logging.getLogger("plexhub.download.jellyfin")

_DEFAULT_EXT = "mkv"

_CONTAINER_EXT_MAP = {
    "matroska": "mkv",
    "mkv": "mkv",
    "mp4": "mp4",
    "m4v": "m4v",
    "mpegts": "ts",
    "mov": "mov",
    "quicktime": "mov",
    "webm": "webm",
    "avi": "avi",
}


def _ext_for(item: JellyfinMediaItem) -> str:
    raw = (item.container or "").strip().lower().lstrip(".")
    if not raw:
        return _DEFAULT_EXT
    tokens = [t.strip() for t in raw.split(",") if t.strip()]
    for preferred, ext in _CONTAINER_EXT_MAP.items():
        if preferred in tokens:
            return ext
    return tokens[0] if tokens else _DEFAULT_EXT


def _build_episode_job(
    batch_id: str,
    ep: JellyfinMediaItem,
    show_title: str,
    unification_id: Optional[str],
    *,
    library: str,
) -> DownloadJob:
    """`library` is the SERIES-level root resolved once per batch by
    `resolve_series_target_library` — never re-derived from `ep.genres`."""
    dest_path = compute_dest_path(
        media_type="episode",
        title=show_title,
        year=None,
        season=ep.parent_index,
        episode=ep.index,
        ext=_ext_for(ep),
        target_library=library,
    )
    ts = now_ms()
    return DownloadJob(
        id=uuid.uuid4().hex,
        batch_id=batch_id,
        server_id=ep.server_id,
        rating_key=ep.rating_key,
        media_type="episode",
        unification_id=unification_id or None,
        title=ep.title or show_title,
        season=ep.parent_index,
        episode=ep.index,
        dest_path=dest_path,
        state="queued",
        bytes_total=None,
        bytes_done=0,
        attempts=0,
        created_at=ts,
        updated_at=ts,
    )


async def _persist_batch_and_jobs(
    db: AsyncSession,
    *,
    media_type: str,
    unification_id: str,
    scope: str,
    server_id: str,
    rating_key: str,
    batch_title: str,
    episodes: list[JellyfinMediaItem],
    show_title_for: Callable[[JellyfinMediaItem], Optional[str]],
    op: str,
    target_library: Optional[str] = None,
    show_genres: Optional[list[Optional[str]]] = None,
) -> EnqueueResult:
    """One `DownloadBatch` + one deduped `DownloadJob` per episode.

    Reads (dedup, library resolution) go through the request session `db`;
    the INSERTs go through `write_with_retry` — a FRESH session per attempt
    (pitfall 8: a same-session retry after a lock is a no-op or worse). The
    work closure rebuilds every ORM object from scratch, so it is replayable.
    The target library is resolved ONCE from series-level metadata.
    """
    library = await resolve_series_target_library(
        db, target_library=target_library, unification_id=unification_id,
        show_genres=show_genres,
    )
    batch_id = uuid.uuid4().hex

    # Ordered plan: an existing non-terminal job is reused as-is, a new one
    # is described as (episode, show_title) and materialized inside `_work`.
    plan: list[tuple[Optional[DownloadJob], Optional[tuple[JellyfinMediaItem, str]]]] = []
    seen_pk: set[tuple[str, str]] = set()
    for ep in episodes:
        # Nothing is flushed before `_work`, so autoflush can no longer dedup
        # a repeated pick against its own pending job: dedup explicitly.
        pk = (ep.server_id, ep.rating_key)
        if pk in seen_pk:
            continue
        seen_pk.add(pk)
        existing = await find_non_terminal_job(db, ep.server_id, ep.rating_key)
        if existing is not None:
            plan.append((existing, None))
            continue
        plan.append((None, (ep, show_title_for(ep) or "Unknown")))
    new_specs = [spec for _, spec in plan if spec is not None]

    async def _work(s: AsyncSession) -> list[DownloadJob]:
        s.add(DownloadBatch(
            id=batch_id,
            media_type=media_type or "show",
            unification_id=unification_id or None,
            title=batch_title,
            server_id=server_id,
            rating_key=rating_key,
            scope=scope,
            total_jobs=len(new_specs),
            created_at=now_ms(),
        ))
        new_jobs = [
            _build_episode_job(batch_id, ep, show_title, unification_id, library=library)
            for ep, show_title in new_specs
        ]
        s.add_all(new_jobs)
        await s.commit()
        return new_jobs

    created = iter(await write_with_retry(
        _work, session_factory=session_factory_for(db), op=op,
    ))
    jobs: list[DownloadJob] = [
        existing if existing is not None else next(created) for existing, _ in plan
    ]
    logger.info(
        "Jellyfin download enqueued: batch=%s title=%r jobs=%d (new=%d)",
        batch_id, batch_title, len(jobs), len(new_specs),
    )
    return EnqueueResult(jobs=jobs, batch_id=batch_id, error=None)


async def enqueue_jellyfin_selection(
    db: AsyncSession,
    *,
    media_type: str,
    unification_id: str,
    scope: str,
    server_id: Optional[str] = None,
    rating_key: Optional[str] = None,
    season_picks: Optional[list[tuple]] = None,
    episode_picks: Optional[list[tuple[str, str]]] = None,
    target_library: Optional[str] = None,
) -> EnqueueResult:
    """Enqueue 1..N Jellyfin download jobs from operator selection."""
    if media_type == "movie" or scope == "movie":
        if not server_id or not rating_key or not is_jellyfin_server_id(server_id):
            return EnqueueResult(jobs=[], batch_id=None, error="sélection invalide")
        item = await db.get(JellyfinMediaItem, (server_id, rating_key))
        if item is None or item.type != "movie":
            return EnqueueResult(jobs=[], batch_id=None, error="Média Jellyfin introuvable")
        existing = await find_non_terminal_job(db, server_id, rating_key)
        if existing is not None:
            return EnqueueResult(jobs=[existing], batch_id=existing.batch_id, error=None)

        eff_lib = resolve_target_library(
            "movie", target_library=target_library, genres=item.genres,
        )
        dest_path = compute_dest_path(
            media_type="movie",
            title=item.title,
            year=item.year,
            season=None,
            episode=None,
            ext=_ext_for(item),
            target_library=eff_lib,
        )
        job_id = uuid.uuid4().hex
        job_unif = unification_id or item.unification_id or None
        job_title = item.title

        async def _work_movie(s: AsyncSession) -> DownloadJob:
            # Replayable: a brand-new ORM object on every (fresh-session) attempt.
            ts = now_ms()
            job = DownloadJob(
                id=job_id,
                batch_id=None,
                server_id=server_id,
                rating_key=rating_key,
                media_type="movie",
                unification_id=job_unif,
                title=job_title,
                season=None,
                episode=None,
                dest_path=dest_path,
                state="queued",
                bytes_total=None,
                bytes_done=0,
                attempts=0,
                created_at=ts,
                updated_at=ts,
            )
            s.add(job)
            await s.commit()
            return job

        job = await write_with_retry(
            _work_movie, session_factory=session_factory_for(db), op="enqueue_jellyfin_movie",
        )
        return EnqueueResult(jobs=[job], batch_id=None, error=None)

    if scope == "series_all":
        if not server_id or not rating_key or not is_jellyfin_server_id(server_id):
            return EnqueueResult(jobs=[], batch_id=None, error="sélection invalide")
        show = await db.get(JellyfinMediaItem, (server_id, rating_key))
        if show is None or show.type != "show":
            return EnqueueResult(jobs=[], batch_id=None, error="Série Jellyfin introuvable")
        if show.unification_id:
            from app.services.jellyfin_sync_service import ensure_show_episodes_synced
            await ensure_show_episodes_synced(db, show.unification_id)
        eps = (await db.execute(
            select(JellyfinMediaItem).where(
                JellyfinMediaItem.server_id == server_id,
                JellyfinMediaItem.type == "episode",
                JellyfinMediaItem.grandparent_rating_key == rating_key,
            ).order_by(JellyfinMediaItem.parent_index.asc(), JellyfinMediaItem.index.asc())
        )).scalars().all()
        by_se: dict[tuple[int, int], JellyfinMediaItem] = {}
        for ep in eps:
            key = (ep.parent_index or 0, ep.index or 0)
            cur = by_se.get(key)
            if cur is None or ((ep.height or -1, ep.part_size or -1) > (cur.height or -1, cur.part_size or -1)):
                by_se[key] = ep
        deduped = sorted(by_se.values(), key=lambda e: (e.parent_index or 0, e.index or 0))
        if not deduped:
            return EnqueueResult(jobs=[], batch_id=None, error="Aucun épisode disponible")
        return await _persist_batch_and_jobs(
            db,
            media_type="show",
            unification_id=unification_id,
            scope="series_all",
            server_id=server_id,
            rating_key=rating_key,
            batch_title=show.title,
            episodes=deduped,
            show_title_for=lambda _ep: show.title,
            op="enqueue_jellyfin_series_all",
            target_library=target_library,
            show_genres=[show.genres],
        )

    if scope == "seasons":
        picks = season_picks or []
        if not picks:
            return EnqueueResult(jobs=[], batch_id=None, error="Aucune saison sélectionnée")
        episodes: list[JellyfinMediaItem] = []
        show_titles: dict[tuple[str, str], str] = {}
        show_genres: list[Optional[str]] = []
        from app.services.jellyfin_catalog_service import episode_profile_id

        for pick in picks:
            season_num = pick[0]
            srv_id = pick[1]
            show_rk = pick[2]
            profile_id = pick[3] if len(pick) > 3 else None
            if not is_jellyfin_server_id(srv_id):
                continue
            show = await db.get(JellyfinMediaItem, (srv_id, show_rk))
            if show is None or show.type != "show":
                continue
            if (srv_id, show_rk) not in show_titles:
                show_genres.append(show.genres)
            show_titles[(srv_id, show_rk)] = show.title
            eps = (await db.execute(
                select(JellyfinMediaItem).where(
                    JellyfinMediaItem.server_id == srv_id,
                    JellyfinMediaItem.type == "episode",
                    JellyfinMediaItem.grandparent_rating_key == show_rk,
                    JellyfinMediaItem.parent_index == season_num,
                ).order_by(JellyfinMediaItem.index.asc())
            )).scalars().all()
            by_idx: dict[int, JellyfinMediaItem] = {}
            for ep in eps:
                if profile_id and episode_profile_id(ep) != profile_id:
                    continue
                idx = ep.index or 0
                cur = by_idx.get(idx)
                if cur is None or ((ep.height or -1, ep.part_size or -1) > (cur.height or -1, cur.part_size or -1)):
                    by_idx[idx] = ep
            # Fallback for any episode missing that exact profile
            if profile_id:
                for ep in eps:
                    idx = ep.index or 0
                    if idx not in by_idx:
                        by_idx[idx] = ep
            episodes.extend(sorted(by_idx.values(), key=lambda e: e.index or 0))

        if not episodes:
            return EnqueueResult(jobs=[], batch_id=None, error="Aucun épisode disponible")
        first_srv, first_rk = picks[0][1], picks[0][2]
        batch_title = show_titles.get((first_srv, first_rk)) or "Série"
        return await _persist_batch_and_jobs(
            db,
            media_type="show",
            unification_id=unification_id,
            scope="seasons",
            server_id=first_srv,
            rating_key=first_rk,
            batch_title=batch_title,
            episodes=episodes,
            show_title_for=lambda ep: show_titles.get((ep.server_id, ep.grandparent_rating_key or "")) or ep.series_title,
            op="enqueue_jellyfin_seasons",
            target_library=target_library,
            show_genres=show_genres,
        )

    if scope == "episodes":
        picks = episode_picks or []
        if not picks:
            return EnqueueResult(jobs=[], batch_id=None, error="Aucun épisode sélectionné")
        episodes: list[JellyfinMediaItem] = []
        show_titles: dict[tuple[str, str], str] = {}
        show_genres: list[Optional[str]] = []
        for srv_id, ep_rk in picks:
            if not is_jellyfin_server_id(srv_id):
                continue
            ep = await db.get(JellyfinMediaItem, (srv_id, ep_rk))
            if ep is None or ep.type != "episode":
                continue
            episodes.append(ep)
            if ep.grandparent_rating_key and (srv_id, ep.grandparent_rating_key) not in show_titles:
                show = await db.get(JellyfinMediaItem, (srv_id, ep.grandparent_rating_key))
                if show is not None:
                    show_titles[(srv_id, ep.grandparent_rating_key)] = show.title
                    show_genres.append(show.genres)

        if not episodes:
            return EnqueueResult(jobs=[], batch_id=None, error="Aucun épisode valide")
        first_ep = episodes[0]
        batch_title = (
            show_titles.get((first_ep.server_id, first_ep.grandparent_rating_key or ""))
            or first_ep.series_title
            or first_ep.title
        )
        return await _persist_batch_and_jobs(
            db,
            media_type="show",
            unification_id=unification_id,
            scope="episodes",
            server_id=first_ep.server_id,
            rating_key=first_ep.rating_key,
            batch_title=batch_title,
            episodes=episodes,
            show_title_for=lambda ep: show_titles.get((ep.server_id, ep.grandparent_rating_key or "")) or ep.series_title,
            op="enqueue_jellyfin_episodes",
            target_library=target_library,
            show_genres=show_genres,
        )

    return EnqueueResult(jobs=[], batch_id=None, error=f"scope invalide: {scope}")


async def resolve_job_urls(session_factory, job: DownloadJob) -> list[str]:
    """Resolve ordered download + direct-stream URLs for a `jellyfin_*` job.

    Returns `[download_url, stream_url]` (never logged or persisted).
    """
    if not is_jellyfin_server_id(job.server_id):
        return []
    raw_server_id = parse_jellyfin_server_id(job.server_id)
    if not raw_server_id:
        return []

    async def _do() -> tuple[Optional[JellyfinServer], Optional[JellyfinMediaItem]]:
        async with session_factory() as db:
            server = await db.get(JellyfinServer, raw_server_id)
            item = await db.get(JellyfinMediaItem, (job.server_id, job.rating_key))
            return server, item

    server, item = await run_with_retry(_do, op="resolve_jellyfin_job_url")
    if server is None or item is None:
        return []
    if not server.base_url:
        return []

    # Re-auth once if the stored token is missing/expired (401 on a cheap
    # probe), through the same per-server serialized path as the catalogue
    # sync — concurrent jobs of one server never re-authenticate twice.
    from app.services.jellyfin_sync_service import get_valid_token

    try:
        token_pair = await get_valid_token(session_factory, raw_server_id)
    except JellyfinApiError as exc:
        logger.warning("Jellyfin re-auth failed for job %s: %s", job.id, str(exc)[:200])
        return []
    if not token_pair or not token_pair[0]:
        return []

    base = server.base_url.rstrip("/")
    token = token_pair[0]
    item_id = item.jellyfin_item_id or item.rating_key.split("::", 1)[0]
    ext = _ext_for(item)

    dl_params: dict[str, str] = {"api_key": token}
    stream_params: dict[str, str] = {"static": "true", "api_key": token}
    if item.media_source_id:
        dl_params["mediaSourceId"] = item.media_source_id
        stream_params["MediaSourceId"] = item.media_source_id

    return [
        f"{base}/Items/{item_id}/Download?{urlencode(dl_params)}",
        f"{base}/Videos/{item_id}/stream.{ext}?{urlencode(stream_params)}",
    ]
