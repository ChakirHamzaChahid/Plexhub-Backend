"""Local metadata lookup & status API (`/api/meta/*`, Backend v1).

Mounted under `/api` with `verify_backend_secret` in `app/main.py` so paired
PlexHubTV clients can call `POST /api/meta/lookup` and `GET /api/meta/status`
using their existing `X-API-Key`. `POST /api/meta/sync` lives on
`admin_router` (self-prefixed, master key only, no JSON mount guard).

Router-wide, after the mount guard: `require_meta_enabled` (503 fail-closed
while `META_LOCAL_ENABLED=false`, same convention as DAV) then
`enforce_meta_rate_limit` (per-key sliding window, `META_RATE_LIMIT_PER_MINUTE`).
"""
from __future__ import annotations

import asyncio
import logging
import math
from typing import Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Request, status
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import Principal, verify_master_key
from app.config import settings
from app.db.database import async_session_factory, get_db
from app.services import (
    meta_consolidator_service,
    meta_lookup_service,
    meta_proxy_service,
    meta_sync_service,
    meta_v2_v3_sync_service,
)
from app.services.meta_proxy_service import MetaProxyError
from app.utils import rate_limit
from app.utils.tasks import create_background_task

logger = logging.getLogger("plexhub.api.meta")

# Strict IMDb id format (422 on anything else, before any outbound call).
IMDB_ID_PATTERN = r"^tt\d{5,10}$"
# Fanart.tv id: TMDb/TVDB numeric id, or an IMDb id (movies).
FANART_ID_PATTERN = r"^(?:\d{1,10}|tt\d{5,10})$"
RATE_LIMIT_WINDOW_SECONDS = 60


async def require_meta_enabled() -> None:
    """503 fail-closed while the local meta API is disabled (opt-in)."""
    if not settings.META_LOCAL_ENABLED:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Local metadata API disabled (META_LOCAL_ENABLED=false)",
        )


async def enforce_meta_rate_limit(request: Request) -> None:
    """Per-API-key sliding window (60 s, `META_RATE_LIMIT_PER_MINUTE`, `<= 0`
    disables). Keyed by `Principal.key_id` ("master" for the master secret),
    never by IP. Runs after the mount guard, which sets the principal."""
    limit = settings.META_RATE_LIMIT_PER_MINUTE
    if limit <= 0:
        return
    principal = getattr(request.state, "principal", None)
    if not isinstance(principal, Principal):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid API key")
    bucket = "master" if principal.is_master else principal.key_id
    if not bucket:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid API key")
    try:
        rate_limit.meta_rate_limiter.hit(
            bucket, max_events=limit, window_seconds=RATE_LIMIT_WINDOW_SECONDS,
        )
    except rate_limit.RateLimitExceeded as exc:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Too many requests for this API key",
            headers={"Retry-After": str(max(1, math.ceil(exc.retry_after_seconds)))},
        ) from None


async def enforce_meta_admin_rate_limit() -> None:
    """Rate limit for `admin_router`: `verify_master_key` already proved the
    caller is the master (no `Principal` is set without the JSON mount guard),
    so the bucket is always "master"."""
    limit = settings.META_RATE_LIMIT_PER_MINUTE
    if limit <= 0:
        return
    try:
        rate_limit.meta_rate_limiter.hit(
            "master", max_events=limit, window_seconds=RATE_LIMIT_WINDOW_SECONDS,
        )
    except rate_limit.RateLimitExceeded as exc:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Too many requests for this API key",
            headers={"Retry-After": str(max(1, math.ceil(exc.retry_after_seconds)))},
        ) from None


router = APIRouter(
    prefix="/meta",
    tags=["meta"],
    dependencies=[Depends(require_meta_enabled), Depends(enforce_meta_rate_limit)],
)


class MetaLookupItemIn(BaseModel):
    imdbId: Optional[str] = Field(default=None, max_length=32)
    tmdbId: Optional[int] = Field(default=None, ge=1)
    title: Optional[str] = Field(default=None, max_length=300)
    year: Optional[int] = Field(default=None, ge=1850, le=2100)
    type: Optional[Literal["movie", "show"]] = None


class MetaLookupRequest(BaseModel):
    items: list[MetaLookupItemIn] = Field(..., min_length=1, max_length=500)


