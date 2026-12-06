"""Batch local metadata lookup (`POST /api/meta/lookup`).

Queries `DATA_DIR/meta_local.db` (IMDb basics/ratings + TMDb daily exports)
in a single thread call per batch, and optionally enriches `certification` /
cross-IDs from `ai_tmdb_cache` in `plexhub.db` (zero external API calls).
"""
from __future__ import annotations

import asyncio
import sqlite3
from typing import Any, Optional

from sqlalchemy.ext.asyncio import AsyncSession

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
) -> tuple[Optional[sqlite3.Row], bool]:
    if imdb_id:
        row = conn.execute(
            "SELECT * FROM imdb_titles WHERE tconst = ?",
            (imdb_id,),
        ).fetchone()
        return row, False

    if not norm_title:
        return None, False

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
            return row, False
        row = conn.execute(
            f"SELECT * FROM imdb_titles "
            f"WHERE norm_title = ? AND start_year BETWEEN ? AND ? AND title_type IN ({placeholders}) "
            f"ORDER BY ABS(start_year - ?) ASC, COALESCE(votes, -1) DESC LIMIT 1",
            (norm_title, year - 1, year + 1, *types, year),
        ).fetchone()
        if row is not None:
            return row, False
    else:
        row = conn.execute(
            f"SELECT * FROM imdb_titles "
            f"WHERE norm_title = ? AND title_type IN ({placeholders}) "
            f"ORDER BY COALESCE(votes, -1) DESC LIMIT 1",
            (norm_title, *types),
        ).fetchone()
        if row is not None:
            return row, False

    # Fallback: localized / alternative title in `imdb_akas` (e.g. French title)
    aka_rows = conn.execute(
        "SELECT DISTINCT title_id FROM imdb_akas WHERE norm_title = ? LIMIT 50",
        (norm_title,),
    ).fetchall()
    if not aka_rows:
        return None, False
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
            return row, True
    row = conn.execute(
        f"SELECT * FROM imdb_titles "
        f"WHERE tconst IN ({id_ph}) AND title_type IN ({placeholders}) "
        f"ORDER BY COALESCE(votes, -1) DESC LIMIT 1",
        (*aka_ids, *types),
    ).fetchone()
    return row, (row is not None)


