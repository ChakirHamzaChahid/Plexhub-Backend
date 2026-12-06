"""TMDb TV seasons & episodes service with long-TTL local cache (Plan B3).

Powers:
  - `GET /api/meta/seasons/{imdbId}?tmdbId=&lang=fr`
  - `GET /api/meta/seasons/{imdbId}/{seasonNumber}?lang=fr`

Backed by `meta_local.db`'s `meta_provider_cache` (14-day TTL) so repeated
requests hit local SQLite with 0 upstream calls.
"""
from __future__ import annotations

import asyncio
import logging
from typing import Any, Optional

import httpx

from app.config import settings
from app.services import meta_lookup_service, meta_proxy_service
from app.services.meta_proxy_service import IMDB_ID_RE, MetaProxyError
from app.services.meta_v2_v3_sync_service import TMDB_API_BASE

logger = logging.getLogger("plexhub.meta_seasons")

_SEASONS_TTL_MS = 14 * 86_400_000
_TMDB_POSTER_BASE = "https://image.tmdb.org/t/p/w500"
_TMDB_STILL_BASE = "https://image.tmdb.org/t/p/w500"

_SHORT_LANG_MAP = {
    "fr": "fr-FR",
    "en": "en-US",
    "es": "es-ES",
    "de": "de-DE",
    "it": "it-IT",
    "pt": "pt-PT",
    "ja": "ja-JP",
    "ko": "ko-KR",
}


def _normalize_lang(lang: Optional[str]) -> str:
    if not lang or not lang.strip():
        return settings.TMDB_LANGUAGE or "fr-FR"
    cleaned = lang.strip()
    if len(cleaned) == 2:
        return _SHORT_LANG_MAP.get(cleaned.lower(), f"{cleaned.lower()}-{cleaned.upper()}")
    return cleaned


def _require_seasons_enabled() -> None:
    if not settings.META_SEASONS_ENABLED or not settings.TMDB_API_KEY:
        raise MetaProxyError(503, "Seasons endpoint disabled (META_SEASONS_ENABLED=false or TMDB_API_KEY unset)")


async def _resolve_tv_tmdb_id(imdb_id: str, tmdb_id: Optional[int]) -> int:
    if tmdb_id is not None and tmdb_id > 0:
        return int(tmdb_id)

    clean_imdb = imdb_id.strip().lower()
    if not IMDB_ID_RE.fullmatch(clean_imdb):
        raise MetaProxyError(422, "imdbId invalide (attendu tt + 5 à 10 chiffres)")

    # 1. Local meta_local.db lookup (fast, 0 HTTP)
    base = await meta_lookup_service.batch_lookup(None, [{"imdbId": clean_imdb, "type": "show"}])
    # typeMatched is False when the imdbId is a movie: its tmdbId would point
    # /tv/{id} at an unrelated series, so fall through to /find (tv_results).
    if base and base[0].get("tmdbId") and base[0].get("typeMatched") is not False:
        return int(base[0]["tmdbId"])

    # 2. Cached /find mapping
    cached_find = await asyncio.to_thread(meta_proxy_service._cache_get, "tmdb_find_tv", clean_imdb)
    if isinstance(cached_find, dict):
        found_id = cached_find.get("tmdbId")
        if isinstance(found_id, int) and found_id > 0:
            return found_id
        raise MetaProxyError(404, f"Series {clean_imdb} not found")

    # 3. TMDb /find/{imdb_id}
    try:
        async with httpx.AsyncClient(timeout=15.0, follow_redirects=True) as client:
            resp = await client.get(
                f"{TMDB_API_BASE}/find/{clean_imdb}",
                params={"api_key": settings.TMDB_API_KEY, "external_source": "imdb_id"},
            )
            if resp.status_code == 404:
                raise MetaProxyError(404, f"Series {clean_imdb} not found")
            resp.raise_for_status()
            payload = resp.json()
    except MetaProxyError:
        raise
    except httpx.HTTPError as exc:
        raise MetaProxyError(502, f"TMDb HTTP error: {type(exc).__name__}") from None

    tv_results = (payload.get("tv_results") if isinstance(payload, dict) else None) or []
    if not tv_results or not isinstance(tv_results[0], dict) or not tv_results[0].get("id"):
        await asyncio.to_thread(
            meta_proxy_service._cache_put, "tmdb_find_tv", clean_imdb, {"tmdbId": None}, 3 * 86_400_000,
        )
        raise MetaProxyError(404, f"Series {clean_imdb} not found")

    resolved = int(tv_results[0]["id"])
    await asyncio.to_thread(
        meta_proxy_service._cache_put, "tmdb_find_tv", clean_imdb, {"tmdbId": resolved}, _SEASONS_TTL_MS,
    )
    return resolved


