"""Batch local metadata lookup (`POST /api/meta/lookup`).

Queries `DATA_DIR/meta_local.db` (IMDb basics/ratings + TMDb daily exports +
TMDb details + TVmaze + anime-offline-database) in a single thread call per
batch (zero external API calls on the hot path).

Supports Plan B1 (deterministic confidence score & diagnostics), B2 (extended
IDs `tvdbId`/`malId`/`anilistId` and `originalTitle`/`altTitles` fallback),
B5 (normalized FR/US certifications & `minAge`), B6 (non-blocking background
`tmdb_details` prefetch), and B8 (`genreList`).
"""
from __future__ import annotations

import asyncio
from difflib import SequenceMatcher
import sqlite3
from typing import Any, Optional

from sqlalchemy.ext.asyncio import AsyncSession

from app.services import meta_prefetch_service
from app.services.meta_certification import normalize_certifications
from app.services.meta_local_db import normalize_meta_title, open_meta_connection

_MOVIE_IMDB_TYPES = ("movie", "tvMovie", "short", "video")
_SHOW_IMDB_TYPES = ("tvSeries", "tvMiniSeries", "tvSpecial")
_MOVIE_ANIME_TYPES = ("MOVIE", "OVA")
_SHOW_ANIME_TYPES = ("TV", "ONA")
_ANIME_GENRE_TOKENS = ("animation", "anime")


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


def _media_type_from_imdb_type(title_type: Optional[str]) -> Optional[str]:
    if title_type in _MOVIE_IMDB_TYPES:
        return "movie"
    if title_type in _SHOW_IMDB_TYPES:
        return "show"
    return None


def _media_type_from_anime_type(anime_type: Optional[str]) -> Optional[str]:
    if not anime_type:
        return None
    up = anime_type.upper()
    if up in _MOVIE_ANIME_TYPES:
        return "movie"
    if up in _SHOW_ANIME_TYPES:
        return "show"
    return None


def _anime_types_for(media_type: Optional[str]) -> Optional[tuple[str, ...]]:
    if media_type == "movie":
        return _MOVIE_ANIME_TYPES
    if media_type == "show":
        return _SHOW_ANIME_TYPES
    return None


def _split_genres(raw: Optional[str]) -> Optional[list[str]]:
    if not isinstance(raw, str) or not raw.strip():
        return None
    parts = [g.strip() for g in raw.split(",") if g.strip()]
    return parts or None


def _count_tied_rows(rows: list[sqlite3.Row], year: Optional[int]) -> int:
    """Count how many candidates tie at the best year distance."""
    if not rows:
        return 0
    if len(rows) == 1:
        return 1
    if year is None:
        return len(rows)
    first_y = rows[0]["start_year"] if "start_year" in rows[0].keys() else None
    if first_y is None:
        return len(rows)
    best_delta = abs(int(first_y) - year)
    return sum(
        1
        for r in rows
        if r["start_year"] is not None and abs(int(r["start_year"]) - year) == best_delta
    )


def _lookup_imdb_by_id(
    conn: sqlite3.Connection,
    imdb_id: Optional[str],
) -> Optional[sqlite3.Row]:
    if not imdb_id:
        return None
    return conn.execute(
        "SELECT * FROM imdb_titles WHERE tconst = ?",
        (imdb_id,),
    ).fetchone()