def _lookup_tmdb_by_orig_titles(
    conn: sqlite3.Connection,
    *,
    orig_titles: list[str],
    media_type: Optional[str],
) -> Optional[sqlite3.Row]:
    """Exact match against `tmdb_exports.original_title` for CJK / non-ASCII titles
    whose ASCII `norm_title` is empty (e.g. 'ワンピース', '進撃の巨人')."""
    cleaned = list(dict.fromkeys(t.strip() for t in orig_titles if isinstance(t, str) and t.strip()))
    if not cleaned:
        return None
    types = (media_type,) if media_type in ("movie", "show") else ("movie", "show")
    t_ph = ",".join("?" for _ in types)
    o_ph = ",".join("?" for _ in cleaned)
    return conn.execute(
        f"SELECT * FROM tmdb_exports "
        f"WHERE media_type IN ({t_ph}) AND original_title IN ({o_ph}) "
        f"ORDER BY COALESCE(popularity, -1) DESC LIMIT 1",
        (*types, *cleaned),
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


_MOVIE_ANIME_TYPES = ("MOVIE", "OVA")
_SHOW_ANIME_TYPES = ("TV", "ONA")


def _anime_types_for(media_type: Optional[str]) -> Optional[tuple[str, ...]]:
    if media_type == "movie":
        return _MOVIE_ANIME_TYPES
    if media_type == "show":
        return _SHOW_ANIME_TYPES
    return None


def _lookup_anime_row(
    conn: sqlite3.Connection,
    *,
    norm_title: str,
    year: Optional[int],
    media_type: Optional[str] = None,
) -> Optional[sqlite3.Row]:
    if not norm_title:
        return None

    atypes = _anime_types_for(media_type)
    type_clause = f" AND anime_type IN ({','.join('?' for _ in atypes)})" if atypes else ""
    type_params: tuple = atypes if atypes else ()

    if year is not None:
        # Strict year (+/-1) match: prevents live-action remakes (One Piece 2023,
        # Death Note 2017) from inheriting the 1999/2006 anime's MAL/AniList IDs.
        row = conn.execute(
            f"SELECT * FROM anime_entries WHERE norm_title = ? AND year BETWEEN ? AND ?{type_clause} LIMIT 1",
            (norm_title, year - 1, year + 1, *type_params),
        ).fetchone()
        if row is not None:
            return row
        try:
            a_type_clause = f" AND a.anime_type IN ({','.join('?' for _ in atypes)})" if atypes else ""
            return conn.execute(
                f"SELECT a.* FROM anime_synonyms s "
                f"JOIN anime_entries a ON a.id = s.anime_id "
                f"WHERE s.norm_title = ? AND a.year BETWEEN ? AND ?{a_type_clause} LIMIT 1",
                (norm_title, year - 1, year + 1, *type_params),
            ).fetchone()
        except sqlite3.OperationalError:
            return None

    # No year known: direct anime_entries match only (never generic synonyms).
    return conn.execute(
        f"SELECT * FROM anime_entries WHERE norm_title = ?{type_clause} LIMIT 1",
        (norm_title, *type_params),
    ).fetchone()


_ANIME_GENRE_TOKENS = ("animation", "anime")


def genres_rule_out_anime(*genre_values: Optional[str]) -> bool:
    """True when at least one (TMDb) genre list is known and none of them says
    Animation/Anime: the title is live action, so anime cross-IDs found by
    title would be a false match (e.g. "Dune" 2021 vs "Suna no Wakusei")."""
    known = [g for g in genre_values if isinstance(g, str) and g.strip()]
    if not known:
        return False
    joined = " ".join(known).lower()
    return not any(tok in joined for tok in _ANIME_GENRE_TOKENS)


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

            imdb_row, imdb_via_aka = _lookup_imdb_row(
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
            # Fallback 1: IMDb primary_title (e.g. Death Note where original_title='Desu nôto')
            tmdb_from_primary_fallback = False
            if tmdb_row is None and tmdb_id is None and imdb_row is not None:
                prim_norm = normalize_meta_title(imdb_row["primary_title"])
                if prim_norm and prim_norm != tmdb_norm:
                    tmdb_row = _lookup_tmdb_row(
                        conn,
                        tmdb_id=None,
                        norm_title=prim_norm,
                        media_type=media_type,
                    )
                    if tmdb_row is not None:
                        tmdb_from_primary_fallback = True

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
                    imdb_row, imdb_via_aka = _lookup_imdb_row(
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

            # Backend v3: anime-offline-database (check user title, then IMDb title).
            # Skipped when TMDb genres say the title is live action. Only TMDb:
            # it tags anime "Animation" reliably, TVmaze often does not.
            anime_ruled_out = genres_rule_out_anime(
                detail_row["genres"] if detail_row is not None else None,
            )
            anime_row = None if anime_ruled_out else _lookup_anime_row(
                conn,
                norm_title=norm_title or tmdb_norm,
                year=res_year or year,
                media_type=media_type,
            )
            if anime_row is None and not anime_ruled_out and imdb_row is not None:
                alt_norm = normalize_meta_title(imdb_row["original_title"] or imdb_row["primary_title"])
                if alt_norm and alt_norm != (norm_title or tmdb_norm):
                    anime_row = _lookup_anime_row(
                        conn,
                        norm_title=alt_norm,
                        year=res_year or year,
                        media_type=media_type,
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
                # Fallback for tmdbId: Japanese anime in tmdb_exports often have a CJK
                # original_title (e.g. 'ワンピース', '進撃の巨人') whose ASCII norm_title is
                # empty. Bridge via raw CJK synonyms stored in anime_synonyms. Also prefer
                # a CJK anime match over a generic ASCII primary_title fallback (e.g.
                # One Piece 1999 'ワンピース' -> 37854 instead of Netflix live-action 111110).
                if (res_tmdb is None or tmdb_from_primary_fallback) and tmdb_id is None:
                    try:
                        anime_syns = [
                            r["norm_title"]
                            for r in conn.execute(
                                "SELECT norm_title FROM anime_synonyms WHERE anime_id = ? LIMIT 200",
                                (anime_row["id"],),
                            ).fetchall()
                        ]
                    except sqlite3.OperationalError:
                        anime_syns = []
                    # When overriding a primary_title fallback, only trust non-ASCII/CJK native titles
                    # so we don't replace a valid ASCII match with an unrelated English synonym.
                    if tmdb_from_primary_fallback:
                        cands = [s for s in anime_syns if not s.isascii()]
                    else:
                        cands = ([anime_row["title"]] if anime_row["title"] else []) + anime_syns
                    if cands:
                        tmdb_anime_row = _lookup_tmdb_by_orig_titles(
                            conn, orig_titles=cands, media_type=media_type,
                        )
                        if tmdb_anime_row is not None:
                            res_tmdb = int(tmdb_anime_row["tmdb_id"])
                            sources["tmdbId"] = "tmdb_export"

            matched = any(r is not None for r in (imdb_row, tmdb_row, detail_row, tvmaze_row, anime_row))
            if not matched:
                match_method = None
            elif imdb_id or tmdb_id:
                match_method = "id"
            elif imdb_via_aka:
                match_method = "aka_year" if year is not None else "aka"
            elif year is not None:
                match_method = "title_year"
            else:
                match_method = "title"
            out.append({
                "index": idx,
                "matched": matched,
                "matchMethod": match_method,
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


async def batch_lookup(db: AsyncSession | None, items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Resolve a batch of items against `meta_local.db` (zero plexhub.db locks)."""
    _ = db
    if not items:
        return []
    return await asyncio.to_thread(_lookup_batch_sync, items)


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
