"""Consolidated media metadata aggregator (`POST /api/meta/resolve`, `GET /api/meta/detail`).

Aggregates local dumps (`meta_local.db`: IMDb, TMDb export, TMDb details,
TVmaze, anime-offline-database) and read-through cached proxies (TMDb API,
OMDb, TVDB, Fanart.tv) into a single complete response with ALL available
ratings and prioritized fields (e.g. TMDb synopsis first if non-empty).

Supports Plan B1 (confidence diagnostics), B2 (extended IDs/titles),
B5 (normalized certifications & `minAge`), B7 (structured `cast`/`crew`),
B8 (`genreList`), B11 (`trailers`/`collection`), and B12 (`wait=short`).
"""
from __future__ import annotations

import asyncio
import logging
import re
from typing import Any, Optional

import httpx
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.services import meta_lookup_service, meta_proxy_service
from app.services.meta_certification import normalize_certifications
from app.services.meta_local_db import ensure_schema, normalize_meta_title, open_meta_connection
from app.services.meta_proxy_service import IMDB_ID_RE
from app.services.meta_v2_v3_sync_service import TMDB_API_BASE, _parse_tmdb_detail_row
from app.utils.tasks import create_background_task

logger = logging.getLogger("plexhub.meta_consolidator")

_TMDB_POSTER_BASE = "https://image.tmdb.org/t/p/w500"
_TMDB_BACKDROP_BASE = "https://image.tmdb.org/t/p/w1280"
_TMDB_PROFILE_BASE = "https://image.tmdb.org/t/p/w185"
_TMDB_EXTRAS_TTL_MS = 30 * 86_400_000
_HTML_TAG_RE = re.compile(r"<[^>]+>")

# B12: one background warm per distinct request at a time (a client polling
# with wait=short must not stack identical upstream fetches).
_SHORT_WARM_INFLIGHT: set[tuple[Any, ...]] = set()

_CREW_ALLOWED_JOBS = frozenset({
    "director", "writer", "screenplay", "story", "creator",
})


def _strip_html(val: Any) -> Optional[str]:
    s = _clean_str(val)
    if not s:
        return None
    cleaned = _HTML_TAG_RE.sub("", s).strip()
    return cleaned or None


def _clean_str(val: Any) -> Optional[str]:
    if not isinstance(val, str):
        return None
    s = val.strip()
    if not s or s.upper() == "N/A":
        return None
    return s


def _parse_float(val: Any) -> Optional[float]:
    s = _clean_str(str(val)) if val is not None else None
    if not s:
        return None
    try:
        return float(s.replace(",", ""))
    except ValueError:
        return None


def _parse_int(val: Any) -> Optional[int]:
    s = _clean_str(str(val)) if val is not None else None
    if not s:
        return None
    try:
        return int(s.replace(",", ""))
    except ValueError:
        return None


def _split_genres(raw: Optional[str]) -> Optional[list[str]]:
    if not isinstance(raw, str) or not raw.strip():
        return None
    parts = [g.strip() for g in raw.split(",") if g.strip()]
    return parts or None


