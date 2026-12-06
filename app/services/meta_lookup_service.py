"""Batch local metadata lookup (`POST /api/meta/lookup`).

Queries `DATA_DIR/meta_local.db` (IMDb basics/ratings + TMDb daily exports)
in a single thread call per batch, and optionally enriches `certification` /
cross-IDs from `ai_tmdb_cache` in `plexhub.db` (zero external API calls).
"""
from __future__ import annotations

import asyncio
import sqlite3
from typing import Any, Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.database import Media
from app.services.meta_local_db import normalize_meta_title, open_meta_connection

_MOVIE_IMDB_TYPES = ("movie", "tvMovie", "short", "video")
_SHOW_IMDB_TYPES = ("tvSeries", "tvMiniSeries", "tvSpecial")


def _norm_imdb_id(raw: Optional[str]) -> Optional[str]:
    if not raw:
        return None
    s = raw.strip().lower()
    if not s:
        return None
    if s.startswith("imdb://"):
        s = s[7:]
    if s.isdigit():
        s = f"tt{s}"
    return s if s.startswith("tt") else None


def _imdb_types_for(media_type: Optional[str]) -> tuple[str, ...]:
    if media_type == "movie":
        return _MOVIE_IMDB_TYPES
    if media_type == "show":
        return _SHOW_IMDB_TYPES
    return _MOVIE_IMDB_TYPES + _SHOW_IMDB_TYPES


def _lookup_imdb_row(
    conn: sqlite3.Connection,
    *,
    imdb_id: Optional[str],
    norm_title: str,
    year: Optional[int],
    media_type: Optional[str],
) -> Optional[sqlite3.Row]:
    if imdb_id:
        return conn.execute(
            "SELECT * FROM imdb_titles WHERE tconst = ?",
            (imdb_id,),
        ).fetchone()

    if not norm_title:
        return None

    types = _imdb_types_for(media_type)
    placeholders = ",".join("?" for _ in types)
    if year is not None:
        # Exact year first, then +-1 year tolerance, preferring highest vote count
        row = conn.execute(
            f"SELECT * FROM imdb_titles "
            f"WHERE norm_title = ? AND start_year = ? AND title_type IN ({placeholders}) "
            f"ORDER BY COALESCE(votes, -1) DESC LIMIT 1",
            (norm_title, year, *types),
        ).fetchone()
        if row is not None:
            return row
        row = conn.execute(
            f"SELECT * FROM imdb_titles "
            f"WHERE norm_title = ? AND start_year BETWEEN ? AND ? AND title_type IN ({placeholders}) "
            f"ORDER BY ABS(start_year - ?) ASC, COALESCE(votes, -1) DESC LIMIT 1",
            (norm_title, year - 1, year + 1, *types, year),
        ).fetchone()
        if row is not None:
            return row
    else:
        row = conn.execute(
            f"SELECT * FROM imdb_titles "
            f"WHERE norm_title = ? AND title_type IN ({placeholders}) "
            f"ORDER BY COALESCE(votes, -1) DESC LIMIT 1",
            (norm_title, *types),
        ).fetchone()
        if row is not None:
            return row

    # Fallback: localized / alternative title in `imdb_akas` (e.g. French title)
    aka_rows = conn.execute(
        "SELECT DISTINCT title_id FROM imdb_akas WHERE norm_title = ? LIMIT 50",
        (norm_title,),
    ).fetchall()
    if not aka_rows:
        return None
    aka_ids = [r["title_id"] for r in aka_rows]
    id_ph = ",".join("?" for _ in aka_ids)
    if year is not None:
        row = conn.execute(
            f"SELECT * FROM imdb_titles "
            f"WHERE tconst IN ({id_ph}) AND start_year BETWEEN ? AND ? AND title_type IN ({placeholders}) "
            f"ORDER BY ABS(start_year - ?) ASC, COALESCE(votes, -1) DESC LIMIT 1",
            (*aka_ids, year - 1, year + 1, *types, year),
        ).fetchone()
        if row is not None:
            return row
    return conn.execute(
        f"SELECT * FROM imdb_titles "
        f"WHERE tconst IN ({id_ph}) AND title_type IN ({placeholders}) "
        f"ORDER BY COALESCE(votes, -1) DESC LIMIT 1",
        (*aka_ids, *types),
    ).fetchone()