async def get_show_seasons(
    imdb_id: str,
    *,
    tmdb_id: Optional[int] = None,
    lang: Optional[str] = None,
) -> dict[str, Any]:
    """Return sorted seasons list for a TV show (`{ "seasons": [...] }`)."""
    _require_seasons_enabled()
    resolved_tmdb = await _resolve_tv_tmdb_id(imdb_id, tmdb_id)
    norm_lang = _normalize_lang(lang)
    cache_key = f"{resolved_tmdb}:{norm_lang}"

    cached = await asyncio.to_thread(meta_proxy_service._cache_get, "tmdb_seasons", cache_key)
    if isinstance(cached, dict) and isinstance(cached.get("seasons"), list):
        return cached

    try:
        async with httpx.AsyncClient(timeout=15.0, follow_redirects=True) as client:
            resp = await client.get(
                f"{TMDB_API_BASE}/tv/{resolved_tmdb}",
                params={"api_key": settings.TMDB_API_KEY, "language": norm_lang},
            )
            if resp.status_code == 404:
                raise MetaProxyError(404, f"Series {imdb_id} not found on TMDb")
            resp.raise_for_status()
            payload = resp.json()
    except MetaProxyError:
        raise
    except httpx.HTTPError as exc:
        raise MetaProxyError(502, f"TMDb HTTP error: {type(exc).__name__}") from None

    if not isinstance(payload, dict):
        raise MetaProxyError(502, "TMDb invalid payload")

    seasons: list[dict[str, Any]] = []
    for s in payload.get("seasons") or []:
        if not isinstance(s, dict):
            continue
        poster_path = s.get("poster_path")
        seasons.append({
            "seasonNumber": s.get("season_number"),
            "name": s.get("name"),
            "overview": (s.get("overview") or "").strip() or None,
            "posterUrl": f"{_TMDB_POSTER_BASE}{poster_path}" if isinstance(poster_path, str) and poster_path else None,
            "airDate": s.get("air_date") or None,
            "episodeCount": s.get("episode_count"),
        })
    seasons.sort(key=lambda x: (x["seasonNumber"] is None, x["seasonNumber"] if x["seasonNumber"] is not None else 0))

    result = {"seasons": seasons}
    await asyncio.to_thread(meta_proxy_service._cache_put, "tmdb_seasons", cache_key, result, _SEASONS_TTL_MS)
    return result


async def get_season_episodes(
    imdb_id: str,
    season_number: int,
    *,
    tmdb_id: Optional[int] = None,
    lang: Optional[str] = None,
) -> dict[str, Any]:
    """Return sorted episodes list for a TV show season (`{ "episodes": [...] }`)."""
    _require_seasons_enabled()
    resolved_tmdb = await _resolve_tv_tmdb_id(imdb_id, tmdb_id)
    norm_lang = _normalize_lang(lang)
    cache_key = f"{resolved_tmdb}:s{season_number}:{norm_lang}"

    cached = await asyncio.to_thread(meta_proxy_service._cache_get, "tmdb_season_episodes", cache_key)
    if isinstance(cached, dict) and isinstance(cached.get("episodes"), list):
        return cached

    try:
        async with httpx.AsyncClient(timeout=15.0, follow_redirects=True) as client:
            resp = await client.get(
                f"{TMDB_API_BASE}/tv/{resolved_tmdb}/season/{season_number}",
                params={"api_key": settings.TMDB_API_KEY, "language": norm_lang},
            )
            if resp.status_code == 404:
                raise MetaProxyError(404, f"Season {season_number} not found for {imdb_id}")
            resp.raise_for_status()
            payload = resp.json()
    except MetaProxyError:
        raise
    except httpx.HTTPError as exc:
        raise MetaProxyError(502, f"TMDb HTTP error: {type(exc).__name__}") from None

    if not isinstance(payload, dict):
        raise MetaProxyError(502, "TMDb invalid payload")

    episodes: list[dict[str, Any]] = []
    for ep in payload.get("episodes") or []:
        if not isinstance(ep, dict):
            continue
        still_path = ep.get("still_path")
        vote_avg = ep.get("vote_average")
        episodes.append({
            "episodeNumber": ep.get("episode_number"),
            "name": ep.get("name"),
            "overview": (ep.get("overview") or "").strip() or None,
            "stillUrl": f"{_TMDB_STILL_BASE}{still_path}" if isinstance(still_path, str) and still_path else None,
            "airDate": ep.get("air_date") or None,
            "runtime": ep.get("runtime") if isinstance(ep.get("runtime"), int) else None,
            "rating": float(vote_avg) if isinstance(vote_avg, (int, float)) else None,
        })
    episodes.sort(key=lambda x: (x["episodeNumber"] is None, x["episodeNumber"] if x["episodeNumber"] is not None else 0))

    result = {"episodes": episodes}
    await asyncio.to_thread(meta_proxy_service._cache_put, "tmdb_season_episodes", cache_key, result, _SEASONS_TTL_MS)
    return result
