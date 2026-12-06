"""Daily downloader & atomic importer for IMDb datasets and TMDb ID exports.

Sources (Backend v1):
  - IMDb `title.basics.tsv.gz` + `title.ratings.tsv.gz` (`datasets.imdbws.com`)
  - TMDb daily `movie_ids_MM_DD_YYYY.json.gz` + `tv_series_ids_MM_DD_YYYY.json.gz`
    (`files.tmdb.org/p/exports/`)

Uses streaming gzip reads + staging tables + atomic rename so live lookups
never see a partially-imported table and RAM stays bounded (<50 MB).
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import gzip
import json
import logging
from pathlib import Path
from typing import Any, Optional

import httpx

from app.config import settings
from app.services.meta_local_db import (
    ensure_schema,
    normalize_meta_title,
    open_meta_connection,
)
from app.utils.time import now_ms

logger = logging.getLogger("plexhub.meta_sync")

IMDB_BASICS_URL = "https://datasets.imdbws.com/title.basics.tsv.gz"
IMDB_RATINGS_URL = "https://datasets.imdbws.com/title.ratings.tsv.gz"
IMDB_EPISODE_URL = "https://datasets.imdbws.com/title.episode.tsv.gz"
IMDB_AKAS_URL = "https://datasets.imdbws.com/title.akas.tsv.gz"
TMDB_EXPORT_BASE = "https://files.tmdb.org/p/exports"

_ALLOWED_IMDB_TYPES = frozenset({
    "movie",
    "tvMovie",
    "tvSeries",
    "tvMiniSeries",
    "short",
    "video",
    "tvSpecial",
})
_BATCH_SIZE = 10_000
_DOWNLOAD_CHUNK = 1024 * 256


class DownloadTooLargeError(Exception):
    """A dump exceeded its configured byte cap; the partial file is deleted."""


# ── Single-run guard (manual endpoint + scheduled jobs) ──────────────────────
# Every meta sync (v1 dumps, TMDb details, anime, TVmaze) writes meta_local.db;
# they must never overlap. Process-local flag, same model as
# `enrichment_backfill_worker._running`: `try_claim_sync()` never awaits, so a
# check-then-set cannot interleave on the single event loop.
_sync_running: bool = False


def is_sync_running() -> bool:
    return _sync_running


def try_claim_sync() -> bool:
    global _sync_running
    if _sync_running:
        return False
    _sync_running = True
    return True


def release_sync() -> None:
    global _sync_running
    _sync_running = False


async def run_exclusive(job, *, name: str) -> Optional[Any]:
    """Run ``await job()`` under the single-run guard; skip (``None``) if a
    meta sync is already running. Used by the scheduled jobs."""
    if not try_claim_sync():
        logger.info("Meta sync %s skipped: another meta sync is running", name)
        return None
    try:
        return await job()
    finally:
        release_sync()


def safe_error(exc: BaseException) -> str:
    """Error text safe to persist / expose via /api/meta/status: httpx errors
    embed the request URL (and thus `api_key=` query params) in `str(exc)`."""
    if isinstance(exc, httpx.HTTPStatusError):
        return f"HTTP {exc.response.status_code}"
    if isinstance(exc, httpx.HTTPError):
        return type(exc).__name__
    return str(exc)[:300]


def _set_source_status(
    source: str,
    *,
    state: str,
    file_date: Optional[str] = None,
    row_count: Optional[int] = None,
    error: Optional[str] = None,
) -> None:
    conn = open_meta_connection()
    try:
        fields = ["state = ?"]
        params: list[Any] = [state]
        if state == "idle" and error is None:
            fields.append("last_updated_at = ?")
            params.append(now_ms())
        if file_date is not None:
            fields.append("file_date = ?")
            params.append(file_date)
        if row_count is not None:
            fields.append("row_count = ?")
            params.append(row_count)
        fields.append("error = ?")
        params.append(error[:300] if error else None)
        params.append(source)
        conn.execute(
            f"UPDATE meta_source_status SET {', '.join(fields)} WHERE source = ?",
            params,
        )
        conn.commit()
    finally:
        conn.close()


async def aset_source_status(source: str, **kwargs: Any) -> None:
    """Async wrapper: the sqlite3 write runs off the event loop."""
    await asyncio.to_thread(_set_source_status, source, **kwargs)


def get_all_source_statuses() -> list[dict[str, Any]]:
    """Sync (call via `asyncio.to_thread`). Read-only connection."""
    conn = open_meta_connection(readonly=True)
    try:
        rows = conn.execute(
            "SELECT source, state, last_updated_at, file_date, row_count, error "
            "FROM meta_source_status ORDER BY source ASC"
        ).fetchall()
        return [
            {
                "source": r["source"],
                "state": r["state"],
                "lastUpdatedAt": r["last_updated_at"],
                "fileDate": r["file_date"],
                "rowCount": r["row_count"],
                "error": r["error"],
            }
            for r in rows
        ]
    finally:
        conn.close()


def _max_download_bytes() -> int:
    return max(1, settings.META_SYNC_MAX_DOWNLOAD_MB) * 1024 * 1024


async def _download_to_file(
    client: httpx.AsyncClient,
    url: str,
    dest: Path,
    *,
    max_bytes: Optional[int] = None,
) -> Optional[str]:
    """Stream *url* to *dest*, aborting once more than *max_bytes* arrive
    (default `META_SYNC_MAX_DOWNLOAD_MB`). Returns Last-Modified (or None) or
    raises (`DownloadTooLargeError` on overflow; the `.part` file is removed).

    Source URLs are hard-coded module constants (IMDb / TMDb / GitHub), never
    configurable, so redirect targets are not SSRF-vetted here."""
    cap = _max_download_bytes() if max_bytes is None else max_bytes
    await asyncio.to_thread(dest.parent.mkdir, parents=True, exist_ok=True)
    tmp = dest.with_suffix(dest.suffix + ".part")
    try:
        async with client.stream("GET", url) as resp:
            resp.raise_for_status()
            declared = resp.headers.get("Content-Length")
            if declared and declared.isdigit() and int(declared) > cap:
                raise DownloadTooLargeError(
                    f"download exceeds cap ({int(declared)} > {cap} bytes)"
                )
            last_mod = resp.headers.get("Last-Modified")
            received = 0
            fh = await asyncio.to_thread(tmp.open, "wb")
            try:
                async for chunk in resp.aiter_bytes(chunk_size=_DOWNLOAD_CHUNK):
                    received += len(chunk)
                    if received > cap:
                        raise DownloadTooLargeError(f"download exceeds cap ({cap} bytes)")
                    await asyncio.to_thread(fh.write, chunk)
            finally:
                await asyncio.to_thread(fh.close)
        await asyncio.to_thread(tmp.replace, dest)
    except BaseException:
        await asyncio.to_thread(tmp.unlink, missing_ok=True)
        raise
    return last_mod


def import_imdb_basics_file(gz_path: Path, *, include_episodes: bool = False) -> int:
    """Import `title.basics.tsv.gz` into `imdb_titles` via atomic staging swap."""
    conn = open_meta_connection()
    try:
        ensure_schema(conn)
        conn.execute("DROP TABLE IF EXISTS imdb_titles_staging")
        conn.execute(
            """
            CREATE TABLE imdb_titles_staging (
                tconst TEXT PRIMARY KEY,
                title_type TEXT NOT NULL,
                primary_title TEXT NOT NULL,
                original_title TEXT,
                norm_title TEXT NOT NULL,
                is_adult INTEGER NOT NULL DEFAULT 0,
                start_year INTEGER,
                rating REAL,
                votes INTEGER
            )
            """
        )

        # Preserve existing ratings if already present
        ratings_map_exists = conn.execute(
            "SELECT 1 FROM imdb_titles WHERE rating IS NOT NULL LIMIT 1"
        ).fetchone() is not None
        conn.commit()

        batch: list[tuple] = []
        count = 0
        with gzip.open(gz_path, "rt", encoding="utf-8", errors="replace") as fh:
            header = fh.readline()  # skip TSV header
            _ = header
            for line in fh:
                parts = line.rstrip("\r\n").split("\t")
                if len(parts) < 6:
                    continue
                tconst, ttype, primary_title, orig_title, is_adult_raw, start_year_raw = parts[:6]
                if not include_episodes and ttype not in _ALLOWED_IMDB_TYPES:
                    continue
                if not tconst or not primary_title or primary_title == "\\N":
                    continue
                orig = None if orig_title == "\\N" else orig_title
                is_adult = 1 if is_adult_raw == "1" else 0
                try:
                    year = int(start_year_raw) if start_year_raw != "\\N" else None
                except ValueError:
                    year = None
                norm = normalize_meta_title(primary_title) or normalize_meta_title(orig)
                batch.append((tconst, ttype, primary_title, orig, norm, is_adult, year))
                if len(batch) >= _BATCH_SIZE:
                    conn.executemany(
                        "INSERT OR IGNORE INTO imdb_titles_staging "
                        "(tconst, title_type, primary_title, original_title, norm_title, is_adult, start_year) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?)",
                        batch,
                    )
                    # Staging table is invisible to readers: commit per batch
                    # to keep transactions (and the WAL) short.
                    conn.commit()
                    count += len(batch)
                    batch.clear()
        if batch:
            conn.executemany(
                "INSERT OR IGNORE INTO imdb_titles_staging "
                "(tconst, title_type, primary_title, original_title, norm_title, is_adult, start_year) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                batch,
            )
            count += len(batch)

        if ratings_map_exists:
            conn.execute(
                """
                UPDATE imdb_titles_staging
                SET rating = (SELECT r.rating FROM imdb_titles r WHERE r.tconst = imdb_titles_staging.tconst),
                    votes  = (SELECT r.votes  FROM imdb_titles r WHERE r.tconst = imdb_titles_staging.tconst)
                """
            )

        conn.execute("CREATE INDEX IF NOT EXISTS ix_imdb_norm_year ON imdb_titles_staging (norm_title, start_year)")
        conn.execute("DROP TABLE IF EXISTS imdb_titles_old")
        conn.execute("ALTER TABLE imdb_titles RENAME TO imdb_titles_old")
        conn.execute("ALTER TABLE imdb_titles_staging RENAME TO imdb_titles")
        conn.execute("DROP TABLE IF EXISTS imdb_titles_old")
        conn.commit()
        return count
    finally:
        conn.close()


def import_imdb_ratings_file(gz_path: Path) -> int:
    """Import `title.ratings.tsv.gz` into `imdb_titles`."""
    conn = open_meta_connection()
    try:
        ensure_schema(conn)
        conn.execute("DROP TABLE IF EXISTS imdb_ratings_tmp")
        conn.execute(
            "CREATE TEMP TABLE imdb_ratings_tmp (tconst TEXT PRIMARY KEY, rating REAL, votes INTEGER)"
        )
        batch: list[tuple] = []
        count = 0
        with gzip.open(gz_path, "rt", encoding="utf-8", errors="replace") as fh:
            fh.readline()
            for line in fh:
                parts = line.rstrip("\r\n").split("\t")
                if len(parts) < 3:
                    continue
                tconst, avg_raw, votes_raw = parts[:3]
                try:
                    rating = float(avg_raw)
                    votes = int(votes_raw)
                except ValueError:
                    continue
                batch.append((tconst, rating, votes))
                if len(batch) >= _BATCH_SIZE:
                    conn.executemany(
                        "INSERT OR IGNORE INTO imdb_ratings_tmp (tconst, rating, votes) VALUES (?, ?, ?)",
                        batch,
                    )
                    conn.commit()  # TEMP table: per-batch commit
                    count += len(batch)
                    batch.clear()
        if batch:
            conn.executemany(
                "INSERT OR IGNORE INTO imdb_ratings_tmp (tconst, rating, votes) VALUES (?, ?, ?)",
                batch,
            )
            count += len(batch)

        conn.execute(
            """
            UPDATE imdb_titles
            SET rating = (SELECT r.rating FROM imdb_ratings_tmp r WHERE r.tconst = imdb_titles.tconst),
                votes  = (SELECT r.votes  FROM imdb_ratings_tmp r WHERE r.tconst = imdb_titles.tconst)
            WHERE EXISTS (SELECT 1 FROM imdb_ratings_tmp r WHERE r.tconst = imdb_titles.tconst)
            """
        )
        conn.commit()
        return count
    finally:
        conn.close()


def import_tmdb_export_file(gz_path: Path, *, media_type: str) -> int:
    """Import a TMDb daily `*.json.gz` export for `'movie'` or `'show'`."""
    conn = open_meta_connection()
    try:
        ensure_schema(conn)
        conn.execute("DELETE FROM tmdb_exports WHERE media_type = ?", (media_type,))
        batch: list[tuple] = []
        count = 0
        with gzip.open(gz_path, "rt", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except ValueError:
                    continue
                tid = obj.get("id")
                if not isinstance(tid, int):
                    continue
                orig = obj.get("original_title") or obj.get("original_name") or ""
                norm = normalize_meta_title(orig)
                pop = obj.get("popularity")
                popularity = float(pop) if isinstance(pop, (int, float)) else None
                adult = 1 if obj.get("adult") else 0
                batch.append((media_type, tid, orig or None, norm, popularity, adult))
                if len(batch) >= _BATCH_SIZE:
                    conn.executemany(
                        "INSERT OR REPLACE INTO tmdb_exports "
                        "(media_type, tmdb_id, original_title, norm_title, popularity, adult) "
                        "VALUES (?, ?, ?, ?, ?, ?)",
                        batch,
                    )
                    count += len(batch)
                    batch.clear()
        if batch:
            conn.executemany(
                "INSERT OR REPLACE INTO tmdb_exports "
                "(media_type, tmdb_id, original_title, norm_title, popularity, adult) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                batch,
            )
            count += len(batch)
        conn.commit()
        return count
    finally:
        conn.close()


def import_imdb_episodes_file(gz_path: Path) -> int:
    """Import `title.episode.tsv.gz` into `imdb_episodes` via atomic staging swap."""
    conn = open_meta_connection()
    try:
        ensure_schema(conn)
        conn.execute("DROP TABLE IF EXISTS imdb_episodes_staging")
        conn.execute(
            """
            CREATE TABLE imdb_episodes_staging (
                tconst TEXT PRIMARY KEY,
                parent_tconst TEXT NOT NULL,
                season_number INTEGER,
                episode_number INTEGER
            )
            """
        )
        batch: list[tuple] = []
        count = 0
        with gzip.open(gz_path, "rt", encoding="utf-8", errors="replace") as fh:
            fh.readline()
            for line in fh:
                parts = line.rstrip("\r\n").split("\t")
                if len(parts) < 4:
                    continue
                tconst, parent_tconst, season_raw, ep_raw = parts[:4]
                if not tconst or not parent_tconst or parent_tconst == "\\N":
                    continue
                try:
                    season_num = int(season_raw) if season_raw != "\\N" else None
                except ValueError:
                    season_num = None
                try:
                    ep_num = int(ep_raw) if ep_raw != "\\N" else None
                except ValueError:
                    ep_num = None
                batch.append((tconst, parent_tconst, season_num, ep_num))
                if len(batch) >= _BATCH_SIZE:
                    conn.executemany(
                        "INSERT OR IGNORE INTO imdb_episodes_staging "
                        "(tconst, parent_tconst, season_number, episode_number) VALUES (?, ?, ?, ?)",
                        batch,
                    )
                    conn.commit()  # staging table: per-batch commit
                    count += len(batch)
                    batch.clear()
        if batch:
            conn.executemany(
                "INSERT OR IGNORE INTO imdb_episodes_staging "
                "(tconst, parent_tconst, season_number, episode_number) VALUES (?, ?, ?, ?)",
                batch,
            )
            count += len(batch)

        conn.execute(
            "CREATE INDEX IF NOT EXISTS ix_imdb_ep_parent "
            "ON imdb_episodes_staging (parent_tconst, season_number, episode_number)"
        )
        conn.execute("DROP TABLE IF EXISTS imdb_episodes_old")
        conn.execute("ALTER TABLE imdb_episodes RENAME TO imdb_episodes_old")
        conn.execute("ALTER TABLE imdb_episodes_staging RENAME TO imdb_episodes")
        conn.execute("DROP TABLE IF EXISTS imdb_episodes_old")
        conn.commit()
        return count
    finally:
        conn.close()


def import_imdb_akas_file(gz_path: Path, *, regions: Optional[set[str]] = None) -> int:
    """Import `title.akas.tsv.gz` into `imdb_akas` via atomic staging swap."""
    allowed_regions = regions
    if allowed_regions is None:
        raw_cfg = (settings.META_IMDB_AKAS_REGIONS or "").strip()
        if raw_cfg and raw_cfg != "*":
            allowed_regions = {r.strip().upper() for r in raw_cfg.split(",") if r.strip()}

    conn = open_meta_connection()
    try:
        ensure_schema(conn)
        conn.execute("DROP TABLE IF EXISTS imdb_akas_staging")
        conn.execute(
            """
            CREATE TABLE imdb_akas_staging (
                title_id TEXT NOT NULL,
                norm_title TEXT NOT NULL,
                title TEXT NOT NULL,
                region TEXT,
                language TEXT,
                is_original INTEGER NOT NULL DEFAULT 0
            )
            """
        )
        batch: list[tuple] = []
        count = 0
        with gzip.open(gz_path, "rt", encoding="utf-8", errors="replace") as fh:
            fh.readline()
            for line in fh:
                parts = line.rstrip("\r\n").split("\t")
                if len(parts) < 8:
                    continue
                title_id, _ord, title, region_raw, lang_raw, _types, _attrs, is_orig_raw = parts[:8]
                if not title_id or not title or title == "\\N":
                    continue
                region = None if region_raw == "\\N" else region_raw.upper()
                is_orig = 1 if is_orig_raw == "1" else 0
                if allowed_regions is not None and not is_orig and region not in allowed_regions:
                    continue
                norm = normalize_meta_title(title)
                if not norm:
                    continue
                lang = None if lang_raw == "\\N" else lang_raw.lower()
                batch.append((title_id, norm, title, region, lang, is_orig))
                if len(batch) >= _BATCH_SIZE:
                    conn.executemany(
                        "INSERT INTO imdb_akas_staging "
                        "(title_id, norm_title, title, region, language, is_original) "
                        "VALUES (?, ?, ?, ?, ?, ?)",
                        batch,
                    )
                    conn.commit()  # staging table: per-batch commit
                    count += len(batch)
                    batch.clear()
        if batch:
            conn.executemany(
                "INSERT INTO imdb_akas_staging "
                "(title_id, norm_title, title, region, language, is_original) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                batch,
            )
            count += len(batch)

        conn.execute("CREATE INDEX IF NOT EXISTS ix_imdb_akas_norm ON imdb_akas_staging (norm_title)")
        conn.execute("CREATE INDEX IF NOT EXISTS ix_imdb_akas_tid ON imdb_akas_staging (title_id)")
        conn.execute("DROP TABLE IF EXISTS imdb_akas_old")
        conn.execute("ALTER TABLE imdb_akas RENAME TO imdb_akas_old")
        conn.execute("ALTER TABLE imdb_akas_staging RENAME TO imdb_akas")
        conn.execute("DROP TABLE IF EXISTS imdb_akas_old")
        conn.commit()
        return count
    finally:
        conn.close()


async def _sync_tmdb_export(
    client: httpx.AsyncClient,
    *,
    tmp_dir: Path,
    source_key: str,
    prefix: str,
    media_type: str,
) -> None:
    await aset_source_status(source_key, state="updating")
    today = datetime.now(timezone.utc).date()
    downloaded_date: Optional[str] = None
    dest = tmp_dir / f"{source_key}.json.gz"

    last_err: Optional[Exception] = None
    for delta in (0, 1, 2):
        d = today - timedelta(days=delta)
        date_str = d.strftime("%m_%d_%Y")
        url = f"{TMDB_EXPORT_BASE}/{prefix}_{date_str}.json.gz"
        try:
            await _download_to_file(client, url, dest)
            downloaded_date = d.isoformat()
            break
        except Exception as exc:
            last_err = exc
    if downloaded_date is None:
        await aset_source_status(source_key, state="error", error=safe_error(last_err) if last_err else "download failed")
        return

    try:
        count = await asyncio.to_thread(import_tmdb_export_file, dest, media_type=media_type)
        await aset_source_status(source_key, state="idle", file_date=downloaded_date, row_count=count, error=None)
        logger.info("Meta sync %s: imported %d rows (date=%s)", source_key, count, downloaded_date)
    except Exception as exc:
        await aset_source_status(source_key, state="error", error=safe_error(exc))
    finally:
        await asyncio.to_thread(dest.unlink, missing_ok=True)


async def run_full_meta_sync() -> dict[str, Any]:
    """Download & import IMDb basics/ratings and TMDb movie/tv daily exports."""
    if not settings.META_LOCAL_ENABLED:
        return {"status": "disabled"}

    tmp_dir = Path(settings.DATA_DIR) / "meta_tmp"
    await asyncio.to_thread(tmp_dir.mkdir, parents=True, exist_ok=True)
    include_ep = settings.META_IMDB_INCLUDE_EPISODES

    async with httpx.AsyncClient(timeout=httpx.Timeout(connect=15.0, read=120.0, write=15.0, pool=15.0), follow_redirects=True) as client:
        # 1. IMDb basics
        await aset_source_status("imdb_basics", state="updating")
        basics_path = tmp_dir / "title.basics.tsv.gz"
        try:
            await _download_to_file(client, IMDB_BASICS_URL, basics_path)
            b_count = await asyncio.to_thread(import_imdb_basics_file, basics_path, include_episodes=include_ep)
            await aset_source_status(
                "imdb_basics",
                state="idle",
                file_date=datetime.now(timezone.utc).date().isoformat(),
                row_count=b_count,
                error=None,
            )
            logger.info("Meta sync imdb_basics: imported %d rows", b_count)
        except Exception as exc:
            logger.warning("Meta sync imdb_basics failed: %s", safe_error(exc))
            await aset_source_status("imdb_basics", state="error", error=safe_error(exc))
        finally:
            await asyncio.to_thread(basics_path.unlink, missing_ok=True)

        # 2. IMDb ratings
        await aset_source_status("imdb_ratings", state="updating")
        ratings_path = tmp_dir / "title.ratings.tsv.gz"
        try:
            await _download_to_file(client, IMDB_RATINGS_URL, ratings_path)
            r_count = await asyncio.to_thread(import_imdb_ratings_file, ratings_path)
            await aset_source_status(
                "imdb_ratings",
                state="idle",
                file_date=datetime.now(timezone.utc).date().isoformat(),
                row_count=r_count,
                error=None,
            )
            logger.info("Meta sync imdb_ratings: processed %d rows", r_count)
        except Exception as exc:
            logger.warning("Meta sync imdb_ratings failed: %s", safe_error(exc))
            await aset_source_status("imdb_ratings", state="error", error=safe_error(exc))
        finally:
            await asyncio.to_thread(ratings_path.unlink, missing_ok=True)

        # 3. IMDb episodes — opt-in (META_IMDB_INCLUDE_EPISODES): the dump is
        # large and only feeds GET /api/meta/episodes/{imdbId}.
        if include_ep:
            await aset_source_status("imdb_episodes", state="updating")
            episodes_path = tmp_dir / "title.episode.tsv.gz"
            try:
                await _download_to_file(client, IMDB_EPISODE_URL, episodes_path)
                e_count = await asyncio.to_thread(import_imdb_episodes_file, episodes_path)
                await aset_source_status(
                    "imdb_episodes",
                    state="idle",
                    file_date=datetime.now(timezone.utc).date().isoformat(),
                    row_count=e_count,
                    error=None,
                )
                logger.info("Meta sync imdb_episodes: imported %d rows", e_count)
            except Exception as exc:
                logger.warning("Meta sync imdb_episodes failed: %s", safe_error(exc))
                await aset_source_status("imdb_episodes", state="error", error=safe_error(exc))
            finally:
                await asyncio.to_thread(episodes_path.unlink, missing_ok=True)
        else:
            await aset_source_status("imdb_episodes", state="disabled")

        # 4. IMDb akas (localized titles)
        await aset_source_status("imdb_akas", state="updating")
        akas_path = tmp_dir / "title.akas.tsv.gz"
        try:
            await _download_to_file(client, IMDB_AKAS_URL, akas_path)
            a_count = await asyncio.to_thread(import_imdb_akas_file, akas_path)
            await aset_source_status(
                "imdb_akas",
                state="idle",
                file_date=datetime.now(timezone.utc).date().isoformat(),
                row_count=a_count,
                error=None,
            )
            logger.info("Meta sync imdb_akas: imported %d rows", a_count)
        except Exception as exc:
            logger.warning("Meta sync imdb_akas failed: %s", safe_error(exc))
            await aset_source_status("imdb_akas", state="error", error=safe_error(exc))
        finally:
            await asyncio.to_thread(akas_path.unlink, missing_ok=True)

        # 5. TMDb movie & TV exports
        await _sync_tmdb_export(
            client, tmp_dir=tmp_dir, source_key="tmdb_movies", prefix="movie_ids", media_type="movie",
        )
        await _sync_tmdb_export(
            client, tmp_dir=tmp_dir, source_key="tmdb_tv", prefix="tv_series_ids", media_type="show",
        )

    return {"status": "ok", "sources": await asyncio.to_thread(get_all_source_statuses)}
