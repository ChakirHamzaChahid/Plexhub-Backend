"""Background prefetch queue for missing `tmdb_details` rows (Plan B6).

When `POST /api/meta/lookup` matches a `tmdbId` that has no local `tmdb_details`
row yet, it enqueues `(media_type, tmdb_id)` here and returns immediately with
`detailsPending=true`. A single background drain task fetches TMDb details at a
rate well below TMDb quotas and persists them into `meta_local.db` so the next
lookup gets `certFr`, `certUs`, `minAge`, and `tmdbRating`.
"""
from __future__ import annotations

import asyncio
from collections import deque
import logging
from typing import Optional

import httpx

from app.config import settings
from app.services.meta_local_db import ensure_schema, open_meta_connection
from app.services.meta_v2_v3_sync_service import TMDB_API_BASE, _parse_tmdb_detail_row
from app.utils import metrics
from app.utils.tasks import create_background_task

logger = logging.getLogger("plexhub.meta_prefetch")

_queue: deque[tuple[str, int]] = deque()
_queued_set: set[tuple[str, int]] = set()
_in_flight: set[tuple[str, int]] = set()
_drain_task: Optional[asyncio.Task] = None


def _update_gauge() -> None:
    metrics.meta_details_prefetch_queue_size.set(len(_queue))


def is_prefetch_enabled() -> bool:
    return bool(settings.META_DETAILS_PREFETCH_ENABLED and settings.TMDB_API_KEY)


def enqueue_missing_details(targets: list[tuple[str, int]]) -> set[tuple[str, int]]:
    """Enqueue `(media_type, tmdb_id)` pairs for background TMDb detail fetch.

    Returns the subset of *targets* that are queued or currently in-flight
    (used to set `detailsPending=True` on lookup results). Never blocks.
    """
    if not targets or not is_prefetch_enabled():
        return set()

    max_q = max(1, int(settings.META_DETAILS_PREFETCH_MAX_QUEUE))
    pending: set[tuple[str, int]] = set()
    added = False

    for raw_type, raw_id in targets:
        mtype = "show" if raw_type == "show" else "movie"
        if not isinstance(raw_id, int) or raw_id <= 0:
            continue
        key = (mtype, raw_id)
        if key in _queued_set or key in _in_flight:
            pending.add(key)
            continue
        if len(_queue) >= max_q:
            metrics.meta_details_prefetch_total.labels(result="dropped").inc()
            continue
        _queue.append(key)
        _queued_set.add(key)
        pending.add(key)
        added = True
        metrics.meta_details_prefetch_total.labels(result="enqueued").inc()

    _update_gauge()
    if added:
        _ensure_drain_task()
    return pending


def _ensure_drain_task() -> None:
    global _drain_task
    if _drain_task is not None and not _drain_task.done():
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    _ = loop
    _drain_task = create_background_task(_drain_loop(), name="meta_details_prefetch")


def _store_tmdb_detail_row(row_tuple: tuple) -> None:
    conn = open_meta_connection()
    try:
        ensure_schema(conn)
        conn.execute(
            """
            INSERT OR REPLACE INTO tmdb_details (
                media_type, tmdb_id, imdb_id, title, original_title, release_year,
                cert_fr, cert_us, genres, overview, poster_path, backdrop_path,
                vote_average, vote_count, adult, fetched_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            row_tuple,
        )
        conn.commit()
    finally:
        conn.close()


def _has_tmdb_detail(media_type: str, tmdb_id: int) -> bool:
    conn = open_meta_connection(readonly=True)
    try:
        row = conn.execute(
            "SELECT 1 FROM tmdb_details WHERE media_type = ? AND tmdb_id = ? LIMIT 1",
            (media_type, tmdb_id),
        ).fetchone()
        return row is not None
    finally:
        conn.close()


async def _fetch_one(client: httpx.AsyncClient, media_type: str, tmdb_id: int) -> None:
    if not settings.TMDB_API_KEY:
        return
    if await asyncio.to_thread(_has_tmdb_detail, media_type, tmdb_id):
        return

    ep = "movie" if media_type == "movie" else "tv"
    append = (
        "release_dates,external_ids,credits,videos"
        if media_type == "movie"
        else "content_ratings,external_ids,credits,videos"
    )
    try:
        resp = await client.get(
            f"{TMDB_API_BASE}/{ep}/{tmdb_id}",
            params={
                "api_key": settings.TMDB_API_KEY,
                "language": settings.TMDB_LANGUAGE or "fr-FR",
                "append_to_response": append,
            },
        )
        if resp.status_code == 404:
            metrics.meta_details_prefetch_total.labels(result="not_found").inc()
            return
        if resp.status_code == 429:
            retry_after = float(resp.headers.get("Retry-After", "2") or "2")
            await asyncio.sleep(min(max(retry_after, 1.0), 10.0))
            metrics.meta_details_prefetch_total.labels(result="error").inc()
            return
        resp.raise_for_status()
        payload = resp.json()
        if not isinstance(payload, dict):
            metrics.meta_details_prefetch_total.labels(result="error").inc()
            return
        row_tuple = _parse_tmdb_detail_row(media_type, tmdb_id, payload)
        await asyncio.to_thread(_store_tmdb_detail_row, row_tuple)
        # Same call also carries B7/B11 extras: keep them, so /detail does not refetch.
        from app.services.meta_consolidator_service import cache_tmdb_extras  # lazy: avoids an import cycle
        await asyncio.to_thread(cache_tmdb_extras, media_type, tmdb_id, payload)
        metrics.meta_details_prefetch_total.labels(result="fetched").inc()
    except Exception as exc:
        logger.debug("meta prefetch failed for %s:%s (%s)", media_type, tmdb_id, type(exc).__name__)
        metrics.meta_details_prefetch_total.labels(result="error").inc()


async def _drain_loop() -> None:
    global _drain_task
    try:
        async with httpx.AsyncClient(timeout=15.0, follow_redirects=True) as client:
            while _queue:
                if not is_prefetch_enabled():
                    _queue.clear()
                    _queued_set.clear()
                    _update_gauge()
                    break
                key = _queue.popleft()
                _queued_set.discard(key)
                _in_flight.add(key)
                _update_gauge()
                try:
                    await _fetch_one(client, key[0], key[1])
                finally:
                    _in_flight.discard(key)
                if _queue:
                    interval = max(0.0, float(settings.META_DETAILS_PREFETCH_INTERVAL_S))
                    if interval > 0:
                        await asyncio.sleep(interval)
    finally:
        _update_gauge()
        if not _queue:
            _drain_task = None


async def wait_prefetch_idle(timeout: float = 5.0) -> None:
    """Await the current background drain task (helper for tests)."""
    task = _drain_task
    if task is not None and not task.done():
        await asyncio.wait_for(asyncio.shield(task), timeout=timeout)


def reset_prefetch_state() -> None:
    """Clear queue state (for test isolation)."""
    global _drain_task
    if _drain_task is not None and not _drain_task.done():
        _drain_task.cancel()
    _drain_task = None
    _queue.clear()
    _queued_set.clear()
    _in_flight.clear()
    _update_gauge()
