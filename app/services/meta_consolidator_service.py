"""Consolidated media metadata aggregator (`POST /api/meta/resolve`, `GET /api/meta/detail`).

Aggregates local dumps (`meta_local.db`: IMDb, TMDb export, TMDb details,
TVmaze, anime-offline-database) and read-through cached proxies (TMDb API,
OMDb, TVDB, Fanart.tv) into a single complete response with ALL available
ratings and prioritized fields (e.g. TMDb synopsis first if non-empty).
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
from app.services.meta_local_db import ensure_schema, open_meta_connection
from app.services.meta_proxy_service import IMDB_ID_RE
from app.services.meta_v2_v3_sync_service import TMDB_API_BASE, _parse_tmdb_detail_row

logger = logging.getLogger("plexhub.meta_consolidator")

_TMDB_POSTER_BASE = "https://image.tmdb.org/t/p/w500"
_TMDB_BACKDROP_BASE = "https://image.tmdb.org/t/p/w1280"
_HTML_TAG_RE = re.compile(r"<[^>]+>")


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
        append = "release_dates,external_ids" if resolved_type == "movie" else "content_ratings,external_ids"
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

    return await asyncio.to_thread(_store)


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
    db: AsyncSession,
    *,
    imdb_id: Optional[str] = None,
    tmdb_id: Optional[int] = None,
    tvdb_id: Optional[int] = None,
    tvmaze_id: Optional[int] = None,
    mal_id: Optional[int] = None,
    anilist_id: Optional[int] = None,
    title: Optional[str] = None,
    year: Optional[int] = None,
    media_type: Optional[str] = None,
    refresh: bool = False,
) -> dict[str, Any]:
    """Return a single consolidated metadata object combining all local & cached scrapers."""
    base_list = await meta_lookup_service.batch_lookup(
        db,
        [{"imdbId": imdb_id, "tmdbId": tmdb_id, "title": title, "year": year, "type": media_type}],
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

    # 1. TMDb detail (local first, fetch on-demand if missing or refresh=True)
    tmdb_detail = None if refresh else await asyncio.to_thread(_read_tmdb_detail_local, res_tmdb, media_type)
    if tmdb_detail is None and settings.TMDB_API_KEY:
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

    # 2. Optional cached proxies (OMDb, TVDB, Fanart.tv, TVmaze, Jikan, AniList),
    # run concurrently, each capped by META_DETAIL_PROVIDER_TIMEOUT_S: a slow or
    # dead upstream (Jikan) costs at most that budget instead of blocking the
    # whole fiche. A provider that times out is simply left out of this answer.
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

    fanart_id = str(res_tmdb) if (media_type == "movie" and res_tmdb) else (str(res_tvdb) if (media_type == "show" and res_tvdb) else None)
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
    tm_imgs = tmdb_img = tvmaze_data.get("image") if isinstance(tvmaze_data.get("image"), dict) else {}
    _ = tm_imgs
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

    # 6. Titles, genres, certifications, credits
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
    cert_fr = (tmdb_detail.get("cert_fr") if tmdb_detail else None) or base.get("certFr")
    cert_us = (tmdb_detail.get("cert_us") if tmdb_detail else None) or base.get("certUs")
    certification = cert_fr or cert_us or _clean_str(omdb_data.get("Rated")) or base.get("certification")

    is_adult = base.get("isAdult")
    if (tmdb_detail and tmdb_detail.get("adult")) or anilist_data.get("isAdult"):
        is_adult = True

    runtime_min = None
    if _clean_str(omdb_data.get("Runtime")):
        rt = _clean_str(omdb_data["Runtime"]).split()[0]
        runtime_min = _parse_int(rt)
    elif isinstance(tvmaze_data.get("averageRuntime"), int):
        runtime_min = tvmaze_data["averageRuntime"]

    return {
        "matchMethod": base.get("matchMethod"),
        "matched": bool(base.get("matched") or tmdb_detail or omdb_data or tvdb_data or tvmaze_data or jikan_data or anilist_data),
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
        "year": (tmdb_detail.get("release_year") if tmdb_detail else None) or res_year,
        "overview": overview,
        "genres": genres,
        "runtimeMinutes": runtime_min,
        "director": _clean_str(omdb_data.get("Director")),
        "actors": _clean_str(omdb_data.get("Actors")),
        "posterUrl": poster_url,
        "backdropUrl": backdrop_url,
        "logoUrl": logo_url,
        "isAdult": is_adult,
        "certFr": cert_fr,
        "certUs": cert_us,
        "certification": certification,
        "ratings": ratings,
        "sources": sources,
    }
