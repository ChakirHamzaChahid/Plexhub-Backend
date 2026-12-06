"""Backend v2 & v3 sync workers for `meta_local.db`:
  - v2: TMDb per-title details (FR/US certifications, cross-IDs) for library titles
  - v3: anime-offline-database weekly dump (MAL/AniList/Kitsu/AniDB)
  - v3: TVmaze full show index (`api.tvmaze.com/shows?page=N`)
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import json
import logging
from pathlib import Path
import re
from typing import Any, Optional

import httpx
from sqlalchemy import select

from app.config import settings
from app.models.database import JellyfinMediaItem, Media, PlexMediaItem
from app.services.meta_local_db import ensure_schema, normalize_meta_title, open_meta_connection
from app.services.meta_sync_service import _download_to_file, safe_error
from app.services.meta_sync_service import aset_source_status as _aset_status
from app.utils.time import now_ms

logger = logging.getLogger("plexhub.meta_v2_v3")

TMDB_API_BASE = "https://api.themoviedb.org/3"
ANIME_OFFLINE_URL = (
    "https://github.com/manami-project/anime-offline-database/"
    "releases/latest/download/anime-offline-database-minified.json"
)
TVMAZE_SHOWS_URL = "https://api.tvmaze.com/shows"

_MAL_RE = re.compile(r"myanimelist\.net/anime/(\d+)")
_ANILIST_RE = re.compile(r"anilist\.co/anime/(\d+)")
_KITSU_RE = re.compile(r"kitsu\.(?:io|app)/anime/(\d+)")
_ANIDB_RE = re.compile(r"anidb\.net/anime/(\d+)")


_COUNTABLE_TABLES = frozenset({"tmdb_details", "tvmaze_shows"})


def _count_rows(table: str) -> int:
    """Sync row count (call via `asyncio.to_thread`); read-only connection."""
    if table not in _COUNTABLE_TABLES:
        raise ValueError(f"unexpected table {table!r}")
    conn = open_meta_connection(readonly=True)
    try:
        return int(conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])
    finally:
        conn.close()


# ── Backend v2: TMDb library details (FR/US certifications) ──────────────────


def _extract_movie_certs(payload: dict[str, Any]) -> tuple[Optional[str], Optional[str]]:
    cert_fr = None
    cert_us = None
    rd = payload.get("release_dates") or {}
    for entry in rd.get("results") or []:
        if not isinstance(entry, dict):
            continue
        cc = (entry.get("iso_3166_1") or "").upper()
        if cc not in ("FR", "US"):
            continue
        for rel in entry.get("release_dates") or []:
            cert = (rel.get("certification") or "").strip() if isinstance(rel, dict) else ""
            if cert:
                if cc == "FR" and cert_fr is None:
                    cert_fr = cert
                elif cc == "US" and cert_us is None:
                    cert_us = cert
                break
    return cert_fr, cert_us


def _extract_tv_certs(payload: dict[str, Any]) -> tuple[Optional[str], Optional[str]]:
    cert_fr = None
    cert_us = None
    cr = payload.get("content_ratings") or {}
    for entry in cr.get("results") or []:
        if not isinstance(entry, dict):
            continue
        cc = (entry.get("iso_3166_1") or "").upper()
        rating = (entry.get("rating") or "").strip()
        if cc == "FR" and rating and cert_fr is None:
            cert_fr = rating
        elif cc == "US" and rating and cert_us is None:
            cert_us = rating
    return cert_fr, cert_us


def _parse_year(date_str: Optional[str]) -> Optional[int]:
    if not date_str or len(date_str) < 4:
        return None
    try:
        return int(date_str[:4])
    except ValueError:
        return None


def _parse_tmdb_detail_row(media_type: str, tmdb_id: int, payload: dict[str, Any]) -> tuple:
    ext = payload.get("external_ids") or {}
    imdb_id = ext.get("imdb_id") or payload.get("imdb_id")
    if isinstance(imdb_id, str):
        imdb_id = imdb_id.strip().lower() or None
    else:
        imdb_id = None

    if media_type == "movie":
        cert_fr, cert_us = _extract_movie_certs(payload)
        title = payload.get("title") or payload.get("original_title")
        orig = payload.get("original_title")
        year = _parse_year(payload.get("release_date"))
    else:
        cert_fr, cert_us = _extract_tv_certs(payload)
        title = payload.get("name") or payload.get("original_name")
        orig = payload.get("original_name")
        year = _parse_year(payload.get("first_air_date"))

    genres_raw = payload.get("genres") or []
    genres = ", ".join(g["name"] for g in genres_raw if isinstance(g, dict) and g.get("name")) or None

    return (
        media_type,
        tmdb_id,
        imdb_id,
        title,
        orig,
        year,
        cert_fr,
        cert_us,
        genres,
        payload.get("overview") or None,
        payload.get("poster_path") or None,
        payload.get("backdrop_path") or None,
        float(payload["vote_average"]) if isinstance(payload.get("vote_average"), (int, float)) else None,
        int(payload["vote_count"]) if isinstance(payload.get("vote_count"), int) else None,
        1 if payload.get("adult") else 0,
        now_ms(),
    )


async def _collect_missing_library_tmdb_ids(session_factory, *, limit: int) -> list[tuple[str, int]]:
    pairs: set[tuple[str, int]] = set()
    async with session_factory() as db:
        for model in (Media, PlexMediaItem, JellyfinMediaItem):
            rows = (
                await db.execute(
                    select(model.type, model.tmdb_id).where(
                        model.type.in_(("movie", "show")),
                        model.tmdb_id.isnot(None),
                        model.tmdb_id != "",
                    ).distinct()
                )
            ).all()
            for mtype, tid_raw in rows:
                try:
                    tid = int(str(tid_raw).strip())
                    if tid > 0:
                        pairs.add((mtype, tid))
                except ValueError:
                    continue

    if not pairs:
        return []

    ttl_ms = settings.META_TMDB_DETAIL_TTL_DAYS * 86_400_000
    cutoff = now_ms() - ttl_ms

    def _filter_stale() -> list[tuple[str, int]]:
        conn = open_meta_connection(readonly=True)
        try:
            fresh = {
                (r["media_type"], int(r["tmdb_id"]))
                for r in conn.execute(
                    "SELECT media_type, tmdb_id FROM tmdb_details WHERE fetched_at >= ?",
                    (cutoff,),
                ).fetchall()
            }
            return [p for p in sorted(pairs) if p not in fresh][:limit]
        finally:
            conn.close()

    return await asyncio.to_thread(_filter_stale)


async def sync_tmdb_library_details(
    session_factory,
    *,
    batch_size: Optional[int] = None,
) -> dict[str, Any]:
    """Fetch TMDb details (FR/US certifications) for library titles missing from `tmdb_details`."""
    if not settings.META_LOCAL_ENABLED or not settings.TMDB_API_KEY:
        return {"status": "disabled"}

    limit = batch_size or settings.META_TMDB_DETAIL_BATCH_SIZE
    await _aset_status("tmdb_details", state="updating")
    try:
        targets = await _collect_missing_library_tmdb_ids(session_factory, limit=limit)
        if not targets:
            total = await asyncio.to_thread(_count_rows, "tmdb_details")
            await _aset_status(
                "tmdb_details",
                state="idle",
                file_date=datetime.now(timezone.utc).date().isoformat(),
                row_count=total,
                error=None,
            )
            return {"status": "ok", "fetched": 0, "total": total}

        fetched_rows: list[tuple] = []
        async with httpx.AsyncClient(timeout=15.0, follow_redirects=True) as client:
            for mtype, tid in targets:
                ep = "movie" if mtype == "movie" else "tv"
                append = "release_dates,external_ids" if mtype == "movie" else "content_ratings,external_ids"
                try:
                    resp = await client.get(
                        f"{TMDB_API_BASE}/{ep}/{tid}",
                        params={
                            "api_key": settings.TMDB_API_KEY,
                            "language": settings.TMDB_LANGUAGE or "fr-FR",
                            "append_to_response": append,
                        },
                    )
                    if resp.status_code == 404:
                        continue
                    if resp.status_code == 429:
                        await asyncio.sleep(2.0)
                        continue
                    resp.raise_for_status()
                    data = resp.json()
                    if isinstance(data, dict):
                        fetched_rows.append(_parse_tmdb_detail_row(mtype, tid, data))
                except Exception:
                    continue

        def _save_rows() -> int:
            conn = open_meta_connection()
            try:
                ensure_schema(conn)
                if fetched_rows:
                    conn.executemany(
                        """
                        INSERT OR REPLACE INTO tmdb_details (
                            media_type, tmdb_id, imdb_id, title, original_title, release_year,
                            cert_fr, cert_us, genres, overview, poster_path, backdrop_path,
                            vote_average, vote_count, adult, fetched_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        fetched_rows,
                    )
                    conn.commit()
                return conn.execute("SELECT COUNT(*) FROM tmdb_details").fetchone()[0]
            finally:
                conn.close()

        total = await asyncio.to_thread(_save_rows)
        await _aset_status(
            "tmdb_details",
            state="idle",
            file_date=datetime.now(timezone.utc).date().isoformat(),
            row_count=total,
            error=None,
        )
        logger.info("Meta v2 tmdb_details: fetched=%d total=%d", len(fetched_rows), total)
        return {"status": "ok", "fetched": len(fetched_rows), "total": total}
    except Exception as exc:
        await _aset_status("tmdb_details", state="error", error=safe_error(exc))
        return {"status": "error", "error": safe_error(exc)}