def _extract_tmdb_extras(payload: dict[str, Any]) -> dict[str, Any]:
    """Extract B7 (`cast`, `crew`) and B11 (`trailers`, `collection`) from a TMDb payload."""
    credits_obj = payload.get("credits") if isinstance(payload.get("credits"), dict) else {}

    # B7: Cast (max 30, sorted by order ascending)
    raw_cast = credits_obj.get("cast") if isinstance(credits_obj.get("cast"), list) else []
    cast_items: list[dict[str, Any]] = []
    for c in raw_cast:
        if not isinstance(c, dict):
            continue
        name = _clean_str(c.get("name"))
        if not name:
            continue
        profile_path = _clean_str(c.get("profile_path"))
        order_val = c.get("order")
        cast_items.append({
            "name": name,
            "character": _clean_str(c.get("character")),
            "tmdbPersonId": int(c["id"]) if isinstance(c.get("id"), int) else None,
            "profileUrl": f"{_TMDB_PROFILE_BASE}{profile_path}" if profile_path else None,
            "order": int(order_val) if isinstance(order_val, int) else None,
        })
    cast_items.sort(key=lambda x: (x["order"] is None, x["order"] if x["order"] is not None else 9999))
    cast_out: Optional[list[dict[str, Any]]] = cast_items[:30] or None

    # B7: Crew (director, writer/screenplay, creator)
    crew_items: list[dict[str, Any]] = []
    seen_crew: set[tuple[str, str]] = set()
    for cb in payload.get("created_by") or []:
        if not isinstance(cb, dict):
            continue
        name = _clean_str(cb.get("name"))
        if not name:
            continue
        key = (name.lower(), "creator")
        if key in seen_crew:
            continue
        seen_crew.add(key)
        profile_path = _clean_str(cb.get("profile_path"))
        crew_items.append({
            "name": name,
            "job": "Creator",
            "department": "Creating",
            "tmdbPersonId": int(cb["id"]) if isinstance(cb.get("id"), int) else None,
            "profileUrl": f"{_TMDB_PROFILE_BASE}{profile_path}" if profile_path else None,
        })

    raw_crew = credits_obj.get("crew") if isinstance(credits_obj.get("crew"), list) else []
    for m in raw_crew:
        if not isinstance(m, dict):
            continue
        job = _clean_str(m.get("job"))
        name = _clean_str(m.get("name"))
        if not job or not name or job.lower() not in _CREW_ALLOWED_JOBS:
            continue
        key = (name.lower(), job.lower())
        if key in seen_crew:
            continue
        seen_crew.add(key)
        profile_path = _clean_str(m.get("profile_path"))
        crew_items.append({
            "name": name,
            "job": job,
            "department": _clean_str(m.get("department")),
            "tmdbPersonId": int(m["id"]) if isinstance(m.get("id"), int) else None,
            "profileUrl": f"{_TMDB_PROFILE_BASE}{profile_path}" if profile_path else None,
        })
    crew_out: Optional[list[dict[str, Any]]] = crew_items or None

    # B11: Trailers
    videos_obj = payload.get("videos") if isinstance(payload.get("videos"), dict) else {}
    raw_videos = videos_obj.get("results") if isinstance(videos_obj.get("results"), list) else []
    trailers: list[dict[str, Any]] = []
    for v in raw_videos:
        if not isinstance(v, dict):
            continue
        site = _clean_str(v.get("site"))
        key_v = _clean_str(v.get("key"))
        vtype = _clean_str(v.get("type"))
        if not site or not key_v:
            continue
        if vtype and vtype.lower() not in ("trailer", "teaser"):
            continue
        trailers.append({
            "site": site,
            "key": key_v,
            "name": _clean_str(v.get("name")),
            "type": vtype,
            "lang": _clean_str(v.get("iso_639_1")),
        })
    trailers.sort(key=lambda t: (0 if (t.get("type") or "").lower() == "trailer" else 1))
    trailers_out: Optional[list[dict[str, Any]]] = trailers or None

    # B11: Collection (movies)
    col_obj = payload.get("belongs_to_collection")
    collection_out: Optional[dict[str, Any]] = None
    if isinstance(col_obj, dict) and isinstance(col_obj.get("id"), int) and _clean_str(col_obj.get("name")):
        col_poster = _clean_str(col_obj.get("poster_path"))
        collection_out = {
            "tmdbId": int(col_obj["id"]),
            "name": _clean_str(col_obj["name"]),
            "posterUrl": f"{_TMDB_POSTER_BASE}{col_poster}" if col_poster else None,
        }

    return {
        "cast": cast_out,
        "crew": crew_out,
        "trailers": trailers_out,
        "collection": collection_out,
    }