def _lookup_imdb_by_title(
    conn: sqlite3.Connection,
    *,
    norm_title: str,
    year: Optional[int],
    media_type: Optional[str],
    allow_yearless: bool = True,
) -> tuple[Optional[sqlite3.Row], bool, int]:
    """Return `(row, via_aka, candidates_count)` for a single normalized title."""
    if not norm_title:
        return None, False, 0

    types = _imdb_types_for(media_type)
    placeholders = ",".join("?" for _ in types)

    if year is not None:
        rows = conn.execute(
            f"SELECT * FROM imdb_titles "
            f"WHERE norm_title = ? AND start_year = ? AND title_type IN ({placeholders}) "
            f"ORDER BY COALESCE(votes, -1) DESC LIMIT 10",
            (norm_title, year, *types),
        ).fetchall()
        if rows:
            return rows[0], False, len(rows)

        rows = conn.execute(
            f"SELECT * FROM imdb_titles "
            f"WHERE norm_title = ? AND start_year BETWEEN ? AND ? AND title_type IN ({placeholders}) "
            f"ORDER BY ABS(start_year - ?) ASC, COALESCE(votes, -1) DESC LIMIT 10",
            (norm_title, year - 1, year + 1, *types, year),
        ).fetchall()
        if rows:
            return rows[0], False, _count_tied_rows(rows, year)
    elif allow_yearless:
        rows = conn.execute(
            f"SELECT * FROM imdb_titles "
            f"WHERE norm_title = ? AND title_type IN ({placeholders}) "
            f"ORDER BY COALESCE(votes, -1) DESC LIMIT 10",
            (norm_title, *types),
        ).fetchall()
        if rows:
            return rows[0], False, len(rows)

    # Fallback: localized / alternative title in `imdb_akas`
    aka_rows = conn.execute(
        "SELECT DISTINCT title_id FROM imdb_akas WHERE norm_title = ? LIMIT 50",
        (norm_title,),
    ).fetchall()
    if not aka_rows:
        return None, False, 0
    aka_ids = [r["title_id"] for r in aka_rows]
    id_ph = ",".join("?" for _ in aka_ids)
    if year is not None:
        rows = conn.execute(
            f"SELECT * FROM imdb_titles "
            f"WHERE tconst IN ({id_ph}) AND start_year BETWEEN ? AND ? AND title_type IN ({placeholders}) "
            f"ORDER BY ABS(start_year - ?) ASC, COALESCE(votes, -1) DESC LIMIT 10",
            (*aka_ids, year - 1, year + 1, *types, year),
        ).fetchall()
        if rows:
            return rows[0], True, _count_tied_rows(rows, year)
        if not allow_yearless:
            return None, False, 0
    if allow_yearless:
        rows = conn.execute(
            f"SELECT * FROM imdb_titles "
            f"WHERE tconst IN ({id_ph}) AND title_type IN ({placeholders}) "
            f"ORDER BY COALESCE(votes, -1) DESC LIMIT 10",
            (*aka_ids, *types),
        ).fetchall()
        if rows:
            return rows[0], True, len(rows)
    return None, False, 0


def _lookup_imdb_row(
    conn: sqlite3.Connection,
    *,
    imdb_id: Optional[str],
    norm_title: str,
    year: Optional[int],
    media_type: Optional[str],
) -> tuple[Optional[sqlite3.Row], bool]:
    if imdb_id:
        row = _lookup_imdb_by_id(conn, imdb_id)
        if row is not None:
            return row, False
    row, via_aka, _ = _lookup_imdb_by_title(
        conn, norm_title=norm_title, year=year, media_type=media_type,
    )
    return row, via_aka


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
) -> tuple[Optional[sqlite3.Row], int]:
    types = (media_type,) if media_type in ("movie", "show") else ("movie", "show")
    placeholders = ",".join("?" for _ in types)
    if tmdb_id is not None:
        row = conn.execute(
            f"SELECT * FROM tmdb_exports WHERE tmdb_id = ? AND media_type IN ({placeholders}) LIMIT 1",
            (tmdb_id, *types),
        ).fetchone()
        return row, (1 if row is not None else 0)

    if not norm_title:
        return None, 0

    rows = conn.execute(
        f"SELECT * FROM tmdb_exports WHERE norm_title = ? AND media_type IN ({placeholders}) "
        f"ORDER BY COALESCE(popularity, -1) DESC LIMIT 10",
        (norm_title, *types),
    ).fetchall()
    return (rows[0], len(rows)) if rows else (None, 0)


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


def _lookup_tvmaze_by_tvdb_id(conn: sqlite3.Connection, tvdb_id: Optional[int]) -> Optional[sqlite3.Row]:
    if tvdb_id is None:
        return None
    return conn.execute(
        "SELECT * FROM tvmaze_shows WHERE tvdb_id = ? LIMIT 1",
        (tvdb_id,),
    ).fetchone()


