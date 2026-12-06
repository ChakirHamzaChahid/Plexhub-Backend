"""Dedicated SQLite store (`DATA_DIR/meta_local.db`) for local metadata dumps.

Kept separate from `plexhub.db` so daily IMDb/TMDb bulk imports (millions of
rows) never bloat `plexhub.db`'s WAL or contend with live Xtream/Jellyfin/Plex
writes. Path is resolved from `settings.DATA_DIR` at call time so tests can
monkeypatch `DATA_DIR` cleanly.
"""
from __future__ import annotations

import re
import sqlite3
import unicodedata
from pathlib import Path

from app.config import settings

SOURCES = (
    "imdb_basics",
    "imdb_ratings",
    "imdb_episodes",
    "imdb_akas",
    "tmdb_movies",
    "tmdb_tv",
    "tmdb_details",
    "anime_offline",
    "tvmaze",
)

_NON_ALNUM_RE = re.compile(r"[^a-z0-9]+")


def normalize_meta_title(title: str | None) -> str:
    """Lowercase ASCII-folded alphanumeric normalization for title matching."""
    if not title:
        return ""
    folded = unicodedata.normalize("NFKD", title).encode("ascii", "ignore").decode("ascii")
    return _NON_ALNUM_RE.sub(" ", folded.lower()).strip()


def get_meta_db_path(*, create_dir: bool = True) -> Path:
    data_dir = Path(settings.DATA_DIR)
    if create_dir:
        data_dir.mkdir(parents=True, exist_ok=True)
    return data_dir / "meta_local.db"


def open_meta_connection(*, readonly: bool = False) -> sqlite3.Connection:
    """Open `meta_local.db`.

    - ``readonly=True`` (every API read path): SQLite URI ``mode=ro`` — the
      connection cannot write, no schema setup, no ``INSERT OR IGNORE``. If the
      file does not exist yet (no sync has ever run), an in-memory connection
      carrying the empty schema is returned instead, so readers see empty
      tables and nothing is created on disk.
    - ``readonly=False`` (sync / cache-write paths only): read-write
      connection, schema ensured (idempotent DDL + status seed rows).
    """
    if readonly:
        db_path = get_meta_db_path(create_dir=False)
        if db_path.exists():
            conn = sqlite3.connect(
                f"{db_path.resolve().as_uri()}?mode=ro", uri=True, timeout=30.0,
            )
        else:
            conn = sqlite3.connect(":memory:")
            ensure_schema(conn)
        conn.row_factory = sqlite3.Row
        return conn

    db_path = get_meta_db_path()
    conn = sqlite3.connect(str(db_path), timeout=30.0)
    ensure_schema(conn)
    conn.row_factory = sqlite3.Row
    return conn