def _lookup_tmdb_row(
    conn: sqlite3.Connection,
    *,
    tmdb_id: Optional[int],
    norm_title: str,
    media_type: Optional[str],
) -> Optional[sqlite3.Row]:
    types = (media_type,) if media_type in ("movie", "show") else ("movie", "show")
    placeholders = ",".join("?" for _ in types)
    if tmdb_id is not None:
        return conn.execute(
            f"SELECT * FROM tmdb_exports WHERE tmdb_id = ? AND media_type IN ({placeholders}) LIMIT 1",
            (tmdb_id, *types),
        ).fetchone()

    if not norm_title:
        return None

    return conn.execute(
        f"SELECT * FROM tmdb_exports WHERE norm_title = ? AND media_type IN ({placeholders}) "
        f"ORDER BY COALESCE(popularity, -1) DESC LIMIT 1",
        (norm_title, *types),
    ).fetchone()


def _lookup_tmdb_detail_row(
    conn: sqlite3.Connection,
    *,
    tmdb_id: Optional[int],
    imdb_id: Optional[str],
    media_type: Optional[str],
) -> Optional[sqlite3.Row]:
    types = (media_type,) if media_type in ("movie", "show") else ("movie", "show")
    placeholders = ",".join("?" for _ in types)
    if tmdb_id is not None:
        row = conn.execute(
            f"SELECT * FROM tmdb_details WHERE tmdb_id = ? AND media_type IN ({placeholders}) LIMIT 1",
            (tmdb_id, *types),
        ).fetchone()
        if row is not None:
            return row
    if imdb_id:
        return conn.execute(
            f"SELECT * FROM tmdb_details WHERE imdb_id = ? AND media_type IN ({placeholders}) LIMIT 1",
            (imdb_id, *types),
        ).fetchone()
    return None


def _lookup_tvmaze_row(
    conn: sqlite3.Connection,
    *,
    imdb_id: Optional[str],
    norm_title: str,
    year: Optional[int],
) -> Optional[sqlite3.Row]:
    if imdb_id:
        row = conn.execute("SELECT * FROM tvmaze_shows WHERE imdb_id = ? LIMIT 1", (imdb_id,)).fetchone()
        if row is not None:
            return row
    if not norm_title:
        return None
    if year is not None:
        row = conn.execute(
            "SELECT * FROM tvmaze_shows WHERE norm_title = ? AND premiered_year BETWEEN ? AND ? "
            "ORDER BY COALESCE(weight, -1) DESC LIMIT 1",
            (norm_title, year - 1, year + 1),
        ).fetchone()
        if row is not None:
            return row
    return conn.execute(
        "SELECT * FROM tvmaze_shows WHERE norm_title = ? ORDER BY COALESCE(weight, -1) DESC LIMIT 1",
        (norm_title,),
    ).fetchone()


def _lookup_anime_row(
    conn: sqlite3.Connection,
    *,
    norm_title: str,
    year: Optional[int],
) -> Optional[sqlite3.Row]:
    if not norm_title:
        return None
    if year is not None:
        row = conn.execute(
            "SELECT * FROM anime_entries WHERE norm_title = ? AND year BETWEEN ? AND ? LIMIT 1",
            (norm_title, year - 1, year + 1),
        ).fetchone()
        if row is not None:
            return row
    row = conn.execute(
        "SELECT * FROM anime_entries WHERE norm_title = ? LIMIT 1",
        (norm_title,),
    ).fetchone()
    if row is not None:
        return row

    # Fallback: match against anime_synonyms (English / localized / short titles)
    try:
        if year is not None:
            row = conn.execute(
                "SELECT a.* FROM anime_synonyms s "
                "JOIN anime_entries a ON a.id = s.anime_id "
                "WHERE s.norm_title = ? AND a.year BETWEEN ? AND ? LIMIT 1",
                (norm_title, year - 1, year + 1),
            ).fetchone()
            if row is not None:
                return row
        return conn.execute(
            "SELECT a.* FROM anime_synonyms s "
            "JOIN anime_entries a ON a.id = s.anime_id "
            "WHERE s.norm_title = ? LIMIT 1",
            (norm_title,),
        ).fetchone()
    except sqlite3.OperationalError:
        return None