def _lookup_tvmaze_row(
    conn: sqlite3.Connection,
    *,
    imdb_id: Optional[str],
    tvdb_id: Optional[int] = None,
    norm_title: str,
    year: Optional[int],
) -> tuple[Optional[sqlite3.Row], int]:
    if imdb_id:
        row = conn.execute("SELECT * FROM tvmaze_shows WHERE imdb_id = ? LIMIT 1", (imdb_id,)).fetchone()
        if row is not None:
            return row, 1
    if tvdb_id is not None:
        row = _lookup_tvmaze_by_tvdb_id(conn, tvdb_id)
        if row is not None:
            return row, 1
    if not norm_title:
        return None, 0
    if year is not None:
        rows = conn.execute(
            "SELECT * FROM tvmaze_shows WHERE norm_title = ? AND premiered_year BETWEEN ? AND ? "
            "ORDER BY ABS(premiered_year - ?) ASC, COALESCE(weight, -1) DESC LIMIT 10",
            (norm_title, year - 1, year + 1, year),
        ).fetchall()
        if rows:
            best_delta = abs(int(rows[0]["premiered_year"]) - year)
            tied = sum(1 for r in rows if r["premiered_year"] is not None and abs(int(r["premiered_year"]) - year) == best_delta)
            return rows[0], tied
    rows = conn.execute(
        "SELECT * FROM tvmaze_shows WHERE norm_title = ? ORDER BY COALESCE(weight, -1) DESC LIMIT 10",
        (norm_title,),
    ).fetchall()
    return (rows[0], len(rows)) if rows else (None, 0)


def _lookup_anime_by_id(
    conn: sqlite3.Connection,
    *,
    mal_id: Optional[int] = None,
    anilist_id: Optional[int] = None,
) -> Optional[sqlite3.Row]:
    if mal_id is not None:
        row = conn.execute(
            "SELECT * FROM anime_entries WHERE mal_id = ? LIMIT 1",
            (mal_id,),
        ).fetchone()
        if row is not None:
            return row
    if anilist_id is not None:
        row = conn.execute(
            "SELECT * FROM anime_entries WHERE anilist_id = ? LIMIT 1",
            (anilist_id,),
        ).fetchone()
        if row is not None:
            return row
    return None


def _lookup_anime_row(
    conn: sqlite3.Connection,
    *,
    norm_title: str,
    year: Optional[int],
    media_type: Optional[str] = None,
) -> tuple[Optional[sqlite3.Row], int]:
    if not norm_title:
        return None, 0

    atypes = _anime_types_for(media_type)
    type_clause = f" AND anime_type IN ({','.join('?' for _ in atypes)})" if atypes else ""
    type_params: tuple = atypes if atypes else ()

    if year is not None:
        # Strict year (+/-1) match: prevents live-action remakes (One Piece 2023,
        # Death Note 2017) from inheriting the 1999/2006 anime's MAL/AniList IDs.
        rows = conn.execute(
            f"SELECT * FROM anime_entries WHERE norm_title = ? AND year BETWEEN ? AND ?{type_clause} "
            f"ORDER BY ABS(year - ?) ASC LIMIT 10",
            (norm_title, year - 1, year + 1, *type_params, year),
        ).fetchall()
        if rows:
            best_delta = abs(int(rows[0]["year"]) - year)
            tied = sum(1 for r in rows if r["year"] is not None and abs(int(r["year"]) - year) == best_delta)
            return rows[0], tied
        try:
            a_type_clause = f" AND a.anime_type IN ({','.join('?' for _ in atypes)})" if atypes else ""
            rows = conn.execute(
                f"SELECT a.* FROM anime_synonyms s "
                f"JOIN anime_entries a ON a.id = s.anime_id "
                f"WHERE s.norm_title = ? AND a.year BETWEEN ? AND ?{a_type_clause} "
                f"ORDER BY ABS(a.year - ?) ASC LIMIT 10",
                (norm_title, year - 1, year + 1, *type_params, year),
            ).fetchall()
            if rows:
                best_delta = abs(int(rows[0]["year"]) - year)
                tied = sum(1 for r in rows if r["year"] is not None and abs(int(r["year"]) - year) == best_delta)
                return rows[0], tied
        except sqlite3.OperationalError:
            return None, 0
        return None, 0

    # No year known: direct anime_entries match only (never generic synonyms).
    rows = conn.execute(
        f"SELECT * FROM anime_entries WHERE norm_title = ?{type_clause} LIMIT 10",
        (norm_title, *type_params),
    ).fetchall()
    return (rows[0], len(rows)) if rows else (None, 0)