# ── Backend v3: anime-offline-database ───────────────────────────────────────


def _extract_anime_ids(sources: list[Any]) -> tuple[Optional[int], Optional[int], Optional[int], Optional[int]]:
    mal_id = anilist_id = kitsu_id = anidb_id = None
    for url in sources:
        if not isinstance(url, str):
            continue
        if mal_id is None and (m := _MAL_RE.search(url)):
            mal_id = int(m.group(1))
        elif anilist_id is None and (m := _ANILIST_RE.search(url)):
            anilist_id = int(m.group(1))
        elif kitsu_id is None and (m := _KITSU_RE.search(url)):
            kitsu_id = int(m.group(1))
        elif anidb_id is None and (m := _ANIDB_RE.search(url)):
            anidb_id = int(m.group(1))
    return mal_id, anilist_id, kitsu_id, anidb_id


def _anime_max_bytes() -> int:
    return max(1, settings.META_ANIME_MAX_JSON_MB) * 1024 * 1024


def import_anime_offline_file(json_path: Path) -> int:
    """Import `anime-offline-database-minified.json` into `anime_entries`.

    Sync (run via `asyncio.to_thread`). The whole JSON is parsed in memory, so
    its size is bounded by `META_ANIME_MAX_JSON_MB` before reading."""
    size = json_path.stat().st_size
    if size > _anime_max_bytes():
        raise ValueError(f"anime JSON too large ({size} > {_anime_max_bytes()} bytes)")
    with json_path.open("r", encoding="utf-8") as fh:
        payload = json.load(fh)
    entries = payload.get("data") if isinstance(payload, dict) else []
    if not isinstance(entries, list):
        return 0

    rows: list[tuple] = []
    syn_rows: list[tuple] = []
    next_id = 1
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        title = (entry.get("title") or "").strip()
        if not title:
            continue
        norm = normalize_meta_title(title)
        if not norm:
            continue
        season = entry.get("animeSeason") or {}
        year = season.get("year") if isinstance(season, dict) and isinstance(season.get("year"), int) else None
        mal_id, anilist_id, kitsu_id, anidb_id = _extract_anime_ids(entry.get("sources") or [])
        rows.append((
            next_id,
            title,
            norm,
            entry.get("type"),
            entry.get("episodes") if isinstance(entry.get("episodes"), int) else None,
            year,
            mal_id,
            anilist_id,
            kitsu_id,
            anidb_id,
            entry.get("picture"),
        ))
        seen_syns = {norm}
        for syn in entry.get("synonyms") or []:
            if isinstance(syn, str):
                raw_syn = syn.strip()
                if not raw_syn:
                    continue
                sn = normalize_meta_title(raw_syn)
                # Keep non-ASCII/CJK synonyms raw (e.g. 'ワンピース', '進撃の巨人') so
                # lookup can bridge anime_entries -> tmdb_exports(original_title).
                key = sn if sn else raw_syn
                if key not in seen_syns:
                    seen_syns.add(key)
                    syn_rows.append((key, next_id))
        next_id += 1

    conn = open_meta_connection()
    try:
        ensure_schema(conn)
        conn.execute("DELETE FROM anime_synonyms")
        conn.execute("DELETE FROM anime_entries")
        conn.executemany(
            """
            INSERT INTO anime_entries (
                id, title, norm_title, anime_type, episodes, year,
                mal_id, anilist_id, kitsu_id, anidb_id, picture
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            rows,
        )
        if syn_rows:
            conn.executemany(
                "INSERT INTO anime_synonyms (norm_title, anime_id) VALUES (?, ?)",
                syn_rows,
            )
        conn.commit()
        return len(rows)
    finally:
        conn.close()


async def sync_anime_offline() -> dict[str, Any]:
    if not settings.META_LOCAL_ENABLED:
        return {"status": "disabled"}

    await _aset_status("anime_offline", state="updating")
    tmp_path = Path(settings.DATA_DIR) / "meta_tmp" / "anime-offline-database.json"
    try:
        async with httpx.AsyncClient(timeout=120.0, follow_redirects=True) as client:
            await _download_to_file(
                client, ANIME_OFFLINE_URL, tmp_path, max_bytes=_anime_max_bytes(),
            )
        count = await asyncio.to_thread(import_anime_offline_file, tmp_path)
        await _aset_status(
            "anime_offline",
            state="idle",
            file_date=datetime.now(timezone.utc).date().isoformat(),
            row_count=count,
            error=None,
        )
        logger.info("Meta v3 anime_offline: imported %d entries", count)
        return {"status": "ok", "count": count}
    except Exception as exc:
        logger.warning("Meta v3 anime_offline failed: %s", safe_error(exc))
        await _aset_status("anime_offline", state="error", error=safe_error(exc))
        return {"status": "error", "error": safe_error(exc)}
    finally:
        await asyncio.to_thread(tmp_path.unlink, missing_ok=True)


# ── Backend v3: TVmaze full index ────────────────────────────────────────────


def upsert_tvmaze_shows(shows: list[dict[str, Any]]) -> int:
    rows: list[tuple] = []
    ts = now_ms()
    for s in shows:
        if not isinstance(s, dict):
            continue
        tid = s.get("id")
        name = (s.get("name") or "").strip()
        if not isinstance(tid, int) or not name:
            continue
        externals = s.get("externals") or {}
        imdb_raw = externals.get("imdb") if isinstance(externals, dict) else None
        imdb_id = imdb_raw.strip().lower() if isinstance(imdb_raw, str) and imdb_raw.strip() else None
        tvdb_raw = externals.get("thetvdb") if isinstance(externals, dict) else None
        tvdb_id = int(tvdb_raw) if isinstance(tvdb_raw, int) else None
        rating_obj = s.get("rating") or {}
        rating = (
            float(rating_obj["average"])
            if isinstance(rating_obj, dict) and isinstance(rating_obj.get("average"), (int, float))
            else None
        )
        genres_raw = s.get("genres") or []
        genres = ", ".join(str(g) for g in genres_raw if g) or None
        rows.append((
            tid,
            name,
            normalize_meta_title(name),
            _parse_year(s.get("premiered")),
            imdb_id,
            tvdb_id,
            rating,
            int(s["weight"]) if isinstance(s.get("weight"), int) else None,
            genres,
            ts,
        ))

    if not rows:
        return 0
    conn = open_meta_connection()
    try:
        ensure_schema(conn)
        conn.executemany(
            """
            INSERT OR REPLACE INTO tvmaze_shows (
                tvmaze_id, name, norm_title, premiered_year,
                imdb_id, tvdb_id, rating, weight, genres, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            rows,
        )
        conn.commit()
        return len(rows)
    finally:
        conn.close()


async def sync_tvmaze_index(*, max_pages: Optional[int] = None) -> dict[str, Any]:
    if not settings.META_LOCAL_ENABLED:
        return {"status": "disabled"}

    limit_pages = max_pages or settings.META_TVMAZE_MAX_PAGES
    await _aset_status("tvmaze", state="updating")
    imported = 0
    try:
        async with httpx.AsyncClient(timeout=30.0, follow_redirects=True) as client:
            for page in range(limit_pages):
                resp = await client.get(TVMAZE_SHOWS_URL, params={"page": page})
                if resp.status_code == 404:
                    break
                if resp.status_code == 429:
                    await asyncio.sleep(2.0)
                    resp = await client.get(TVMAZE_SHOWS_URL, params={"page": page})
                resp.raise_for_status()
                shows = resp.json()
                if not isinstance(shows, list) or not shows:
                    break
                imported += await asyncio.to_thread(upsert_tvmaze_shows, shows)

        total = await asyncio.to_thread(_count_rows, "tvmaze_shows")
        await _aset_status(
            "tvmaze",
            state="idle",
            file_date=datetime.now(timezone.utc).date().isoformat(),
            row_count=total,
            error=None,
        )
        logger.info("Meta v3 tvmaze: imported=%d total=%d", imported, total)
        return {"status": "ok", "imported": imported, "total": total}
    except Exception as exc:
        logger.warning("Meta v3 tvmaze failed: %s", safe_error(exc))
        await _aset_status("tvmaze", state="error", error=safe_error(exc))
        return {"status": "error", "error": safe_error(exc)}