def ensure_schema(conn: sqlite3.Connection) -> None:
    """Idempotent DDL + status seed rows. Write/sync paths ONLY (or the
    throwaway in-memory connection of a read on a not-yet-created DB)."""
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS imdb_titles (
            tconst TEXT PRIMARY KEY,
            title_type TEXT NOT NULL,
            primary_title TEXT NOT NULL,
            original_title TEXT,
            norm_title TEXT NOT NULL,
            is_adult INTEGER NOT NULL DEFAULT 0,
            start_year INTEGER,
            rating REAL,
            votes INTEGER
        );
        CREATE INDEX IF NOT EXISTS ix_imdb_norm_year ON imdb_titles (norm_title, start_year);

        CREATE TABLE IF NOT EXISTS imdb_episodes (
            tconst TEXT PRIMARY KEY,
            parent_tconst TEXT NOT NULL,
            season_number INTEGER,
            episode_number INTEGER
        );
        CREATE INDEX IF NOT EXISTS ix_imdb_ep_parent ON imdb_episodes (parent_tconst, season_number, episode_number);

        CREATE TABLE IF NOT EXISTS imdb_akas (
            title_id TEXT NOT NULL,
            norm_title TEXT NOT NULL,
            title TEXT NOT NULL,
            region TEXT,
            language TEXT,
            is_original INTEGER NOT NULL DEFAULT 0
        );
        CREATE INDEX IF NOT EXISTS ix_imdb_akas_norm ON imdb_akas (norm_title);
        CREATE INDEX IF NOT EXISTS ix_imdb_akas_tid ON imdb_akas (title_id);

        CREATE TABLE IF NOT EXISTS tmdb_exports (
            media_type TEXT NOT NULL,
            tmdb_id INTEGER NOT NULL,
            original_title TEXT,
            norm_title TEXT NOT NULL,
            popularity REAL,
            adult INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (media_type, tmdb_id)
        );
        CREATE INDEX IF NOT EXISTS ix_tmdb_norm_title ON tmdb_exports (media_type, norm_title);
        CREATE INDEX IF NOT EXISTS ix_tmdb_orig_title ON tmdb_exports (media_type, original_title);

        CREATE TABLE IF NOT EXISTS meta_source_status (
            source TEXT PRIMARY KEY,
            state TEXT NOT NULL DEFAULT 'idle',
            last_updated_at INTEGER,
            file_date TEXT,
            row_count INTEGER NOT NULL DEFAULT 0,
            error TEXT
        );

        -- Backend v2: TMDb per-title details (FR/US certifications, cross-IDs)
        CREATE TABLE IF NOT EXISTS tmdb_details (
            media_type TEXT NOT NULL,
            tmdb_id INTEGER NOT NULL,
            imdb_id TEXT,
            title TEXT,
            original_title TEXT,
            release_year INTEGER,
            cert_fr TEXT,
            cert_us TEXT,
            genres TEXT,
            overview TEXT,
            poster_path TEXT,
            backdrop_path TEXT,
            vote_average REAL,
            vote_count INTEGER,
            adult INTEGER NOT NULL DEFAULT 0,
            fetched_at INTEGER NOT NULL,
            PRIMARY KEY (media_type, tmdb_id)
        );
        CREATE INDEX IF NOT EXISTS ix_tmdb_details_imdb ON tmdb_details (imdb_id);

        -- Backend v3: anime-offline-database (MAL/AniList/Kitsu/AniDB cross-IDs)
        CREATE TABLE IF NOT EXISTS anime_entries (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            title TEXT NOT NULL,
            norm_title TEXT NOT NULL,
            anime_type TEXT,
            episodes INTEGER,
            year INTEGER,
            mal_id INTEGER,
            anilist_id INTEGER,
            kitsu_id INTEGER,
            anidb_id INTEGER,
            picture TEXT
        );
        CREATE INDEX IF NOT EXISTS ix_anime_norm_year ON anime_entries (norm_title, year);
        CREATE INDEX IF NOT EXISTS ix_anime_mal ON anime_entries (mal_id);
        CREATE INDEX IF NOT EXISTS ix_anime_anilist ON anime_entries (anilist_id);

        CREATE TABLE IF NOT EXISTS anime_synonyms (
            norm_title TEXT NOT NULL,
            anime_id INTEGER NOT NULL
        );
        CREATE INDEX IF NOT EXISTS ix_anime_syn_norm ON anime_synonyms (norm_title);
        CREATE INDEX IF NOT EXISTS ix_anime_syn_id ON anime_synonyms (anime_id);

        -- Backend v3: TVmaze full show index
        CREATE TABLE IF NOT EXISTS tvmaze_shows (
            tvmaze_id INTEGER PRIMARY KEY,
            name TEXT NOT NULL,
            norm_title TEXT NOT NULL,
            premiered_year INTEGER,
            imdb_id TEXT,
            tvdb_id INTEGER,
            rating REAL,
            weight INTEGER,
            genres TEXT,
            updated_at INTEGER NOT NULL
        );
        CREATE INDEX IF NOT EXISTS ix_tvmaze_imdb ON tvmaze_shows (imdb_id);
        CREATE INDEX IF NOT EXISTS ix_tvmaze_tvdb ON tvmaze_shows (tvdb_id);
        CREATE INDEX IF NOT EXISTS ix_tvmaze_norm_year ON tvmaze_shows (norm_title, premiered_year);

        -- Backend v3: cached proxy responses (TVDB, OMDb, Fanart.tv)
        CREATE TABLE IF NOT EXISTS meta_provider_cache (
            provider TEXT NOT NULL,
            cache_key TEXT NOT NULL,
            payload_json TEXT NOT NULL,
            fetched_at INTEGER NOT NULL,
            expires_at INTEGER NOT NULL,
            PRIMARY KEY (provider, cache_key)
        );
        """
    )
    for src in SOURCES:
        conn.execute(
            "INSERT OR IGNORE INTO meta_source_status (source, state, row_count) VALUES (?, 'idle', 0)",
            (src,),
        )
    conn.commit()