def genres_rule_out_anime(*genre_values: Optional[str]) -> bool:
    """True when at least one (TMDb) genre list is known and none of them says
    Animation/Anime: the title is live action, so anime cross-IDs found by
    title would be a false match (e.g. "Dune" 2021 vs "Suna no Wakusei")."""
    known = [g for g in genre_values if isinstance(g, str) and g.strip()]
    if not known:
        return False
    joined = " ".join(known).lower()
    return not any(tok in joined for tok in _ANIME_GENRE_TOKENS)


def compute_title_similarity(
    query_titles: list[Optional[str]],
    candidate_titles: list[Optional[str]],
) -> Optional[float]:
    """Best normalized SequenceMatcher similarity (0.0-1.0) across query and candidate titles."""
    q_norms = list(dict.fromkeys(
        n for t in query_titles if t and (n := normalize_meta_title(t))
    ))
    c_norms = list(dict.fromkeys(
        n for t in candidate_titles if t and (n := normalize_meta_title(t))
    ))
    if not q_norms or not c_norms:
        return None
    best = 0.0
    for q in q_norms:
        for c in c_norms:
            if q == c:
                return 1.0
            ratio = SequenceMatcher(None, q, c).ratio()
            if ratio > best:
                best = ratio
    return round(best, 3)


def compute_confidence(
    *,
    matched: bool,
    match_method: Optional[str],
    year_delta: Optional[int],
    requested_year: Optional[int],
    title_similarity: Optional[float],
    type_matched: Optional[bool],
    candidates_count: Optional[int],
) -> Optional[float]:
    """Deterministic confidence rubric (Plan B1, documented in doc 35).

    - `id` -> 1.0 (capped at 0.4 if `typeMatched` is explicitly False).
    - Title-based -> `0.55 + 0.40 * sim` (default sim=0.85 if unavailable):
      * `title_year` with sim >= 0.95, yearDelta=0, same type -> >= 0.93 (>= 0.9).
      * `aka_year` / `aka` -> -0.05.
      * Each year of delta (`yearDelta`) -> -0.15.
      * Requested year but found year missing -> -0.10.
      * No year in request (`title` / `aka`) -> -0.15.
    - Caps:
      * `typeMatched is False` -> cap at 0.4.
      * `candidatesCount > 1` -> cap at 0.6.
    """
    if not matched or not match_method:
        return None

    if match_method == "id":
        score = 1.0
    else:
        sim = title_similarity if title_similarity is not None else 0.85
        score = 0.55 + 0.40 * sim
        if match_method in ("aka_year", "aka"):
            score -= 0.05
        if requested_year is not None:
            if year_delta is not None:
                score -= 0.15 * year_delta
            else:
                score -= 0.10
        elif match_method in ("title", "aka"):
            score -= 0.15

    if type_matched is False:
        score = min(score, 0.4)
    if candidates_count is not None and candidates_count > 1:
        score = min(score, 0.6)

    return round(max(0.0, min(1.0, score)), 3)