async def _fetch_and_cache_tmdb_detail(
    *,
    media_type: str,
    tmdb_id: Optional[int],
    imdb_id: Optional[str],
    title: Optional[str],
    year: Optional[int],
) -> Optional[dict[str, Any]]:
    if not settings.TMDB_API_KEY:
        return None

    async with httpx.AsyncClient(timeout=15.0, follow_redirects=True) as client:
        resolved_type = media_type if media_type in ("movie", "show") else None
        resolved_id = tmdb_id

        # 1. Resolve tmdb_id via /find/{imdb_id} if missing — strict format
        # check BEFORE the id is interpolated into the URL path.
        if imdb_id:
            imdb_id = imdb_id.strip().lower()
            if not IMDB_ID_RE.fullmatch(imdb_id):
                imdb_id = None
        if resolved_id is None and imdb_id:
            try:
                r = await client.get(
                    f"{TMDB_API_BASE}/find/{imdb_id}",
                    params={"api_key": settings.TMDB_API_KEY, "external_source": "imdb_id"},
                )
                if r.status_code == 200:
                    data = r.json()
                    if resolved_type in (None, "movie") and data.get("movie_results"):
                        resolved_id = data["movie_results"][0].get("id")
                        resolved_type = "movie"
                    elif resolved_type in (None, "show") and data.get("tv_results"):
                        resolved_id = data["tv_results"][0].get("id")
                        resolved_type = "show"
            except Exception:
                pass

        # 2. Fallback: /search/{movie|tv} by title + year
        if resolved_id is None and title:
            ep_type = "tv" if resolved_type == "show" else "movie"
            params: dict[str, Any] = {
                "api_key": settings.TMDB_API_KEY,
                "query": title,
                "language": settings.TMDB_LANGUAGE or "fr-FR",
            }
            if year is not None:
                params["year" if ep_type == "movie" else "first_air_date_year"] = str(year)
            try:
                r = await client.get(f"{TMDB_API_BASE}/search/{ep_type}", params=params)
                if r.status_code == 200:
                    results = r.json().get("results") or []
                    if results:
                        resolved_id = results[0].get("id")
                        resolved_type = "show" if ep_type == "tv" else "movie"
            except Exception:
                pass

        if resolved_id is None:
            return None
        resolved_type = resolved_type or "movie"

        ep = "movie" if resolved_type == "movie" else "tv"
        append = (
            "release_dates,external_ids,credits,videos"
            if resolved_type == "movie"
            else "content_ratings,external_ids,credits,videos"
        )
        try:
            r = await client.get(
                f"{TMDB_API_BASE}/{ep}/{resolved_id}",
                params={
                    "api_key": settings.TMDB_API_KEY,
                    "language": settings.TMDB_LANGUAGE or "fr-FR",
                    "append_to_response": append,
                },
            )
            if r.status_code != 200:
                return None
            payload = r.json()
            if not isinstance(payload, dict):
                return None
        except Exception:
            return None

    row_tuple = _parse_tmdb_detail_row(resolved_type, int(resolved_id), payload)

    def _store() -> dict[str, Any]:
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
            row = conn.execute(
                "SELECT * FROM tmdb_details WHERE media_type = ? AND tmdb_id = ?",
                (resolved_type, int(resolved_id)),
            ).fetchone()
            return dict(row) if row is not None else {}
        finally:
            conn.close()

    stored = await asyncio.to_thread(_store)
    # Cached even when empty: a title with no credits/videos must not trigger a
    # TMDb refetch on every /detail (B7/B11 extras are read from this entry).
    await asyncio.to_thread(cache_tmdb_extras, resolved_type, int(resolved_id), payload)
    return stored


def cache_tmdb_extras(media_type: str, tmdb_id: int, payload: dict[str, Any]) -> None:
    """Store B7/B11 extras (`cast`/`crew`/`trailers`/`collection`) of a TMDb
    `/movie|tv/{id}?append_to_response=credits,videos` payload (sync, call via to_thread)."""
    meta_proxy_service._cache_put(
        "tmdb_extras",
        f"{media_type}:{int(tmdb_id)}",
        _extract_tmdb_extras(payload),
        _TMDB_EXTRAS_TTL_MS,
    )


def _read_tmdb_detail_local(tmdb_id: Optional[int], media_type: Optional[str]) -> Optional[dict[str, Any]]:
    if tmdb_id is None:
        return None
    conn = open_meta_connection(readonly=True)
    try:
        types = (media_type,) if media_type in ("movie", "show") else ("movie", "show")
        ph = ",".join("?" for _ in types)
        row = conn.execute(
            f"SELECT * FROM tmdb_details WHERE tmdb_id = ? AND media_type IN ({ph}) LIMIT 1",
            (tmdb_id, *types),
        ).fetchone()
        return dict(row) if row is not None else None
    finally:
        conn.close()


def _read_tmdb_extras_local(tmdb_id: Optional[int], media_type: Optional[str]) -> Optional[dict[str, Any]]:
    if tmdb_id is None:
        return None
    types = (media_type,) if media_type in ("movie", "show") else ("movie", "show")
    for t in types:
        cached = meta_proxy_service._cache_get("tmdb_extras", f"{t}:{int(tmdb_id)}")
        if isinstance(cached, dict):
            return cached
    return None


