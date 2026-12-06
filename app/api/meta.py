"""Local metadata lookup & status API (`/api/meta/*`, Backend v1).

Mounted under `/api` with `verify_backend_secret` in `app/main.py` so paired
PlexHubTV clients can call `POST /api/meta/lookup` and `GET /api/meta/status`
using their existing `X-API-Key`. `POST /api/meta/sync` additionally requires
`verify_master_key`.
"""
from __future__ import annotations

import logging
from typing import Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import verify_master_key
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
from app.utils.tasks import create_background_task

logger = logging.getLogger("plexhub.api.meta")

router = APIRouter(prefix="/meta", tags=["meta"])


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
    imdbId: Optional[str] = Field(default=None, max_length=32)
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
    imdbId: Optional[str] = Query(default=None, max_length=32),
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
    db: AsyncSession = Depends(get_db),
):
    """Batch local metadata lookup (IMDb dumps + TMDb exports + local cache)."""
    raw_items = [it.model_dump() for it in payload.items]
    results = await meta_lookup_service.batch_lookup(db, raw_items)
    return MetaLookupResponse(results=[MetaLookupItemOut(**r) for r in results])


@router.get("/status", response_model=MetaStatusResponse)
async def get_meta_status():
    """Return freshness and row counts of each local metadata dump."""
    sources = meta_sync_service.get_all_source_statuses()
    return MetaStatusResponse(
        enabled=settings.META_LOCAL_ENABLED,
        sources=[MetaSourceStatusOut(**s) for s in sources],
    )


@router.get("/episodes/{imdb_id}")
async def get_imdb_series_episodes(imdb_id: str):
    """Return episodes for an IMDb series (`tt...`) from `imdb_episodes`."""
    episodes = await meta_lookup_service.get_series_episodes(imdb_id)
    return {"imdbId": imdb_id, "episodes": episodes}


@router.post(
    "/sync",
    status_code=status.HTTP_202_ACCEPTED,
    dependencies=[Depends(verify_master_key)],
)
async def trigger_meta_sync(
    scope: Literal["v1", "tmdb_details", "anime", "tvmaze", "all"] = Query("v1"),
):
    """Manually trigger local metadata dump/enrichment syncs (master key)."""
    if not settings.META_LOCAL_ENABLED:
        return {"status": "disabled"}

    async def _run_scope():
        if scope in ("v1", "all"):
            await meta_sync_service.run_full_meta_sync()
        if scope in ("tmdb_details", "all"):
            await meta_v2_v3_sync_service.sync_tmdb_library_details(async_session_factory)
        if scope in ("anime", "all"):
            await meta_v2_v3_sync_service.sync_anime_offline()
        if scope in ("tvmaze", "all"):
            await meta_v2_v3_sync_service.sync_tvmaze_index()

    create_background_task(_run_scope(), name=f"meta_local_sync_{scope}")
    return {"status": "accepted", "scope": scope}


# ── Backend v3: Cached read-through proxies (OMDb, TVDB, Fanart.tv) ─────────


@router.get("/proxy/omdb")
async def proxy_omdb(
    imdbId: Optional[str] = Query(default=None),
    title: Optional[str] = Query(default=None),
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
    media_id: str,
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