def _lookup_batch_sync(
    items: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[tuple[int, str, int]]]:
    """Execute batch lookup against `meta_local.db`.

    Returns `(results, missing_tmdb_details)` where `missing_tmdb_details` is a
    list of `(result_index, resolved_media_type, tmdb_id)` eligible for B6
    background prefetch.
    """
    conn = open_meta_connection(readonly=True)
    missing_details: list[tuple[int, str, int]] = []
    try:
        out: list[dict[str, Any]] = []
        for idx, item in enumerate(items):
            imdb_id = _norm_imdb_id(item.get("imdbId"))
            tmdb_id = item.get("tmdbId")
            req_tvdb_id = item.get("tvdbId")
            req_mal_id = item.get("malId")
            req_anilist_id = item.get("anilistId")
            media_type = item.get("type")
            title = item.get("title")
            original_title = item.get("originalTitle")
            alt_titles_raw = item.get("altTitles") or []
            alt_titles = [t for t in alt_titles_raw if isinstance(t, str) and t.strip()]
            year = item.get("year")

            norm_title = normalize_meta_title(title)
            norm_orig = normalize_meta_title(original_title)
            norm_alts = [n for t in alt_titles if (n := normalize_meta_title(t))]

            imdb_row: Optional[sqlite3.Row] = None
            tmdb_row: Optional[sqlite3.Row] = None
            detail_row: Optional[sqlite3.Row] = None
            tvmaze_row: Optional[sqlite3.Row] = None
            anime_row: Optional[sqlite3.Row] = None

            matched_by_id = False
            imdb_via_aka = False
            matched_via_alt = False
            matched_with_year = False
            matched_aka_query: Optional[str] = None
            primary_candidates: Optional[int] = None
            found_type: Optional[str] = None

            # ── Step 1: ID resolution order (B2): imdbId -> tmdbId -> tvdbId -> malId -> anilistId ──
            if imdb_id:
                imdb_row = _lookup_imdb_by_id(conn, imdb_id)
                if imdb_row is not None:
                    matched_by_id = True
                    primary_candidates = 1
                    found_type = _media_type_from_imdb_type(imdb_row["title_type"])

            if tmdb_id is not None:
                t_row, _ = _lookup_tmdb_row(conn, tmdb_id=tmdb_id, norm_title="", media_type=media_type)
                d_row = _lookup_tmdb_detail_row(conn, tmdb_id=tmdb_id, imdb_id=None, media_type=media_type)
                if t_row is not None:
                    tmdb_row = t_row
                    if not matched_by_id:
                        matched_by_id = True
                        primary_candidates = 1
                        found_type = t_row["media_type"]
                if d_row is not None:
                    detail_row = d_row
                    if not matched_by_id:
                        matched_by_id = True
                        primary_candidates = 1
                        found_type = d_row["media_type"]

            if not matched_by_id and req_tvdb_id is not None:
                tv_row = _lookup_tvmaze_by_tvdb_id(conn, req_tvdb_id)
                if tv_row is not None:
                    tvmaze_row = tv_row
                    matched_by_id = True
                    primary_candidates = 1
                    found_type = "show"

            if not matched_by_id and (req_mal_id is not None or req_anilist_id is not None):
                an_row = _lookup_anime_by_id(conn, mal_id=req_mal_id, anilist_id=req_anilist_id)
                if an_row is not None:
                    anime_row = an_row
                    matched_by_id = True
                    primary_candidates = 1
                    found_type = _media_type_from_anime_type(an_row["anime_type"])

            # ── Step 2: Title fallback (B2) when no ID matched ──
            # Order: title+year -> originalTitle+year -> altTitles+year -> title -> originalTitle -> altTitles
            title_candidates_with_meta: list[tuple[str, str, bool]] = []
            # tuple: (raw_title, norm, is_alt)
            if title and norm_title:
                title_candidates_with_meta.append((title, norm_title, False))
            if original_title and norm_orig and norm_orig != norm_title:
                title_candidates_with_meta.append((original_title, norm_orig, False))
            seen_norms = {t[1] for t in title_candidates_with_meta}
            for raw_alt, n_alt in zip(alt_titles, norm_alts):
                if n_alt not in seen_norms:
                    seen_norms.add(n_alt)
                    title_candidates_with_meta.append((raw_alt, n_alt, True))

            winning_norm_title = norm_title or norm_orig or (norm_alts[0] if norm_alts else "")

            if not matched_by_id and title_candidates_with_meta:
                # Pass A: with year (if year provided)
                if year is not None:
                    for raw_t, n_t, is_alt in title_candidates_with_meta:
                        row, via_aka, cands = _lookup_imdb_by_title(
                            conn, norm_title=n_t, year=year, media_type=media_type, allow_yearless=False,
                        )
                        if row is not None:
                            imdb_row = row
                            imdb_via_aka = via_aka or is_alt
                            matched_via_alt = is_alt
                            matched_with_year = True
                            matched_aka_query = raw_t if (via_aka or is_alt) else None
                            primary_candidates = cands
                            winning_norm_title = n_t
                            found_type = _media_type_from_imdb_type(row["title_type"])
                            break

                # Pass B: without year (or fallback if year-constrained search found nothing)
                if imdb_row is None:
                    for raw_t, n_t, is_alt in title_candidates_with_meta:
                        row, via_aka, cands = _lookup_imdb_by_title(
                            conn, norm_title=n_t, year=None, media_type=media_type, allow_yearless=True,
                        )
                        if row is not None:
                            imdb_row = row
                            imdb_via_aka = via_aka or is_alt
                            matched_via_alt = is_alt
                            matched_with_year = False
                            matched_aka_query = raw_t if (via_aka or is_alt) else None
                            primary_candidates = cands
                            winning_norm_title = n_t
                            found_type = _media_type_from_imdb_type(row["title_type"])
                            break

            # ── Step 3: Cross-bridge between IMDb, TMDb exports, TMDb details, TVmaze, Anime ──
            # Bridge from TVmaze (tvdbId match) or Anime (malId/anilistId match) to IMDb if imdb_row missing
            if imdb_row is None and tvmaze_row is not None:
                if tvmaze_row["imdb_id"]:
                    imdb_row = _lookup_imdb_by_id(conn, tvmaze_row["imdb_id"])
                if imdb_row is None and tvmaze_row["norm_title"]:
                    imdb_row, _, _ = _lookup_imdb_by_title(
                        conn,
                        norm_title=tvmaze_row["norm_title"],
                        year=tvmaze_row["premiered_year"] or year,
                        media_type="show",
                    )

            if imdb_row is None and anime_row is not None:
                anime_mtype = _media_type_from_anime_type(anime_row["anime_type"]) or media_type
                imdb_row, _, _ = _lookup_imdb_by_title(
                    conn,
                    norm_title=anime_row["norm_title"],
                    year=anime_row["year"] or year,
                    media_type=anime_mtype,
                )

            # Search tmdb_exports using best available normalized title
            tmdb_norm = (
                normalize_meta_title(imdb_row["original_title"] or imdb_row["primary_title"])
                if imdb_row is not None
                else (
                    anime_row["norm_title"]
                    if anime_row is not None
                    else (tvmaze_row["norm_title"] if tvmaze_row is not None else winning_norm_title)
                )
            )

            if tmdb_row is None:
                tmdb_cands = 0
                if tmdb_norm:
                    tmdb_row, tmdb_cands = _lookup_tmdb_row(
                        conn, tmdb_id=None, norm_title=tmdb_norm, media_type=media_type or found_type,
                    )
                if tmdb_row is None and imdb_row is not None:
                    prim_norm = normalize_meta_title(imdb_row["primary_title"])
                    if prim_norm and prim_norm != tmdb_norm:
                        tmdb_row, tmdb_cands = _lookup_tmdb_row(
                            conn, tmdb_id=None, norm_title=prim_norm, media_type=media_type or found_type,
                        )
                if tmdb_row is None and not matched_by_id:
                    for raw_t, n_t, is_alt in title_candidates_with_meta:
                        if n_t == tmdb_norm:
                            continue
                        tr, tc = _lookup_tmdb_row(conn, tmdb_id=None, norm_title=n_t, media_type=media_type)
                        if tr is not None:
                            tmdb_row, tmdb_cands = tr, tc
                            if imdb_row is None and is_alt:
                                matched_via_alt = True
                            break
                if tmdb_row is not None and primary_candidates is None:
                    primary_candidates = tmdb_cands
                    found_type = found_type or tmdb_row["media_type"]

            # Check tmdb_details early so a tmdbId-only lookup can also resolve imdb_id
            if detail_row is None:
                detail_row = _lookup_tmdb_detail_row(
                    conn,
                    tmdb_id=(int(tmdb_row["tmdb_id"]) if tmdb_row is not None else tmdb_id),
                    imdb_id=(imdb_row["tconst"] if imdb_row is not None else (imdb_id if matched_by_id else None)),
                    media_type=media_type or found_type,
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
                    if discovered_imdb:
                        imdb_row = _lookup_imdb_by_id(conn, discovered_imdb)
                    if imdb_row is None and discovered_title:
                        imdb_row, via_aka_disc, _ = _lookup_imdb_by_title(
                            conn,
                            norm_title=discovered_title,
                            year=discovered_year,
                            media_type=media_type or found_type,
                        )
                        if imdb_row is not None and not matched_by_id:
                            imdb_via_aka = imdb_via_aka or via_aka_disc

            # ── Step 4: Assemble fields ──
            sources: dict[str, str] = {}
            res_imdb: Optional[str] = None
            res_tmdb: Optional[int] = None
            res_title: Optional[str] = None
            res_localized_title: Optional[str] = None
            res_year: Optional[int] = None
            res_rating: Optional[float] = None
            res_votes: Optional[int] = None
            is_adult: Optional[bool] = None
            raw_genres: Optional[str] = None

            if imdb_row is not None:
                res_imdb = imdb_row["tconst"]
                sources["imdbId"] = "imdb_local"
                res_title = imdb_row["primary_title"]
                sources["title"] = "imdb_local"
                if found_type is None:
                    found_type = _media_type_from_imdb_type(imdb_row["title_type"])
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
                if found_type is None:
                    found_type = tmdb_row["media_type"]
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
                    tmdb_id=res_tmdb,
                    imdb_id=res_imdb,
                    media_type=media_type or found_type,
                )
            raw_cert_fr: Optional[str] = None
            raw_cert_us: Optional[str] = None
            tmdb_rating: Optional[float] = None
            tmdb_votes: Optional[int] = None
            if detail_row is not None:
                if found_type is None:
                    found_type = detail_row["media_type"]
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
                if detail_row["genres"]:
                    raw_genres = detail_row["genres"]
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
                    raw_cert_fr = detail_row["cert_fr"]
                    sources["certFr"] = "tmdb_detail"
                if detail_row["cert_us"]:
                    raw_cert_us = detail_row["cert_us"]
                    sources["certUs"] = "tmdb_detail"
                if detail_row["adult"]:
                    is_adult = True
                    sources["isAdult"] = "tmdb_detail"
                elif is_adult is None:
                    is_adult = False
                    sources["isAdult"] = "tmdb_detail"

            # Backend v3: TVmaze (for shows, or already matched via tvdbId)
            tvmaze_id: Optional[int] = None
            tvdb_id: Optional[int] = None
            if tvmaze_row is None and (media_type in (None, "show") or found_type == "show"):
                tvmaze_row, tv_cands = _lookup_tvmaze_row(
                    conn,
                    imdb_id=res_imdb,
                    tvdb_id=req_tvdb_id,
                    norm_title=winning_norm_title or tmdb_norm,
                    year=res_year or year,
                )
                if tvmaze_row is not None and primary_candidates is None:
                    primary_candidates = tv_cands
                    found_type = found_type or "show"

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
                if res_year is None and tvmaze_row["premiered_year"] is not None:
                    res_year = int(tvmaze_row["premiered_year"])
                    sources["year"] = "tvmaze"
                if raw_genres is None and tvmaze_row["genres"]:
                    raw_genres = tvmaze_row["genres"]

            # Backend v3: anime-offline-database
            anime_ruled_out = (
                anime_row is None
                and genres_rule_out_anime(detail_row["genres"] if detail_row is not None else None)
            )
            if anime_row is None and not anime_ruled_out:
                anime_row, an_cands = _lookup_anime_row(
                    conn,
                    norm_title=winning_norm_title or tmdb_norm,
                    year=res_year or year,
                    media_type=media_type,
                )
                if anime_row is None and imdb_row is not None:
                    alt_norm = normalize_meta_title(imdb_row["original_title"] or imdb_row["primary_title"])
                    if alt_norm and alt_norm != (winning_norm_title or tmdb_norm):
                        anime_row, an_cands = _lookup_anime_row(
                            conn,
                            norm_title=alt_norm,
                            year=res_year or year,
                            media_type=media_type,
                        )
                if anime_row is not None and primary_candidates is None:
                    primary_candidates = an_cands
                    found_type = found_type or _media_type_from_anime_type(anime_row["anime_type"])

            mal_id = anilist_id = kitsu_id = anidb_id = None
            if anime_row is not None:
                if res_title is None and anime_row["title"]:
                    res_title = anime_row["title"]
                    sources["title"] = "anime_offline"
                if res_year is None and anime_row["year"] is not None:
                    res_year = int(anime_row["year"])
                    sources["year"] = "anime_offline"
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
                # Bridge Japanese anime CJK synonyms -> tmdb_exports.original_title
                if res_tmdb is None and tmdb_id is None:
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
                    cands = ([anime_row["title"]] if anime_row["title"] else []) + anime_syns
                    if cands:
                        tmdb_anime_row = _lookup_tmdb_by_orig_titles(
                            conn, orig_titles=cands, media_type=media_type or found_type,
                        )
                        if tmdb_anime_row is not None:
                            res_tmdb = int(tmdb_anime_row["tmdb_id"])
                            sources["tmdbId"] = "tmdb_export"
                            if found_type is None:
                                found_type = tmdb_anime_row["media_type"]

            matched = any(r is not None for r in (imdb_row, tmdb_row, detail_row, tvmaze_row, anime_row))

            # ── Step 5: Match method & B1 confidence diagnostics ──
            if not matched:
                match_method = None
                year_delta = None
                title_similarity = None
                type_matched = None
                candidates_count = None
                confidence = None
            else:
                if matched_by_id:
                    match_method = "id"
                elif imdb_via_aka or matched_via_alt:
                    match_method = "aka_year" if (year is not None and matched_with_year) or (year is not None and res_year is not None) else "aka"
                elif year is not None:
                    match_method = "title_year"
                else:
                    match_method = "title"

                year_delta = abs(int(year) - int(res_year)) if (year is not None and res_year is not None) else None
                type_matched = (media_type == found_type) if (media_type is not None and found_type is not None) else None
                candidates_count = primary_candidates if primary_candidates is not None else 1

                candidate_titles: list[Optional[str]] = [
                    res_title,
                    res_localized_title,
                    imdb_row["original_title"] if imdb_row is not None else None,
                    tmdb_row["original_title"] if tmdb_row is not None else None,
                    detail_row["title"] if detail_row is not None else None,
                    detail_row["original_title"] if detail_row is not None else None,
                    matched_aka_query,
                ]
                query_titles: list[Optional[str]] = [title, original_title, *alt_titles]
                title_similarity = compute_title_similarity(query_titles, candidate_titles)
                confidence = compute_confidence(
                    matched=matched,
                    match_method=match_method,
                    year_delta=year_delta,
                    requested_year=year,
                    title_similarity=title_similarity,
                    type_matched=type_matched,
                    candidates_count=candidates_count,
                )

            # ── Step 6: B5 normalized certifications & minAge ──
            certs = normalize_certifications(
                raw_cert_fr=raw_cert_fr,
                raw_cert_us=raw_cert_us,
                raw_certification=None,
                is_adult=is_adult,
            )
            if certs["certification"]:
                sources["certification"] = "tmdb_detail"

            # ── Step 7: B6 track missing tmdb_details for background prefetch ──
            resolved_tmdb = res_tmdb if matched else tmdb_id
            if matched and resolved_tmdb is not None and detail_row is None:
                prefetch_type = found_type or media_type or "movie"
                missing_details.append((idx, prefetch_type, int(resolved_tmdb)))

            out.append({
                "index": idx,
                "matched": matched,
                "matchMethod": match_method,
                "confidence": confidence,
                "yearDelta": year_delta,
                "titleSimilarity": title_similarity,
                "typeMatched": type_matched,
                "candidatesCount": candidates_count,
                "imdbId": res_imdb if matched else imdb_id,
                "tmdbId": resolved_tmdb,
                "tvdbId": tvdb_id if matched else req_tvdb_id,
                "tvmazeId": tvmaze_id,
                "malId": mal_id if matched else req_mal_id,
                "anilistId": anilist_id if matched else req_anilist_id,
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
                "certification": certs["certification"],
                "certFr": certs["certFr"],
                "certFrRaw": certs["certFrRaw"],
                "certUs": certs["certUs"],
                "certUsRaw": certs["certUsRaw"],
                "minAge": certs["minAge"],
                "genreList": _split_genres(raw_genres),
                "detailsPending": None,
                "sources": sources,
            })
        return out, missing_details
    finally:
        conn.close()


async def batch_lookup(db: AsyncSession | None, items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Resolve a batch of items against `meta_local.db` (zero plexhub.db locks)."""
    _ = db
    if not items:
        return []
    results, missing_details = await asyncio.to_thread(_lookup_batch_sync, items)
    if missing_details and meta_prefetch_service.is_prefetch_enabled():
        pending = meta_prefetch_service.enqueue_missing_details(
            [(mtype, tid) for _, mtype, tid in missing_details]
        )
        for idx, mtype, tid in missing_details:
            norm_type = "show" if mtype == "show" else "movie"
            if (norm_type, tid) in pending:
                results[idx]["detailsPending"] = True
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