def _extract_omdb_ratings(omdb_data: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    imdb_r = _parse_float(omdb_data.get("imdbRating"))
    imdb_v = _parse_int(omdb_data.get("imdbVotes"))
    if imdb_r is not None:
        out["imdb"] = {"score": imdb_r, "votes": imdb_v, "scale": 10}

    meta_score = _parse_int(omdb_data.get("Metascore"))
    if meta_score is not None:
        out["metacritic"] = {"score": meta_score, "scale": 100}

    for r in omdb_data.get("Ratings") or []:
        if not isinstance(r, dict):
            continue
        src = (r.get("Source") or "").lower()
        val = (r.get("Value") or "").strip()
        if "rotten tomatoes" in src and val.endswith("%"):
            try:
                out["rottenTomatoes"] = {"score": int(val[:-1]), "scale": 100}
            except ValueError:
                pass
        elif "metacritic" in src and "/" in val and "metacritic" not in out:
            try:
                out["metacritic"] = {"score": int(val.split("/")[0]), "scale": 100}
            except ValueError:
                pass
    return out


async def resolve_consolidated_media(
    db: AsyncSession | None,
    *,
    imdb_id: Optional[str] = None,
    tmdb_id: Optional[int] = None,
    tvdb_id: Optional[int] = None,
    tvmaze_id: Optional[int] = None,
    mal_id: Optional[int] = None,
    anilist_id: Optional[int] = None,
    title: Optional[str] = None,
    original_title_in: Optional[str] = None,
    alt_titles: Optional[list[str]] = None,
    year: Optional[int] = None,
    media_type: Optional[str] = None,
    refresh: bool = False,
    wait: Optional[str] = None,
) -> dict[str, Any]:
    """Return a single consolidated metadata object combining all local & cached scrapers."""
    short_mode = (wait == "short") and not refresh

    base_list = await meta_lookup_service.batch_lookup(
        db,
        [{
            "imdbId": imdb_id,
            "tmdbId": tmdb_id,
            "tvdbId": tvdb_id,
            "malId": mal_id,
            "anilistId": anilist_id,
            "title": title,
            "originalTitle": original_title_in,
            "altTitles": alt_titles,
            "year": year,
            "type": media_type,
        }],
    )
    base = base_list[0] if base_list else {}
    sources: dict[str, str] = dict(base.get("sources") or {})

    res_imdb = base.get("imdbId") or imdb_id
    res_tmdb = base.get("tmdbId") or tmdb_id
    res_tvdb = base.get("tvdbId") or tvdb_id
    res_tvmaze = base.get("tvmazeId") or tvmaze_id
    res_mal = base.get("malId") or mal_id
    res_anilist = base.get("anilistId") or anilist_id
    res_title = base.get("title") or title
    res_year = base.get("year") or year

    missing_upstream = False

    # 1. TMDb detail (local first, fetch on-demand if missing or refresh=True)
    tmdb_detail = None if refresh else await asyncio.to_thread(_read_tmdb_detail_local, res_tmdb, media_type)
    tmdb_extras = None if refresh else await asyncio.to_thread(
        _read_tmdb_extras_local,
        (tmdb_detail.get("tmdb_id") if tmdb_detail else None) or res_tmdb,
        (tmdb_detail.get("media_type") if tmdb_detail else None) or media_type,
    )

    if tmdb_detail is None and settings.TMDB_API_KEY:
        if short_mode:
            missing_upstream = True
        else:
            tmdb_detail = await _fetch_and_cache_tmdb_detail(
                media_type=media_type or "movie",
                tmdb_id=res_tmdb,
                imdb_id=res_imdb,
                title=res_title,
                year=res_year,
            )
            if tmdb_detail:
                res_tmdb = tmdb_detail.get("tmdb_id") or res_tmdb
                res_imdb = res_imdb or tmdb_detail.get("imdb_id")
                tmdb_extras = await asyncio.to_thread(
                    _read_tmdb_extras_local, res_tmdb, tmdb_detail.get("media_type") or media_type,
                )
                # Populate `sources` identically to a warm `tmdb_details` lookup so cold & warm responses match (ETag).
                sources.setdefault("tmdbId", "tmdb_detail")
                if tmdb_detail.get("imdb_id"):
                    sources.setdefault("imdbId", "tmdb_detail")
                if tmdb_detail.get("title"):
                    sources.setdefault("title", "tmdb_detail")
                if tmdb_detail.get("release_year") is not None:
                    sources.setdefault("year", "tmdb_detail")
                if tmdb_detail.get("vote_average") is not None:
                    sources.setdefault("tmdbRating", "tmdb_detail")
                    sources.setdefault("rating", "tmdb_detail")
                if tmdb_detail.get("vote_count") is not None:
                    sources.setdefault("tmdbVotes", "tmdb_detail")
                    sources.setdefault("votes", "tmdb_detail")
                if tmdb_detail.get("cert_fr"):
                    sources.setdefault("certFr", "tmdb_detail")
                    sources.setdefault("certification", "tmdb_detail")
                if tmdb_detail.get("cert_us"):
                    sources.setdefault("certUs", "tmdb_detail")
                    sources.setdefault("certification", "tmdb_detail")
                sources.setdefault("isAdult", "tmdb_detail")
    elif tmdb_detail is not None and tmdb_extras is None and settings.TMDB_API_KEY:
        # B7/B11: the row came from the sync or the prefetch, which do not keep
        # credits/videos. Fetch them once (cached 30 days), or flag partial.
        if short_mode:
            missing_upstream = True
        else:
            row_type = tmdb_detail.get("media_type") or media_type or "movie"
            row_tmdb = tmdb_detail.get("tmdb_id") or res_tmdb
            budget_extras = max(0.5, float(settings.META_DETAIL_PROVIDER_TIMEOUT_S))
            try:
                refreshed = await asyncio.wait_for(
                    _fetch_and_cache_tmdb_detail(
                        media_type=row_type, tmdb_id=row_tmdb, imdb_id=None, title=None, year=None,
                    ),
                    timeout=budget_extras,
                )
            except asyncio.TimeoutError:
                refreshed = None
                logger.info("meta detail: TMDb extras exceeded %.1fs budget, skipped", budget_extras)
            if refreshed:
                tmdb_extras = await asyncio.to_thread(_read_tmdb_extras_local, row_tmdb, row_type)

    # 1b. Anime cross-IDs found by title are dropped when TMDb genres say the
    # title is live action ("Dune" 2021 must not inherit "Suna no Wakusei").
    if (
        tmdb_detail
        and (sources.get("malId") == "anime_offline" or sources.get("anilistId") == "anime_offline")
        and meta_lookup_service.genres_rule_out_anime(tmdb_detail.get("genres"))
    ):
        base = {**base, "kitsuId": None, "anidbId": None}
        if sources.get("malId") == "anime_offline":
            res_mal = mal_id
        if sources.get("anilistId") == "anime_offline":
            res_anilist = anilist_id
        for key in ("malId", "anilistId", "kitsuId", "anidbId"):
            if sources.get(key) == "anime_offline":
                sources.pop(key, None)

    # 2. Optional cached proxies (OMDb, TVDB, Fanart.tv, TVmaze, Jikan, AniList)
    fanart_id = (
        str(res_tmdb)
        if (media_type == "movie" and res_tmdb)
        else (str(res_tvdb) if (media_type == "show" and res_tvdb) else None)
    )

    if short_mode:
        # B12: read-only cache check, 0 blocking external HTTP calls.
        def _read_cached_proxies() -> tuple[dict[str, dict[str, Any]], bool]:
            cached_map: dict[str, dict[str, Any]] = {
                "omdb": {}, "tvdb": {}, "fanart": {}, "tvmaze": {}, "jikan": {}, "anilist": {},
            }
            any_missing = False

            if settings.OMDB_API_KEY and (res_imdb or res_title):
                omdb_key = (
                    f"imdb:{res_imdb.strip().lower()}"
                    if res_imdb
                    else f"title:{normalize_meta_title(res_title)}:{res_year or ''}"
                )
                c = meta_proxy_service._cache_get("omdb", omdb_key)
                if isinstance(c, dict):
                    cached_map["omdb"] = c
                else:
                    any_missing = True

            if settings.THETVDB_API_KEY and res_tvdb is not None and media_type in ("movie", "show"):
                c = meta_proxy_service._cache_get("tvdb", f"{media_type}:{res_tvdb}")
                if isinstance(c, dict):
                    cached_map["tvdb"] = c
                else:
                    any_missing = True

            if settings.FANART_API_KEY and fanart_id and media_type in ("movie", "show"):
                c = meta_proxy_service._cache_get("fanart", f"{media_type}:{fanart_id.strip().lower()}")
                if isinstance(c, dict):
                    cached_map["fanart"] = c
                else:
                    any_missing = True

            if res_tvmaze is not None and media_type in (None, "show"):
                c = meta_proxy_service._cache_get("tvmaze", str(res_tvmaze))
                if isinstance(c, dict):
                    cached_map["tvmaze"] = c
                else:
                    any_missing = True

            if settings.META_JIKAN_ENABLED and res_mal is not None:
                c = meta_proxy_service._cache_get("jikan", str(res_mal))
                if isinstance(c, dict):
                    cached_map["jikan"] = c
                else:
                    any_missing = True

            if res_anilist is not None:
                c = meta_proxy_service._cache_get("anilist", str(res_anilist))
                if isinstance(c, dict):
                    cached_map["anilist"] = c
                else:
                    any_missing = True

            return cached_map, any_missing

        results, proxies_missing = await asyncio.to_thread(_read_cached_proxies)
        if proxies_missing:
            missing_upstream = True
    else:
        budget = max(0.5, float(settings.META_DETAIL_PROVIDER_TIMEOUT_S))

        async def _capped(name: str, coro: Any) -> dict[str, Any]:
            try:
                resp = await asyncio.wait_for(coro, timeout=budget)
            except asyncio.TimeoutError:
                logger.info("meta detail: provider %s exceeded %.1fs budget, skipped", name, budget)
                return {}
            except Exception:
                return {}
            data = resp.get("data") if isinstance(resp, dict) else None
            return data if isinstance(data, dict) else {}

        async def _none() -> dict[str, Any]:
            return {}

        tasks = {
            "omdb": _capped("omdb", meta_proxy_service.proxy_omdb(
                imdb_id=res_imdb, title=None if res_imdb else res_title, year=res_year,
            )) if settings.OMDB_API_KEY and (res_imdb or res_title) else _none(),
            "tvdb": _capped("tvdb", meta_proxy_service.proxy_tvdb(media_type=media_type, tvdb_id=res_tvdb))
            if settings.THETVDB_API_KEY and res_tvdb is not None and media_type in ("movie", "show") else _none(),
            "fanart": _capped("fanart", meta_proxy_service.proxy_fanart(media_type=media_type, media_id=fanart_id))
            if settings.FANART_API_KEY and fanart_id and media_type in ("movie", "show") else _none(),
            "tvmaze": _capped("tvmaze", meta_proxy_service.proxy_tvmaze(tvmaze_id=res_tvmaze))
            if res_tvmaze is not None and media_type in (None, "show") else _none(),
            "jikan": _capped("jikan", meta_proxy_service.proxy_jikan(mal_id=res_mal))
            if settings.META_JIKAN_ENABLED and res_mal is not None else _none(),
            "anilist": _capped("anilist", meta_proxy_service.proxy_anilist(anilist_id=res_anilist))
            if res_anilist is not None else _none(),
        }
        results = dict(zip(tasks.keys(), await asyncio.gather(*tasks.values())))

    # B12: schedule background cache fill when short_mode had cache misses
    warm_key = (
        imdb_id, tmdb_id, tvdb_id, tvmaze_id, mal_id, anilist_id, title, original_title_in,
        tuple(alt_titles or ()), year, media_type,
    )
    if short_mode and missing_upstream and warm_key not in _SHORT_WARM_INFLIGHT:
        _SHORT_WARM_INFLIGHT.add(warm_key)

        async def _warm_cache() -> None:
            try:
                await resolve_consolidated_media(
                    None,
                    imdb_id=imdb_id,
                    tmdb_id=tmdb_id,
                    tvdb_id=tvdb_id,
                    tvmaze_id=tvmaze_id,
                    mal_id=mal_id,
                    anilist_id=anilist_id,
                    title=title,
                    original_title_in=original_title_in,
                    alt_titles=alt_titles,
                    year=year,
                    media_type=media_type,
                    refresh=False,
                    wait="full",
                )
            except Exception:
                logger.debug("background resolve warm failed", exc_info=True)
            finally:
                _SHORT_WARM_INFLIGHT.discard(warm_key)

        create_background_task(_warm_cache(), name="meta_resolve_short_warm")

    omdb_data: dict[str, Any] = results["omdb"] if results["omdb"].get("Response") != "False" else {}
    raw_tvdb = results["tvdb"]
    tvdb_data: dict[str, Any] = raw_tvdb.get("data") if isinstance(raw_tvdb.get("data"), dict) else raw_tvdb
    fanart_data: dict[str, Any] = results["fanart"]
    tvmaze_data: dict[str, Any] = results["tvmaze"]
    jikan_data: dict[str, Any] = results["jikan"]
    anilist_data: dict[str, Any] = results["anilist"]

    # 3. Collect ALL ratings
    ratings: dict[str, Any] = {}
    if omdb_data:
        ratings.update(_extract_omdb_ratings(omdb_data))
    if base.get("sources", {}).get("rating") == "imdb_local" and base.get("rating") is not None:
        ratings["imdb"] = {"score": base["rating"], "votes": base.get("votes"), "scale": 10}
    if tmdb_detail and tmdb_detail.get("vote_average") is not None:
        ratings["tmdb"] = {
            "score": float(tmdb_detail["vote_average"]),
            "votes": tmdb_detail.get("vote_count"),
            "scale": 10,
        }
    elif base.get("tmdbRating") is not None:
        ratings["tmdb"] = {
            "score": base["tmdbRating"],
            "votes": base.get("tmdbVotes"),
            "scale": 10,
        }
    tm_rating = (tvmaze_data.get("rating") or {}).get("average") if isinstance(tvmaze_data.get("rating"), dict) else None
    if tm_rating is not None:
        ratings["tvmaze"] = {"score": float(tm_rating), "scale": 10}
    elif base.get("sources", {}).get("tvmazeId") and base.get("sources", {}).get("rating") == "tvmaze" and base.get("rating") is not None:
        ratings["tvmaze"] = {"score": base["rating"], "scale": 10}

    if isinstance(jikan_data.get("score"), (int, float)):
        ratings["mal"] = {
            "score": float(jikan_data["score"]),
            "votes": jikan_data.get("scored_by"),
            "scale": 10,
        }
    al_score = anilist_data.get("averageScore") or anilist_data.get("meanScore")
    if isinstance(al_score, (int, float)):
        ratings["anilist"] = {"score": int(al_score), "scale": 100}

    # 4. Prioritized synopsis: TMDb first if non-empty, then TVDB, OMDb, TVmaze, AniList, Jikan
    overview: Optional[str] = None
    if tmdb_detail and _clean_str(tmdb_detail.get("overview")):
        overview = _clean_str(tmdb_detail["overview"])
        sources["overview"] = "tmdb_detail"
    elif _clean_str(tvdb_data.get("overview")):
        overview = _clean_str(tvdb_data.get("overview"))
        sources["overview"] = "tvdb_proxy"
    elif _clean_str(omdb_data.get("Plot")):
        overview = _clean_str(omdb_data.get("Plot"))
        sources["overview"] = "omdb_proxy"
    elif _strip_html(tvmaze_data.get("summary")):
        overview = _strip_html(tvmaze_data.get("summary"))
        sources["overview"] = "tvmaze_proxy"
    elif _clean_str(anilist_data.get("description")):
        overview = _clean_str(anilist_data.get("description"))
        sources["overview"] = "anilist_proxy"
    elif _clean_str(jikan_data.get("synopsis")):
        overview = _clean_str(jikan_data.get("synopsis"))
        sources["overview"] = "jikan_proxy"

    # 5. Prioritized artwork
    poster_url: Optional[str] = None
    al_cover = anilist_data.get("coverImage") if isinstance(anilist_data.get("coverImage"), dict) else {}
    jk_imgs = ((jikan_data.get("images") or {}).get("jpg") or {}) if isinstance(jikan_data.get("images"), dict) else {}
    tmdb_img = tvmaze_data.get("image") if isinstance(tvmaze_data.get("image"), dict) else {}
    if tmdb_detail and _clean_str(tmdb_detail.get("poster_path")):
        poster_url = f"{_TMDB_POSTER_BASE}{tmdb_detail['poster_path']}"
        sources["posterUrl"] = "tmdb_detail"
    elif _clean_str(omdb_data.get("Poster")):
        poster_url = _clean_str(omdb_data.get("Poster"))
        sources["posterUrl"] = "omdb_proxy"
    elif _clean_str(tvdb_data.get("image")):
        poster_url = _clean_str(tvdb_data.get("image"))
        sources["posterUrl"] = "tvdb_proxy"
    elif _clean_str(tmdb_img.get("original") or tmdb_img.get("medium")):
        poster_url = _clean_str(tmdb_img.get("original") or tmdb_img.get("medium"))
        sources["posterUrl"] = "tvmaze_proxy"
    elif _clean_str(al_cover.get("extraLarge") or al_cover.get("large")):
        poster_url = _clean_str(al_cover.get("extraLarge") or al_cover.get("large"))
        sources["posterUrl"] = "anilist_proxy"
    elif _clean_str(jk_imgs.get("large_image_url") or jk_imgs.get("image_url")):
        poster_url = _clean_str(jk_imgs.get("large_image_url") or jk_imgs.get("image_url"))
        sources["posterUrl"] = "jikan_proxy"

    backdrop_url: Optional[str] = None
    if tmdb_detail and _clean_str(tmdb_detail.get("backdrop_path")):
        backdrop_url = f"{_TMDB_BACKDROP_BASE}{tmdb_detail['backdrop_path']}"
        sources["backdropUrl"] = "tmdb_detail"
    else:
        bgs = fanart_data.get("moviebackground") or fanart_data.get("showbackground") or []
        if isinstance(bgs, list) and bgs and isinstance(bgs[0], dict) and _clean_str(bgs[0].get("url")):
            backdrop_url = _clean_str(bgs[0]["url"])
            sources["backdropUrl"] = "fanart_proxy"
        elif _clean_str(anilist_data.get("bannerImage")):
            backdrop_url = _clean_str(anilist_data.get("bannerImage"))
            sources["backdropUrl"] = "anilist_proxy"

    logo_url: Optional[str] = None
    logos = fanart_data.get("hdmovielogo") or fanart_data.get("hdtvlogo") or []
    if isinstance(logos, list) and logos and isinstance(logos[0], dict) and _clean_str(logos[0].get("url")):
        logo_url = _clean_str(logos[0]["url"])
        sources["logoUrl"] = "fanart_proxy"

    # 6. Titles, genres, certifications (B5), credits (B7), trailers & collection (B11)
    al_titles = anilist_data.get("title") if isinstance(anilist_data.get("title"), dict) else {}
    final_title = (
        _clean_str(tmdb_detail.get("title") if tmdb_detail else None)
        or base.get("localizedTitle")
        or res_title
        or _clean_str(omdb_data.get("Title"))
        or _clean_str(tvmaze_data.get("name"))
        or _clean_str(al_titles.get("english") or al_titles.get("romaji"))
        or _clean_str(jikan_data.get("title"))
    )
    original_title = (
        _clean_str(tmdb_detail.get("original_title") if tmdb_detail else None)
        or base.get("title")
        or _clean_str(al_titles.get("romaji") or al_titles.get("native"))
    )
    tm_genres = ", ".join(g for g in (tvmaze_data.get("genres") or []) if isinstance(g, str)) or None
    al_genres = ", ".join(g for g in (anilist_data.get("genres") or []) if isinstance(g, str)) or None
    genres = (
        _clean_str(tmdb_detail.get("genres") if tmdb_detail else None)
        or _clean_str(omdb_data.get("Genre"))
        or tm_genres
        or al_genres
    )

    is_adult = base.get("isAdult")
    if (tmdb_detail and tmdb_detail.get("adult")) or anilist_data.get("isAdult"):
        is_adult = True
    elif is_adult is None and tmdb_detail is not None:
        is_adult = False

    raw_cert_fr = (tmdb_detail.get("cert_fr") if tmdb_detail else None) or base.get("certFr") or base.get("certFrRaw")
    raw_cert_us = (tmdb_detail.get("cert_us") if tmdb_detail else None) or base.get("certUs") or base.get("certUsRaw")
    raw_cert_fallback = _clean_str(omdb_data.get("Rated")) or base.get("certification")
    certs = normalize_certifications(
        raw_cert_fr=raw_cert_fr,
        raw_cert_us=raw_cert_us,
        raw_certification=raw_cert_fallback,
        is_adult=is_adult,
    )

    runtime_min = None
    if _clean_str(omdb_data.get("Runtime")):
        rt = _clean_str(omdb_data["Runtime"]).split()[0]
        runtime_min = _parse_int(rt)
    elif isinstance(tvmaze_data.get("averageRuntime"), int):
        runtime_min = tvmaze_data["averageRuntime"]

    matched_final = bool(
        base.get("matched") or tmdb_detail or omdb_data or tvdb_data or tvmaze_data or jikan_data or anilist_data
    )

    # B1 confidence diagnostics: inherit from lookup, or compute if matched only via upstream
    match_method = base.get("matchMethod")
    confidence = base.get("confidence")
    year_delta = base.get("yearDelta")
    title_similarity = base.get("titleSimilarity")
    type_matched = base.get("typeMatched")
    candidates_count = base.get("candidatesCount")

    final_year = (tmdb_detail.get("release_year") if tmdb_detail else None) or res_year
    if type_matched is None and media_type is not None and tmdb_detail and tmdb_detail.get("media_type"):
        type_matched = (media_type == tmdb_detail.get("media_type"))
    if matched_final and confidence is None:
        if any(x is not None for x in (imdb_id, tmdb_id, tvdb_id, tvmaze_id, mal_id, anilist_id)):
            match_method = match_method or "id"
        else:
            match_method = match_method or ("title_year" if year is not None else "title")
        year_delta = abs(int(year) - int(final_year)) if (year is not None and final_year is not None) else None
        title_similarity = meta_lookup_service.compute_title_similarity(
            [title, original_title_in, *(alt_titles or [])],
            [final_title, original_title],
        )
        candidates_count = 1
        confidence = meta_lookup_service.compute_confidence(
            matched=True,
            match_method=match_method,
            year_delta=year_delta,
            requested_year=year,
            title_similarity=title_similarity,
            type_matched=type_matched,
            candidates_count=candidates_count,
        )

    extras_dict = tmdb_extras if isinstance(tmdb_extras, dict) else {}

    return {
        "matchMethod": match_method,
        "confidence": confidence,
        "yearDelta": year_delta,
        "titleSimilarity": title_similarity,
        "typeMatched": type_matched,
        "candidatesCount": candidates_count,
        "partial": bool(short_mode and missing_upstream),
        "matched": matched_final,
        "type": media_type,
        "ids": {
            "imdbId": res_imdb,
            "tmdbId": res_tmdb,
            "tvdbId": res_tvdb,
            "tvmazeId": res_tvmaze,
            "malId": res_mal,
            "anilistId": res_anilist,
            "kitsuId": base.get("kitsuId"),
            "anidbId": base.get("anidbId"),
        },
        "title": final_title,
        "originalTitle": original_title,
        "localizedTitle": base.get("localizedTitle"),
        "year": final_year,
        "overview": overview,
        "genres": genres,
        "genreList": _split_genres(genres),
        "runtimeMinutes": runtime_min,
        "director": _clean_str(omdb_data.get("Director")),
        "actors": _clean_str(omdb_data.get("Actors")),
        "cast": extras_dict.get("cast"),
        "crew": extras_dict.get("crew"),
        "trailers": extras_dict.get("trailers"),
        "collection": extras_dict.get("collection"),
        "posterUrl": poster_url,
        "backdropUrl": backdrop_url,
        "logoUrl": logo_url,
        "isAdult": is_adult,
        "certFr": certs["certFr"],
        "certFrRaw": certs["certFrRaw"],
        "certUs": certs["certUs"],
        "certUsRaw": certs["certUsRaw"],
        "certification": certs["certification"],
        "minAge": certs["minAge"],
        "ratings": ratings,
        "sources": sources,
    }