def _lookup_batch_sync(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    conn = open_meta_connection(readonly=True)
    try:
        out: list[dict[str, Any]] = []
        for idx, item in enumerate(items):
            imdb_id = _norm_imdb_id(item.get("imdbId"))
            tmdb_id = item.get("tmdbId")
            media_type = item.get("type")
            title = item.get("title")
            year = item.get("year")
            norm_title = normalize_meta_title(title)

            imdb_row = _lookup_imdb_row(
                conn,
                imdb_id=imdb_id,
                norm_title=norm_title,
                year=year,
                media_type=media_type,
            )

            # Prefer IMDb's own original/primary title when searching tmdb_exports
            # so a query like "Matrix (1999)" doesn't collide with "Matrix (1973)".
            tmdb_norm = (
                normalize_meta_title(imdb_row["original_title"] or imdb_row["primary_title"])
                if imdb_row is not None
                else norm_title
            )

            tmdb_row = _lookup_tmdb_row(
                conn,
                tmdb_id=tmdb_id,
                norm_title=tmdb_norm,
                media_type=media_type,
            )

            # Check tmdb_details early so a tmdbId-only lookup can also resolve imdb_id
            # and back-fill IMDb rating/votes/year/localizedTitle!
            detail_row = _lookup_tmdb_detail_row(
                conn,
                tmdb_id=(int(tmdb_row["tmdb_id"]) if tmdb_row is not None else tmdb_id),
                imdb_id=(imdb_row["tconst"] if imdb_row is not None else imdb_id),
                media_type=media_type,
            )

            if imdb_row is None:
                discovered_imdb = (detail_row["imdb_id"] if detail_row is not None else None)
                discovered_title = (
                    normalize_meta_title(detail_row["original_title"] or detail_row["title"])
                    if detail_row is not None
                    else (normalize_meta_title(tmdb_row["original_title"]) if tmdb_row is not None else "")
                )
                discovered_year = detail_row["release_year"] if detail_row is not None else year
                if discovered_imdb or discovered_title:
                    imdb_row = _lookup_imdb_row(
                        conn,
                        imdb_id=discovered_imdb,
                        norm_title=discovered_title,
                        year=discovered_year,
                        media_type=media_type,
                    )

            sources: dict[str, str] = {}
            res_imdb: Optional[str] = None
            res_tmdb: Optional[int] = None
            res_title: Optional[str] = None
            res_localized_title: Optional[str] = None
            res_year: Optional[int] = None
            res_rating: Optional[float] = None
            res_votes: Optional[int] = None
            is_adult: Optional[bool] = None

            if imdb_row is not None:
                res_imdb = imdb_row["tconst"]
                sources["imdbId"] = "imdb_local"
                res_title = imdb_row["primary_title"]
                sources["title"] = "imdb_local"
                if imdb_row["start_year"] is not None:
                    res_year = imdb_row["start_year"]
                    sources["year"] = "imdb_local"
                if imdb_row["rating"] is not None:
                    res_rating = float(imdb_row["rating"])
                    sources["rating"] = "imdb_local"
                if imdb_row["votes"] is not None:
                    res_votes = int(imdb_row["votes"])
                    sources["votes"] = "imdb_local"
                is_adult = bool(imdb_row["is_adult"])
                sources["isAdult"] = "imdb_local"
                aka_fr = conn.execute(
                    "SELECT title FROM imdb_akas WHERE title_id = ? AND region = 'FR' LIMIT 1",
                    (res_imdb,),
                ).fetchone()
                if aka_fr is not None:
                    res_localized_title = aka_fr["title"]
                    sources["localizedTitle"] = "imdb_akas"

            if tmdb_row is not None:
                res_tmdb = int(tmdb_row["tmdb_id"])
                sources["tmdbId"] = "tmdb_export"
                if res_title is None and tmdb_row["original_title"]:
                    res_title = tmdb_row["original_title"]
                    sources["title"] = "tmdb_export"
                if tmdb_row["adult"]:
                    is_adult = True
                    sources["isAdult"] = "tmdb_export"
                elif is_adult is None:
                    is_adult = False
                    sources["isAdult"] = "tmdb_export"

            # Backend v2: TMDb detail (FR/US certifications & cross-IDs)
            if detail_row is None:
                detail_row = _lookup_tmdb_detail_row(
                    conn,
                    tmdb_id=res_tmdb or tmdb_id,
                    imdb_id=res_imdb or imdb_id,
                    media_type=media_type,
                )
            cert_fr: Optional[str] = None
            cert_us: Optional[str] = None
            certification: Optional[str] = None
            tmdb_rating: Optional[float] = None
            tmdb_votes: Optional[int] = None
            if detail_row is not None:
                if res_tmdb is None:
                    res_tmdb = int(detail_row["tmdb_id"])
                    sources["tmdbId"] = "tmdb_detail"
                if res_imdb is None and detail_row["imdb_id"]:
                    res_imdb = detail_row["imdb_id"]
                    sources["imdbId"] = "tmdb_detail"
                if res_title is None and detail_row["title"]:
                    res_title = detail_row["title"]
                    sources["title"] = "tmdb_detail"
                if res_year is None and detail_row["release_year"] is not None:
                    res_year = detail_row["release_year"]
                    sources["year"] = "tmdb_detail"
                if detail_row["vote_average"] is not None:
                    tmdb_rating = float(detail_row["vote_average"])
                    sources["tmdbRating"] = "tmdb_detail"
                    if res_rating is None:
                        res_rating = tmdb_rating
                        sources["rating"] = "tmdb_detail"
                if detail_row["vote_count"] is not None:
                    tmdb_votes = int(detail_row["vote_count"])
                    sources["tmdbVotes"] = "tmdb_detail"
                    if res_votes is None:
                        res_votes = tmdb_votes
                        sources["votes"] = "tmdb_detail"
                if detail_row["cert_fr"]:
                    cert_fr = detail_row["cert_fr"]
                    sources["certFr"] = "tmdb_detail"
                if detail_row["cert_us"]:
                    cert_us = detail_row["cert_us"]
                    sources["certUs"] = "tmdb_detail"
                certification = cert_fr or cert_us
                if certification:
                    sources["certification"] = "tmdb_detail"
                if detail_row["adult"]:
                    is_adult = True
                    sources["isAdult"] = "tmdb_detail"
                elif is_adult is None:
                    is_adult = False
                    sources["isAdult"] = "tmdb_detail"

            # Backend v3: TVmaze (for shows)
            tvmaze_row = None
            tvmaze_id: Optional[int] = None
            tvdb_id: Optional[int] = None
            if media_type in (None, "show"):
                tvmaze_row = _lookup_tvmaze_row(
                    conn,
                    imdb_id=res_imdb or imdb_id,
                    norm_title=norm_title or tmdb_norm,
                    year=res_year or year,
                )
                if tvmaze_row is not None:
                    tvmaze_id = int(tvmaze_row["tvmaze_id"])
                    sources["tvmazeId"] = "tvmaze"
                    if tvmaze_row["tvdb_id"] is not None:
                        tvdb_id = int(tvmaze_row["tvdb_id"])
                        sources["tvdbId"] = "tvmaze"
                    if res_imdb is None and tvmaze_row["imdb_id"]:
                        res_imdb = tvmaze_row["imdb_id"]
                        sources["imdbId"] = "tvmaze"
                    if res_rating is None and tvmaze_row["rating"] is not None:
                        res_rating = float(tvmaze_row["rating"])
                        sources["rating"] = "tvmaze"
                    if res_title is None and tvmaze_row["name"]:
                        res_title = tvmaze_row["name"]
                        sources["title"] = "tvmaze"

            # Backend v3: anime-offline-database (check user title, then IMDb title)
            anime_row = _lookup_anime_row(
                conn,
                norm_title=norm_title or tmdb_norm,
                year=res_year or year,
            )
            if anime_row is None and imdb_row is not None:
                alt_norm = normalize_meta_title(imdb_row["original_title"] or imdb_row["primary_title"])
                if alt_norm and alt_norm != (norm_title or tmdb_norm):
                    anime_row = _lookup_anime_row(
                        conn,
                        norm_title=alt_norm,
                        year=res_year or year,
                    )
            mal_id = anilist_id = kitsu_id = anidb_id = None
            if anime_row is not None:
                if anime_row["mal_id"] is not None:
                    mal_id = int(anime_row["mal_id"])
                    sources["malId"] = "anime_offline"
                if anime_row["anilist_id"] is not None:
                    anilist_id = int(anime_row["anilist_id"])
                    sources["anilistId"] = "anime_offline"
                if anime_row["kitsu_id"] is not None:
                    kitsu_id = int(anime_row["kitsu_id"])
                    sources["kitsuId"] = "anime_offline"
                if anime_row["anidb_id"] is not None:
                    anidb_id = int(anime_row["anidb_id"])
                    sources["anidbId"] = "anime_offline"

            matched = any(r is not None for r in (imdb_row, tmdb_row, detail_row, tvmaze_row, anime_row))
            out.append({
                "index": idx,
                "matched": matched,
                "imdbId": res_imdb or imdb_id,
                "tmdbId": res_tmdb or tmdb_id,
                "tvdbId": tvdb_id,
                "tvmazeId": tvmaze_id,
                "malId": mal_id,
                "anilistId": anilist_id,
                "kitsuId": kitsu_id,
                "anidbId": anidb_id,
                "title": res_title,
                "localizedTitle": res_localized_title,
                "year": res_year,
                "rating": res_rating,
                "votes": res_votes,
                "tmdbRating": tmdb_rating,
                "tmdbVotes": tmdb_votes,
                "isAdult": is_adult,
                "certification": certification,
                "certFr": cert_fr,
                "certUs": cert_us,
                "sources": sources,
            })
        return out
    finally:
        conn.close()


async def batch_lookup(db: AsyncSession, items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Resolve a batch of items against `meta_local.db` and `ai_tmdb_cache`."""
    if not items:
        return []

    results = await asyncio.to_thread(_lookup_batch_sync, items)

    # Best-effort cross-ID/isAdult enrichment from `media` table (no external calls).
    # NEVER copy `Media.content_rating` into `certification` — Xtream/legacy rows
    # often carry unreliable "TP"/"18" values that could unblock adult content for kids.
    tmdb_strs = sorted({str(r["tmdbId"]) for r in results if isinstance(r.get("tmdbId"), int)})
    if tmdb_strs:
        cached_rows = (
            await db.execute(
                select(Media).where(
                    Media.tmdb_id.in_(tmdb_strs),
                    Media.imdb_id.isnot(None),
                )
            )
        ).scalars().all()
        by_tid = {str(c.tmdb_id): c for c in cached_rows if c.tmdb_id}
        for r in results:
            tid = r.get("tmdbId")
            c = by_tid.get(str(tid)) if isinstance(tid, int) else None
            if c is None:
                continue
            if not r.get("imdbId") and c.imdb_id:
                r["imdbId"] = c.imdb_id
                r["sources"]["imdbId"] = "local_media_cache"
                r["matched"] = True
            if r.get("isAdult") is None and c.is_adult is not None:
                r["isAdult"] = bool(c.is_adult)
                r["sources"]["isAdult"] = "local_media_cache"

    return results


def _get_series_episodes_sync(imdb_id: str) -> list[dict[str, Any]]:
    norm = _norm_imdb_id(imdb_id)
    if not norm:
        return []
    conn = open_meta_connection(readonly=True)
    try:
        rows = conn.execute(
            """
            SELECT e.tconst, e.season_number, e.episode_number,
                   t.primary_title, t.rating, t.votes
            FROM imdb_episodes e
            LEFT JOIN imdb_titles t ON t.tconst = e.tconst
            WHERE e.parent_tconst = ?
            ORDER BY COALESCE(e.season_number, 9999) ASC, COALESCE(e.episode_number, 9999) ASC, e.tconst ASC
            """,
            (norm,),
        ).fetchall()
        return [
            {
                "imdbId": r["tconst"],
                "seasonNumber": r["season_number"],
                "episodeNumber": r["episode_number"],
                "title": r["primary_title"],
                "rating": float(r["rating"]) if r["rating"] is not None else None,
                "votes": int(r["votes"]) if r["votes"] is not None else None,
            }
            for r in rows
        ]
    finally:
        conn.close()


async def get_series_episodes(imdb_id: str) -> list[dict[str, Any]]:
    """Return ordered episodes for *imdb_id* from `imdb_episodes`."""
    return await asyncio.to_thread(_get_series_episodes_sync, imdb_id)