class MetaLookupItemOut(BaseModel):
    index: int
    matched: bool
    # "id" (resolved from the imdbId/tmdbId sent), "title_year", "title",
    # "aka_year" / "aka" (matched via localized/alternative IMDb title), or
    # null when nothing matched. A title-only or aka-only match is the weakest signal.
    matchMethod: Optional[Literal["id", "title_year", "title", "aka_year", "aka"]] = None
    imdbId: Optional[str] = None
    tmdbId: Optional[int] = None
    tvdbId: Optional[int] = None
    tvmazeId: Optional[int] = None
    malId: Optional[int] = None
    anilistId: Optional[int] = None
    kitsuId: Optional[int] = None
    anidbId: Optional[int] = None
    title: Optional[str] = None
    localizedTitle: Optional[str] = None
    year: Optional[int] = None
    rating: Optional[float] = None
    votes: Optional[int] = None
    tmdbRating: Optional[float] = None
    tmdbVotes: Optional[int] = None
    isAdult: Optional[bool] = None
    certification: Optional[str] = None
    certFr: Optional[str] = None
    certUs: Optional[str] = None
    sources: dict[str, str] = Field(default_factory=dict)


class MetaLookupResponse(BaseModel):
    results: list[MetaLookupItemOut]


class MetaSourceStatusOut(BaseModel):
    source: str
    state: str
    lastUpdatedAt: Optional[int] = None
    fileDate: Optional[str] = None
    rowCount: int
    error: Optional[str] = None


class MetaStatusResponse(BaseModel):
    enabled: bool
    sources: list[MetaSourceStatusOut]


class MetaResolveRequest(BaseModel):
    imdbId: Optional[str] = Field(default=None, pattern=IMDB_ID_PATTERN)
    tmdbId: Optional[int] = Field(default=None, ge=1)
    tvdbId: Optional[int] = Field(default=None, ge=1)
    tvmazeId: Optional[int] = Field(default=None, ge=1)
    malId: Optional[int] = Field(default=None, ge=1)
    anilistId: Optional[int] = Field(default=None, ge=1)
    title: Optional[str] = Field(default=None, max_length=300)
    year: Optional[int] = Field(default=None, ge=1850, le=2100)
    type: Optional[Literal["movie", "show"]] = None
    refresh: bool = False


@router.post("/resolve")
async def resolve_consolidated_media(
    payload: MetaResolveRequest,
    db: AsyncSession = Depends(get_db),
):
    """Aggregate complete media metadata across all local & cached scrapers."""
    return await meta_consolidator_service.resolve_consolidated_media(
        db,
        imdb_id=payload.imdbId,
        tmdb_id=payload.tmdbId,
        tvdb_id=payload.tvdbId,
        tvmaze_id=payload.tvmazeId,
        mal_id=payload.malId,
        anilist_id=payload.anilistId,
        title=payload.title,
        year=payload.year,
        media_type=payload.type,
        refresh=payload.refresh,
    )


@router.get("/detail")
async def get_consolidated_media_detail(
    imdbId: Optional[str] = Query(default=None, pattern=IMDB_ID_PATTERN),
    tmdbId: Optional[int] = Query(default=None, ge=1),
    tvdbId: Optional[int] = Query(default=None, ge=1),
    tvmazeId: Optional[int] = Query(default=None, ge=1),
    malId: Optional[int] = Query(default=None, ge=1),
    anilistId: Optional[int] = Query(default=None, ge=1),
    title: Optional[str] = Query(default=None, max_length=300),
    year: Optional[int] = Query(default=None, ge=1850, le=2100),
    type: Optional[Literal["movie", "show"]] = Query(default=None),
    refresh: bool = Query(default=False),
    db: AsyncSession = Depends(get_db),
):
    """GET alias for consolidated media detail across all scrapers."""
    return await meta_consolidator_service.resolve_consolidated_media(
        db,
        imdb_id=imdbId,
        tmdb_id=tmdbId,
        tvdb_id=tvdbId,
        tvmaze_id=tvmazeId,
        mal_id=malId,
        anilist_id=anilistId,
        title=title,
        year=year,
        media_type=type,
        refresh=refresh,
    )


@router.post("/lookup", response_model=MetaLookupResponse)
async def lookup_metadata_batch(
    payload: MetaLookupRequest,
):
    """Batch local metadata lookup (IMDb dumps + TMDb exports + anime + TVmaze)."""
    raw_items = [it.model_dump() for it in payload.items]
    results = await meta_lookup_service.batch_lookup(None, raw_items)
    return MetaLookupResponse(results=[MetaLookupItemOut(**r) for r in results])


@router.get("/status", response_model=MetaStatusResponse)
async def get_meta_status():
    """Return freshness and row counts of each local metadata dump."""
    sources = await asyncio.to_thread(meta_sync_service.get_all_source_statuses)
    return MetaStatusResponse(
        enabled=settings.META_LOCAL_ENABLED,
        sources=[MetaSourceStatusOut(**s) for s in sources],
    )


