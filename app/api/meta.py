"""Local metadata lookup, consolidation & seasons API (`/api/meta/*`, apiVersion=2).

Mounted under `/api` with `verify_backend_secret` in `app/main.py` so paired
PlexHubTV clients can call `/api/meta/*` using their existing `X-API-Key`.
`POST /api/meta/sync` lives on `admin_router` (self-prefixed, master key only,
no JSON mount guard).

Router-wide, after the mount guard: `require_meta_enabled` (503 fail-closed
while `META_LOCAL_ENABLED=false`, same convention as DAV) then
`enforce_meta_rate_limit` (per-key sliding window, `META_RATE_LIMIT_PER_MINUTE`).
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import math
from typing import Annotated, Any, Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Request, Response, status
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import Principal, verify_master_key
from app.config import settings
from app.db.database import async_session_factory, get_db
from app.services import (
    meta_consolidator_service,
    meta_lookup_service,
    meta_proxy_service,
    meta_seasons_service,
    meta_sync_service,
    meta_v2_v3_sync_service,
)
from app.services.meta_proxy_service import MetaProxyError
from app.utils import metrics, rate_limit
from app.utils.tasks import create_background_task

logger = logging.getLogger("plexhub.api.meta")

META_API_VERSION = 2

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


# "fr" or "fr-FR": anything else would only add cache keys (tmdb_seasons:{id}:{lang}).
SEASONS_LANG_PATTERN = r"^[A-Za-z]{2}(-[A-Za-z]{2})?$"


def _principal_bucket(request: Request) -> str:
    principal = getattr(request.state, "principal", None)
    if not isinstance(principal, Principal):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid API key")
    bucket = "master" if principal.is_master else principal.key_id
    if not bucket:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid API key")
    return bucket


def _charge_meta_rate_limit(bucket: str, *, cost: int = 1) -> None:
    limit = settings.META_RATE_LIMIT_PER_MINUTE
    if limit <= 0 or cost <= 0:
        return
    try:
        rate_limit.meta_rate_limiter.hit(
            bucket,
            max_events=limit,
            window_seconds=RATE_LIMIT_WINDOW_SECONDS,
            cost=cost,
        )
    except rate_limit.RateLimitExceeded as exc:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Too many requests for this API key",
            headers={"Retry-After": str(max(1, math.ceil(exc.retry_after_seconds)))},
        ) from None


async def enforce_meta_rate_limit(request: Request) -> None:
    """Per-API-key sliding window (60 s, `META_RATE_LIMIT_PER_MINUTE`, `<= 0`
    disables). Keyed by `Principal.key_id` ("master" for the master secret),
    never by IP. Runs after the mount guard, which sets the principal."""
    if settings.META_RATE_LIMIT_PER_MINUTE <= 0:
        return
    bucket = _principal_bucket(request)
    _charge_meta_rate_limit(bucket, cost=1)


async def enforce_meta_admin_rate_limit() -> None:
    """Rate limit for `admin_router`: `verify_master_key` already proved the
    caller is the master (no `Principal` is set without the JSON mount guard),
    so the bucket is always "master"."""
    _charge_meta_rate_limit("master", cost=1)


def _compute_etag(payload: Any) -> str:
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    digest = hashlib.sha256(raw).hexdigest()[:20]
    return f'"{digest}"'


def _etag_matches(if_none_match: Optional[str], etag: str) -> bool:
    if not if_none_match:
        return False
    target = etag.strip()
    for part in if_none_match.split(","):
        token = part.strip()
        if token == "*":
            return True
        if token.startswith("W/"):
            token = token[2:].strip()
        if token == target:
            return True
    return False


def _cached_json_response(
    request: Request,
    payload: Any,
    *,
    max_age: int,
    endpoint_metric: str,
) -> Response:
    """Build a JSON response with `ETag` and `Cache-Control` (Plan B9), returning 304 on match."""
    etag = _compute_etag(payload)
    cache_control = f"private, max-age={max_age}" if max_age > 0 else "private, no-cache"
    headers = {"ETag": etag, "Cache-Control": cache_control}
    if _etag_matches(request.headers.get("if-none-match"), etag):
        metrics.meta_api_requests_total.labels(endpoint=endpoint_metric, outcome="not_modified").inc()
        return Response(status_code=status.HTTP_304_NOT_MODIFIED, headers=headers)
    metrics.meta_api_requests_total.labels(endpoint=endpoint_metric, outcome="ok").inc()
    return JSONResponse(content=payload, headers=headers)


router = APIRouter(
    prefix="/meta",
    tags=["meta"],
    dependencies=[Depends(require_meta_enabled), Depends(enforce_meta_rate_limit)],
)


class MetaLookupItemIn(BaseModel):
    imdbId: Optional[str] = Field(default=None, max_length=32)
    tmdbId: Optional[int] = Field(default=None, ge=1)
    tvdbId: Optional[int] = Field(default=None, ge=1)
    malId: Optional[int] = Field(default=None, ge=1)
    anilistId: Optional[int] = Field(default=None, ge=1)
    title: Optional[str] = Field(default=None, max_length=300)
    originalTitle: Optional[str] = Field(default=None, max_length=300)
    altTitles: Optional[list[Annotated[str, Field(max_length=300)]]] = Field(default=None, max_length=10)
    year: Optional[int] = Field(default=None, ge=1850, le=2100)
    type: Optional[Literal["movie", "show"]] = None


class MetaLookupRequest(BaseModel):
    items: list[MetaLookupItemIn] = Field(..., min_length=1, max_length=500)


class MetaLookupItemOut(BaseModel):
    index: int
    matched: bool
    # "id" (resolved from an ID sent), "title_year", "title",
    # "aka_year" / "aka" (matched via localized/alternative title), or
    # null when nothing matched.
    matchMethod: Optional[Literal["id", "title_year", "title", "aka_year", "aka"]] = None
    confidence: Optional[float] = None
    yearDelta: Optional[int] = None
    titleSimilarity: Optional[float] = None
    typeMatched: Optional[bool] = None
    candidatesCount: Optional[int] = None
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
    certFrRaw: Optional[str] = None
    certUs: Optional[str] = None
    certUsRaw: Optional[str] = None
    minAge: Optional[int] = None
    genreList: Optional[list[str]] = None
    detailsPending: Optional[bool] = None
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
    features: Optional[dict[str, bool]] = None
    apiVersion: Optional[int] = None


class MetaResolveBase(BaseModel):
    imdbId: Optional[str] = Field(default=None, pattern=IMDB_ID_PATTERN)
    tmdbId: Optional[int] = Field(default=None, ge=1)
    tvdbId: Optional[int] = Field(default=None, ge=1)
    tvmazeId: Optional[int] = Field(default=None, ge=1)
    malId: Optional[int] = Field(default=None, ge=1)
    anilistId: Optional[int] = Field(default=None, ge=1)
    title: Optional[str] = Field(default=None, max_length=300)
    originalTitle: Optional[str] = Field(default=None, max_length=300)
    altTitles: Optional[list[Annotated[str, Field(max_length=300)]]] = Field(default=None, max_length=10)
    year: Optional[int] = Field(default=None, ge=1850, le=2100)
    type: Optional[Literal["movie", "show"]] = None


class MetaResolveRequest(MetaResolveBase):
    refresh: bool = False
    wait: Optional[Literal["full", "short"]] = None


class MetaResolveBatchRequest(BaseModel):
    # Each item is validated individually inside the handler so one bad item
    # yields `ok=false` without failing the whole batch (Plan B4).
    items: list[Any] = Field(..., min_length=1, max_length=50)
    refresh: bool = False
    wait: Optional[Literal["full", "short"]] = None


class MetaResolveBatchItemOut(BaseModel):
    index: int
    ok: bool
    error: Optional[str] = None
    data: Optional[dict[str, Any]] = None


class MetaResolveBatchResponse(BaseModel):
    results: list[MetaResolveBatchItemOut]


@router.post("/resolve")
async def resolve_consolidated_media(
    payload: MetaResolveRequest,
    wait: Optional[Literal["full", "short"]] = Query(default=None),
    db: AsyncSession = Depends(get_db),
):
    """Aggregate complete media metadata across all local & cached scrapers."""
    effective_wait = wait or payload.wait
    data = await meta_consolidator_service.resolve_consolidated_media(
        db,
        imdb_id=payload.imdbId,
        tmdb_id=payload.tmdbId,
        tvdb_id=payload.tvdbId,
        tvmaze_id=payload.tvmazeId,
        mal_id=payload.malId,
        anilist_id=payload.anilistId,
        title=payload.title,
        original_title_in=payload.originalTitle,
        alt_titles=payload.altTitles,
        year=payload.year,
        media_type=payload.type,
        refresh=payload.refresh,
        wait=effective_wait,
    )
    metrics.meta_api_requests_total.labels(endpoint="resolve", outcome="ok").inc()
    return data


@router.post("/resolve/batch", response_model=MetaResolveBatchResponse)
async def resolve_consolidated_media_batch(
    request: Request,
    payload: MetaResolveBatchRequest,
    wait: Optional[Literal["full", "short"]] = Query(default=None),
):
    """Batch version of `/api/meta/resolve` (max 50 items, isolated errors, bounded concurrency)."""
    # Rate limit counts 1 per item (router dependency already charged 1).
    if len(payload.items) > 1 and settings.META_RATE_LIMIT_PER_MINUTE > 0:
        bucket = _principal_bucket(request)
        _charge_meta_rate_limit(bucket, cost=len(payload.items) - 1)

    effective_wait = wait or payload.wait
    sem = asyncio.Semaphore(max(1, int(settings.META_RESOLVE_BATCH_CONCURRENCY)))

    async def _run_one(idx: int, raw: Any) -> MetaResolveBatchItemOut:
        if not isinstance(raw, dict):
            return MetaResolveBatchItemOut(index=idx, ok=False, error="Item must be a JSON object", data=None)
        try:
            item = MetaResolveBase.model_validate(raw)
        except ValidationError as exc:
            first = exc.errors()[0] if exc.errors() else {}
            loc = ".".join(str(p) for p in first.get("loc", ()))
            msg = first.get("msg", "Validation error")
            return MetaResolveBatchItemOut(
                index=idx,
                ok=False,
                error=f"{loc}: {msg}" if loc else msg,
                data=None,
            )

        async with sem:
            try:
                data = await meta_consolidator_service.resolve_consolidated_media(
                    None,
                    imdb_id=item.imdbId,
                    tmdb_id=item.tmdbId,
                    tvdb_id=item.tvdbId,
                    tvmaze_id=item.tvmazeId,
                    mal_id=item.malId,
                    anilist_id=item.anilistId,
                    title=item.title,
                    original_title_in=item.originalTitle,
                    alt_titles=item.altTitles,
                    year=item.year,
                    media_type=item.type,
                    refresh=payload.refresh,
                    wait=effective_wait,
                )
                return MetaResolveBatchItemOut(index=idx, ok=True, error=None, data=data)
            except Exception as exc:
                logger.debug("resolve/batch item %d failed: %s", idx, type(exc).__name__)
                return MetaResolveBatchItemOut(index=idx, ok=False, error=f"Resolve failed: {type(exc).__name__}", data=None)

    results = await asyncio.gather(*(_run_one(i, raw) for i, raw in enumerate(payload.items)))
    metrics.meta_api_requests_total.labels(endpoint="resolve_batch", outcome="ok").inc()
    return MetaResolveBatchResponse(results=list(results))


@router.get("/detail")
async def get_consolidated_media_detail(
    request: Request,
    imdbId: Optional[str] = Query(default=None, pattern=IMDB_ID_PATTERN),
    tmdbId: Optional[int] = Query(default=None, ge=1),
    tvdbId: Optional[int] = Query(default=None, ge=1),
    tvmazeId: Optional[int] = Query(default=None, ge=1),
    malId: Optional[int] = Query(default=None, ge=1),
    anilistId: Optional[int] = Query(default=None, ge=1),
    title: Optional[str] = Query(default=None, max_length=300),
    originalTitle: Optional[str] = Query(default=None, max_length=300),
    year: Optional[int] = Query(default=None, ge=1850, le=2100),
    type: Optional[Literal["movie", "show"]] = Query(default=None),
    refresh: bool = Query(default=False),
    wait: Optional[Literal["full", "short"]] = Query(default=None),
    db: AsyncSession = Depends(get_db),
):
    """GET alias for consolidated media detail across all scrapers (supports ETag/304)."""
    data = await meta_consolidator_service.resolve_consolidated_media(
        db,
        imdb_id=imdbId,
        tmdb_id=tmdbId,
        tvdb_id=tvdbId,
        tvmaze_id=tvmazeId,
        mal_id=malId,
        anilist_id=anilistId,
        title=title,
        original_title_in=originalTitle,
        year=year,
        media_type=type,
        refresh=refresh,
        wait=wait,
    )
    max_age = 0 if (refresh or data.get("partial")) else 3600
    return _cached_json_response(request, data, max_age=max_age, endpoint_metric="detail")


@router.post("/lookup", response_model=MetaLookupResponse)
async def lookup_metadata_batch(
    payload: MetaLookupRequest,
):
    """Batch local metadata lookup (IMDb dumps + TMDb exports + anime + TVmaze)."""
    raw_items = [it.model_dump() for it in payload.items]
    results = await meta_lookup_service.batch_lookup(None, raw_items)
    metrics.meta_api_requests_total.labels(endpoint="lookup", outcome="ok").inc()
    return MetaLookupResponse(results=[MetaLookupItemOut(**r) for r in results])


@router.get("/status", response_model=MetaStatusResponse)
async def get_meta_status(request: Request):
    """Return freshness, row counts, active features, and apiVersion (supports ETag/304)."""
    sources = await asyncio.to_thread(meta_sync_service.get_all_source_statuses)
    features = {
        "episodes": bool(settings.META_IMDB_INCLUDE_EPISODES),
        "seasons": bool(settings.META_SEASONS_ENABLED and settings.TMDB_API_KEY),
        "jikan": bool(settings.META_JIKAN_ENABLED),
        "omdbProxy": bool(settings.OMDB_API_KEY),
        "resolveBatch": True,
        "detailsPrefetch": bool(settings.META_DETAILS_PREFETCH_ENABLED and settings.TMDB_API_KEY),
    }
    body = MetaStatusResponse(
        enabled=settings.META_LOCAL_ENABLED,
        sources=[MetaSourceStatusOut(**s) for s in sources],
        features=features,
        apiVersion=META_API_VERSION,
    ).model_dump()
    return _cached_json_response(request, body, max_age=60, endpoint_metric="status")


@router.get("/seasons/{imdb_id}")
async def get_show_seasons(
    request: Request,
    imdb_id: str = Path(..., pattern=IMDB_ID_PATTERN),
    tmdbId: Optional[int] = Query(default=None, ge=1),
    lang: str = Query(default="fr", pattern=SEASONS_LANG_PATTERN),
):
    """Return sorted TMDb TV seasons for *imdb_id* (cached server-side, supports ETag/304)."""
    try:
        data = await meta_seasons_service.get_show_seasons(imdb_id, tmdb_id=tmdbId, lang=lang)
    except MetaProxyError as exc:
        outcome = "not_found" if exc.status_code == 404 else ("disabled" if exc.status_code == 503 else "error")
        metrics.meta_api_requests_total.labels(endpoint="seasons", outcome=outcome).inc()
        raise HTTPException(status_code=exc.status_code, detail=exc.message) from None
    return _cached_json_response(request, data, max_age=86400, endpoint_metric="seasons")


@router.get("/seasons/{imdb_id}/{season_number}")
async def get_show_season_episodes(
    request: Request,
    imdb_id: str = Path(..., pattern=IMDB_ID_PATTERN),
    season_number: int = Path(..., ge=0, le=9999),
    tmdbId: Optional[int] = Query(default=None, ge=1),
    lang: str = Query(default="fr", pattern=SEASONS_LANG_PATTERN),
):
    """Return sorted TMDb TV season episodes for *imdb_id* (cached server-side, supports ETag/304)."""
    try:
        data = await meta_seasons_service.get_season_episodes(
            imdb_id, season_number, tmdb_id=tmdbId, lang=lang,
        )
    except MetaProxyError as exc:
        outcome = "not_found" if exc.status_code == 404 else ("disabled" if exc.status_code == 503 else "error")
        metrics.meta_api_requests_total.labels(endpoint="season_episodes", outcome=outcome).inc()
        raise HTTPException(status_code=exc.status_code, detail=exc.message) from None
    return _cached_json_response(request, data, max_age=86400, endpoint_metric="season_episodes")


@router.get("/episodes/{imdb_id}")
async def get_imdb_series_episodes(imdb_id: str = Path(..., pattern=IMDB_ID_PATTERN)):
    """Return episodes for an IMDb series (`tt...`) from `imdb_episodes`."""
    episodes = await meta_lookup_service.get_series_episodes(imdb_id)
    metrics.meta_api_requests_total.labels(endpoint="episodes", outcome="ok").inc()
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