@router.get("/episodes/{imdb_id}")
async def get_imdb_series_episodes(imdb_id: str = Path(..., pattern=IMDB_ID_PATTERN)):
    """Return episodes for an IMDb series (`tt...`) from `imdb_episodes`."""
    episodes = await meta_lookup_service.get_series_episodes(imdb_id)
    return {"imdbId": imdb_id, "episodes": episodes}


# Master-only route on its own self-prefixed router (Pattern C, like
# `/api/admin/*`): mounted WITHOUT `verify_backend_secret`, so a scoped key
# gets the uniform 401 "Master key required" instead of the JSON guard's 403.
admin_router = APIRouter(
    prefix="/api/meta",
    tags=["meta"],
    dependencies=[
        Depends(verify_master_key),
        Depends(require_meta_enabled),
        Depends(enforce_meta_admin_rate_limit),
    ],
)


@admin_router.post("/sync", status_code=status.HTTP_202_ACCEPTED)
async def trigger_meta_sync(
    scope: Literal["v1", "tmdb_details", "anime", "tvmaze", "all"] = Query("v1"),
):
    """Manually trigger local metadata dump/enrichment syncs (master key).

    409 while any meta sync (manual or scheduled) is running: the guard is
    claimed here with no `await` before the task is scheduled, and released
    by the task itself."""
    if not meta_sync_service.try_claim_sync():
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="A local metadata sync is already running",
        )

    async def _run_scope():
        try:
            if scope in ("v1", "all"):
                await meta_sync_service.run_full_meta_sync()
            if scope in ("tmdb_details", "all"):
                await meta_v2_v3_sync_service.sync_tmdb_library_details(async_session_factory)
            if scope in ("anime", "all"):
                await meta_v2_v3_sync_service.sync_anime_offline()
            if scope in ("tvmaze", "all"):
                await meta_v2_v3_sync_service.sync_tvmaze_index()
        finally:
            meta_sync_service.release_sync()

    try:
        create_background_task(_run_scope(), name=f"meta_local_sync_{scope}")
    except BaseException:
        meta_sync_service.release_sync()
        raise
    return {"status": "accepted", "scope": scope}


# ── Backend v3: Cached read-through proxies (OMDb, TVDB, Fanart.tv) ─────────


@router.get("/proxy/omdb")
async def proxy_omdb(
    imdbId: Optional[str] = Query(default=None, pattern=IMDB_ID_PATTERN),
    title: Optional[str] = Query(default=None, max_length=300),
    year: Optional[int] = Query(default=None, ge=1850, le=2100),
):
    """Cached OMDb lookup (30d local cache, respects OMDB_DAILY_LIMIT)."""
    try:
        return await meta_proxy_service.proxy_omdb(imdb_id=imdbId, title=title, year=year)
    except MetaProxyError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message) from None


@router.get("/proxy/tvdb/{media_type}/{tvdb_id}")
async def proxy_tvdb(
    media_type: Literal["movie", "show"],
    tvdb_id: int,
):
    """Cached TVDB v4 extended lookup (14d local cache)."""
    try:
        return await meta_proxy_service.proxy_tvdb(media_type=media_type, tvdb_id=tvdb_id)
    except MetaProxyError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message) from None


@router.get("/proxy/fanart/{media_type}/{media_id}")
async def proxy_fanart(
    media_type: Literal["movie", "show"],
    media_id: str = Path(..., pattern=FANART_ID_PATTERN),
):
    """Cached Fanart.tv artwork lookup (14d local cache)."""
    try:
        return await meta_proxy_service.proxy_fanart(media_type=media_type, media_id=media_id)
    except MetaProxyError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message) from None


@router.get("/proxy/tvmaze/{tvmaze_id}")
async def proxy_tvmaze(tvmaze_id: int):
    """Cached TVmaze show lookup (14d local cache)."""
    try:
        return await meta_proxy_service.proxy_tvmaze(tvmaze_id=tvmaze_id)
    except MetaProxyError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message) from None


@router.get("/proxy/jikan/{mal_id}")
async def proxy_jikan(mal_id: int):
    """Cached Jikan (MyAnimeList) lookup (14d local cache)."""
    try:
        return await meta_proxy_service.proxy_jikan(mal_id=mal_id)
    except MetaProxyError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message) from None


@router.get("/proxy/anilist/{anilist_id}")
async def proxy_anilist(anilist_id: int):
    """Cached AniList lookup (14d local cache)."""
    try:
        return await meta_proxy_service.proxy_anilist(anilist_id=anilist_id)
    except MetaProxyError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message) from None
