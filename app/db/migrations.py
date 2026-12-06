"""
Database migrations for PlexHub Backend.
"""
import logging
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from app.utils.crypto_fields import get_xtream_fernet, looks_encrypted

# NOT `getLogger(__name__)`: that is "app.db.migrations", OUTSIDE the
# "plexhub" hierarchy, so it inherits the root logger's WARNING level
# (main.py pins third-party noise to WARNING) and EVERY migration INFO line
# is discarded. A boot stuck inside `run_migrations()` then shows nothing at
# all after uvicorn's "Waiting for application startup" — which is exactly
# what turned a 14-minute production outage into a blind hunt on
# 2026-09-20. Stay under "plexhub" so these lines actually reach the logs.
logger = logging.getLogger("plexhub.db.migrations")


async def run_migrations(engine: AsyncEngine) -> None:
    """
    Run all database migrations in order.

    Args:
        engine: SQLAlchemy async engine
    """
    logger.info("Running database migrations...")

    await _migration_001_add_xtream_categories(engine)
    await _migration_002_add_category_filter_mode(engine)
    await _migration_003_add_media_category_visibility(engine)
    await _migration_004_add_enrichment_existing_ids(engine)
    await _migration_005_add_media_cast(engine)
    await _migration_006_create_live_tables(engine)
    await _migration_007_add_stream_validation_index(engine)

    # 008 runs on its own dedicated connection/transaction (not the shared
    # `engine` helper used by every other migration here) because it needs
    # sqlite-vec loaded on that specific connection to create the vec0
    # virtual table — see _migration_008_ai_embeddings' docstring (CR-C10).
    async with engine.begin() as conn:
        await _migration_008_ai_embeddings(conn)

    await _migration_009_create_tv_auth_sessions(engine)
    await _migration_010_scrape_cache(engine)
    await _migration_011_create_subtitle_cache(engine)
    await _migration_012_create_media_blurb(engine)
    await _migration_013_add_media_is_adult(engine)
    await _migration_014_add_nfo_metadata(engine)
    await _migration_015_add_missing_media_indexes(engine)
    await _migration_016_encrypt_xtream_passwords(engine)
    await _migration_017_create_media_group_snapshot(engine)
    await _migration_018_create_download_tables(engine)
    await _migration_019_create_plex_tables(engine)
    await _migration_020_add_media_file_size(engine)
    await _migration_021_add_plex_media_item_genres(engine)
    await _migration_022_create_omdb_scrape_cache(engine)
    await _migration_023_analyze(engine)
    await _migration_024_add_media_youtube_trailer(engine)
    await _migration_025_add_account_outage_tracking(engine)
    await _migration_026_add_media_match_lock(engine)
    await _migration_027_create_scrape_review(engine)
    await _migration_028_epg_dedup_unique_index(engine)
    await _migration_029_scrape_cache(engine)
    await _migration_030_api_key_scopes(engine)
    await _migration_031_metadata_edits(engine)
    await _migration_032_media_scrape_fields(engine)
    await _migration_033_media_fts5(engine)
    await _migration_034_retention_indexes(engine)
    await _migration_035_create_jellyfin_tables(engine)

    logger.info("All migrations completed successfully")


async def _column_exists(conn, table: str, column: str) -> bool:
    """Return True if ``column`` is already present on ``table`` (SQLite).

    CR-C05: ``Base.metadata.create_all`` (db/database.py:92) creates every
    ORM-declared column on a FRESH database *before* ``run_migrations()``
    runs, so a plain ``ALTER TABLE ... ADD COLUMN`` for that same column
    always raised "duplicate column name" there — caught by the per-column
    try/except, but logged as a WARNING on every cold start, masking real
    migration failures. Probing via ``PRAGMA table_info`` first turns the
    fresh-DB case into a silent no-op while an upgraded DB (column genuinely
    missing) still gets the ADD COLUMN. The try/except around the ADD
    COLUMN itself is kept as a safety net for a race with another process
    (``init_db()`` runs in every worker, cf. CLAUDE.md piège 7).
    """
    rows = (await conn.execute(text(f'PRAGMA table_info("{table}")'))).fetchall()
    return any(row[1] == column for row in rows)


async def _migration_001_add_xtream_categories(engine: AsyncEngine) -> None:
    """Create xtream_categories table."""
    logger.info("Migration 001: Creating xtream_categories table")

    async with engine.begin() as conn:
        try:
            await conn.execute(text("""
                CREATE TABLE IF NOT EXISTS xtream_categories (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    account_id TEXT NOT NULL,
                    category_id TEXT NOT NULL,
                    category_type TEXT NOT NULL,
                    category_name TEXT NOT NULL,
                    is_allowed INTEGER NOT NULL DEFAULT 1,
                    last_fetched_at INTEGER NOT NULL,
                    UNIQUE(account_id, category_id, category_type)
                )
            """))

            await conn.execute(text("""
                CREATE INDEX IF NOT EXISTS ix_xtream_categories_account
                ON xtream_categories(account_id)
            """))

            await conn.execute(text("""
                CREATE INDEX IF NOT EXISTS ix_xtream_categories_type
                ON xtream_categories(category_type)
            """))

            logger.info("Migration 001: xtream_categories table created")
        except Exception as e:
            logger.warning(f"Migration 001: Table may already exist: {e}")


async def _migration_002_add_category_filter_mode(engine: AsyncEngine) -> None:
    """Add category_filter_mode to xtream_accounts table."""
    logger.info("Migration 002: Adding category_filter_mode to xtream_accounts")

    async with engine.begin() as conn:
        if await _column_exists(conn, "xtream_accounts", "category_filter_mode"):
            logger.debug("Migration 002: category_filter_mode already present, skipping ADD COLUMN")
            return
        try:
            await conn.execute(text("""
                ALTER TABLE xtream_accounts
                ADD COLUMN category_filter_mode TEXT NOT NULL DEFAULT 'all'
            """))
            logger.info("Migration 002: category_filter_mode column added")
        except Exception as e:
            logger.warning(f"Migration 002: Column may already exist: {e}")


async def _migration_003_add_media_category_visibility(engine: AsyncEngine) -> None:
    """Add is_in_allowed_categories to media table."""
    logger.info("Migration 003: Adding is_in_allowed_categories to media")

    async with engine.begin() as conn:
        if await _column_exists(conn, "media", "is_in_allowed_categories"):
            logger.debug("Migration 003: is_in_allowed_categories already present, skipping ADD COLUMN")
        else:
            try:
                await conn.execute(text("""
                    ALTER TABLE media
                    ADD COLUMN is_in_allowed_categories INTEGER NOT NULL DEFAULT 1
                """))
                logger.info("Migration 003: is_in_allowed_categories column added")
            except Exception as e:
                logger.warning(f"Migration 003: Column may already exist: {e}")

        # CREATE INDEX IF NOT EXISTS is already a silent no-op on a fresh DB
        # (create_all built it too, cf. Media.__table_args__) — safe to run
        # unconditionally regardless of which branch above was taken.
        await conn.execute(text("""
            CREATE INDEX IF NOT EXISTS ix_media_category_visible
            ON media(is_in_allowed_categories)
        """))


async def _migration_004_add_enrichment_existing_ids(engine: AsyncEngine) -> None:
    """Add existing_tmdb_id and existing_imdb_id to enrichment_queue table."""
    logger.info("Migration 004: Adding existing ID columns to enrichment_queue")

    async with engine.begin() as conn:
        if await _column_exists(conn, "enrichment_queue", "existing_tmdb_id"):
            logger.debug("Migration 004: existing_tmdb_id already present, skipping ADD COLUMN")
        else:
            try:
                await conn.execute(text("""
                    ALTER TABLE enrichment_queue
                    ADD COLUMN existing_tmdb_id TEXT
                """))
                logger.info("Migration 004: existing_tmdb_id column added")
            except Exception as e:
                logger.warning(f"Migration 004: existing_tmdb_id may already exist: {e}")

        if await _column_exists(conn, "enrichment_queue", "existing_imdb_id"):
            logger.debug("Migration 004: existing_imdb_id already present, skipping ADD COLUMN")
        else:
            try:
                await conn.execute(text("""
                    ALTER TABLE enrichment_queue
                    ADD COLUMN existing_imdb_id TEXT
                """))
                logger.info("Migration 004: existing_imdb_id column added")
            except Exception as e:
                logger.warning(f"Migration 004: existing_imdb_id may already exist: {e}")


async def _migration_005_add_media_cast(engine: AsyncEngine) -> None:
    """Add cast column to media table."""
    logger.info("Migration 005: Adding cast to media")

    async with engine.begin() as conn:
        if await _column_exists(conn, "media", "cast"):
            logger.debug("Migration 005: cast already present, skipping ADD COLUMN")
            return
        try:
            await conn.execute(text("""
                ALTER TABLE media
                ADD COLUMN "cast" TEXT
            """))
            logger.info("Migration 005: cast column added")
        except Exception as e:
            logger.warning(f"Migration 005: Column may already exist: {e}")


async def _migration_006_create_live_tables(engine: AsyncEngine) -> None:
    """Create live_channels and epg_entries tables for Live IPTV support."""
    logger.info("Migration 006: Creating live_channels and epg_entries tables")

    async with engine.begin() as conn:
        # --- live_channels ---
        try:
            await conn.execute(text("""
                CREATE TABLE IF NOT EXISTS live_channels (
                    stream_id INTEGER NOT NULL,
                    server_id TEXT NOT NULL,
                    name TEXT NOT NULL,
                    name_sortable TEXT NOT NULL DEFAULT '',
                    stream_icon TEXT,
                    epg_channel_id TEXT,
                    category_id TEXT,
                    container_extension TEXT DEFAULT 'ts',
                    custom_sid TEXT,
                    tv_archive INTEGER NOT NULL DEFAULT 0,
                    tv_archive_duration INTEGER NOT NULL DEFAULT 0,
                    is_adult INTEGER NOT NULL DEFAULT 0,
                    is_active INTEGER NOT NULL DEFAULT 1,
                    is_in_allowed_categories INTEGER NOT NULL DEFAULT 1,
                    added_at INTEGER NOT NULL DEFAULT 0,
                    updated_at INTEGER NOT NULL DEFAULT 0,
                    dto_hash TEXT,
                    PRIMARY KEY (stream_id, server_id)
                )
            """))

            for idx_sql in [
                "CREATE INDEX IF NOT EXISTS ix_live_channels_server ON live_channels(server_id)",
                "CREATE INDEX IF NOT EXISTS ix_live_channels_category ON live_channels(category_id)",
                "CREATE INDEX IF NOT EXISTS ix_live_channels_epg ON live_channels(epg_channel_id)",
                "CREATE INDEX IF NOT EXISTS ix_live_channels_name ON live_channels(name_sortable)",
                "CREATE INDEX IF NOT EXISTS ix_live_channels_visible ON live_channels(is_in_allowed_categories)",
            ]:
                await conn.execute(text(idx_sql))

            logger.info("Migration 006: live_channels table created")
        except Exception as e:
            logger.warning(f"Migration 006: live_channels may already exist: {e}")

        # --- epg_entries ---
        try:
            await conn.execute(text("""
                CREATE TABLE IF NOT EXISTS epg_entries (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    server_id TEXT NOT NULL,
                    epg_channel_id TEXT NOT NULL,
                    stream_id INTEGER,
                    title TEXT NOT NULL,
                    description TEXT,
                    start_time INTEGER NOT NULL,
                    end_time INTEGER NOT NULL,
                    lang TEXT,
                    fetched_at INTEGER NOT NULL DEFAULT 0
                )
            """))

            for idx_sql in [
                "CREATE INDEX IF NOT EXISTS ix_epg_channel ON epg_entries(epg_channel_id)",
                "CREATE INDEX IF NOT EXISTS ix_epg_server ON epg_entries(server_id)",
                "CREATE INDEX IF NOT EXISTS ix_epg_time ON epg_entries(start_time, end_time)",
                "CREATE INDEX IF NOT EXISTS ix_epg_stream ON epg_entries(stream_id)",
            ]:
                await conn.execute(text(idx_sql))

            logger.info("Migration 006: epg_entries table created")
        except Exception as e:
            logger.warning(f"Migration 006: epg_entries may already exist: {e}")


async def _migration_007_add_stream_validation_index(engine: AsyncEngine) -> None:
    """Add compound index for pipeline stream validation query performance."""
    logger.info("Migration 007: Adding stream validation index")

    async with engine.begin() as conn:
        try:
            await conn.execute(text("""
                CREATE INDEX IF NOT EXISTS ix_media_stream_validation
                ON media(server_id, type, is_in_allowed_categories, last_stream_check)
            """))
            logger.info("Migration 007: stream validation index created")
        except Exception as e:
            logger.warning(f"Migration 007: Index may already exist: {e}")


async def _migration_008_ai_embeddings(conn) -> None:
    """Create ai_embeddings (sqlite-vec virtual table) and ai_tmdb_cache.

    CR-C10: defined here (between 007 and 009) to match its position in the
    numeric chain for readability. It still takes a raw ``conn`` (not an
    ``AsyncEngine``) and is still invoked from ``run_migrations()`` on its
    own dedicated connection/transaction (see the ``async with engine.begin()
    as conn: await _migration_008_ai_embeddings(conn)`` block just above
    ``_migration_009``'s call) — moving the *definition* doesn't touch the
    *execution* order, since Python resolves the name at call time and every
    function in this module is already defined before ``run_migrations()``
    ever runs. Kept on its own connection (rather than folded into the
    ``engine`` migrations list) because it depends on sqlite-vec being loaded
    on that connection (``register_sqlite_vec_listener``, db/database.py) and
    is reused as-is by isolated test fixtures that only need the vec0 tables.
    Idempotent: every DDL uses IF NOT EXISTS.
    """
    logger.info("Migration 008: Creating AI embeddings tables")
    from app.db.database import _VEC_LOADED

    statements: list[str] = []
    if _VEC_LOADED.get("ok"):
        statements.append(
            """
            CREATE VIRTUAL TABLE IF NOT EXISTS ai_embeddings USING vec0(
                tmdb_id INTEGER PRIMARY KEY,
                embedding FLOAT[384]
            )
            """
        )
    else:
        logger.warning(
            "Migration 008: sqlite-vec not loaded (%s) — skipping virtual table ai_embeddings",
            _VEC_LOADED.get("error") or "unavailable",
        )

    statements.extend([
        """
        CREATE TABLE IF NOT EXISTS ai_tmdb_cache (
            tmdb_id INTEGER PRIMARY KEY,
            imdb_id TEXT,
            media_type TEXT NOT NULL CHECK(media_type IN ('movie','tv')),
            title TEXT,
            overview TEXT,
            genres TEXT,
            fetched_at INTEGER NOT NULL,
            embedded_at INTEGER
        )
        """,
        "CREATE INDEX IF NOT EXISTS ix_ai_tmdb_cache_imdb_id ON ai_tmdb_cache(imdb_id)",
        "CREATE INDEX IF NOT EXISTS ix_ai_tmdb_cache_embedded_at ON ai_tmdb_cache(embedded_at)",
    ])

    for stmt in statements:
        await conn.execute(text(stmt))

    logger.info("Migration 008: AI embeddings tables created")


async def _migration_009_create_tv_auth_sessions(engine: AsyncEngine) -> None:
    """Create tv_auth_sessions table for device-flow TV pairing (Mission 18).

    Sessions are short-lived (TTL 15 min), single-use, and the sensitive
    payload is encrypted at rest (Fernet). Idempotent: IF NOT EXISTS everywhere.
    """
    logger.info("Migration 009: Creating tv_auth_sessions table")

    async with engine.begin() as conn:
        try:
            await conn.execute(text("""
                CREATE TABLE IF NOT EXISTS tv_auth_sessions (
                    id TEXT PRIMARY KEY,
                    device_code TEXT NOT NULL,
                    user_code TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'pending',
                    payload_encrypted TEXT,
                    payload_delivered INTEGER NOT NULL DEFAULT 0,
                    device_name TEXT,
                    created_at INTEGER NOT NULL,
                    expires_at INTEGER NOT NULL,
                    approved_at INTEGER,
                    completed_at INTEGER
                )
            """))

            for idx_sql in [
                "CREATE UNIQUE INDEX IF NOT EXISTS uix_tv_auth_device_code ON tv_auth_sessions(device_code)",
                "CREATE UNIQUE INDEX IF NOT EXISTS uix_tv_auth_user_code ON tv_auth_sessions(user_code)",
                "CREATE INDEX IF NOT EXISTS ix_tv_auth_expires ON tv_auth_sessions(expires_at)",
                "CREATE INDEX IF NOT EXISTS ix_tv_auth_status ON tv_auth_sessions(status)",
            ]:
                await conn.execute(text(idx_sql))

            logger.info("Migration 009: tv_auth_sessions table created")
        except Exception as e:
            logger.warning(f"Migration 009: Table may already exist: {e}")


async def _migration_010_scrape_cache(engine: AsyncEngine) -> None:
    """Persistent TMDB scrape cache + existing_summary on enrichment_queue.

    The scrape cache lets enrichment reuse a previous TMDB resolution for the
    same (media_type, normalized title, year) — across accounts AND restarts —
    so we never re-query TMDB for the same film/series. existing_summary carries
    the Xtream plot into the matcher for the summary-based tie-break.
    """
    logger.info("Migration 010: scrape cache + enrichment summary")

    # Separate transactions so a guarded ADD COLUMN failure (column already
    # present on a fresh DB created via create_all) can't abort the CREATE TABLE.
    async with engine.begin() as conn:
        if await _column_exists(conn, "enrichment_queue", "existing_summary"):
            logger.debug("Migration 010: existing_summary already present, skipping ADD COLUMN")
        else:
            try:
                await conn.execute(text("""
                    ALTER TABLE enrichment_queue ADD COLUMN existing_summary TEXT
                """))
                logger.info("Migration 010: existing_summary column added")
            except Exception as e:
                logger.warning(f"Migration 010: existing_summary may already exist: {e}")

    async with engine.begin() as conn:
        try:
            await conn.execute(text("""
                CREATE TABLE IF NOT EXISTS tmdb_scrape_cache (
                    cache_key TEXT PRIMARY KEY,
                    media_type TEXT NOT NULL,
                    result TEXT NOT NULL,
                    tmdb_id TEXT,
                    imdb_id TEXT,
                    confidence REAL,
                    payload TEXT,
                    fetched_at INTEGER NOT NULL
                )
            """))
            await conn.execute(text(
                "CREATE INDEX IF NOT EXISTS ix_scrape_cache_fetched_at "
                "ON tmdb_scrape_cache(fetched_at)"
            ))
            logger.info("Migration 010: tmdb_scrape_cache table created")
        except Exception as e:
            logger.warning(f"Migration 010: Table may already exist: {e}")


async def _migration_011_create_subtitle_cache(engine: AsyncEngine) -> None:
    """Create ai_subtitle_cache table for AI subtitle translation (WP3).

    Caches translated subtitle content keyed by a deterministic hash of the
    source material so repeated translation requests are served from cache.
    Idempotent: every DDL uses IF NOT EXISTS.
    """
    logger.info("Migration 011: Creating ai_subtitle_cache table")

    async with engine.begin() as conn:
        try:
            await conn.execute(text("""
                CREATE TABLE IF NOT EXISTS ai_subtitle_cache (
                    cache_key          TEXT PRIMARY KEY,
                    target_lang        TEXT    NOT NULL,
                    model              TEXT    NOT NULL,
                    source_format      TEXT    NOT NULL,
                    cue_count          INTEGER NOT NULL,
                    translated_content TEXT    NOT NULL,
                    created_at         INTEGER NOT NULL
                )
            """))

            for idx_sql in [
                "CREATE INDEX IF NOT EXISTS ix_subtitle_cache_lang ON ai_subtitle_cache(target_lang)",
                "CREATE INDEX IF NOT EXISTS ix_subtitle_cache_created ON ai_subtitle_cache(created_at)",
            ]:
                await conn.execute(text(idx_sql))

            logger.info("Migration 011: ai_subtitle_cache table created")
        except Exception as e:
            logger.warning(f"Migration 011: Table may already exist: {e}")


async def _migration_012_create_media_blurb(engine: AsyncEngine) -> None:
    """Create ai_media_blurb table for AI-generated French synopsis + mood tags (F3).

    Keyed on (tmdb_id, media_type, lang) so the same title can have blurbs for
    multiple languages.  tags is stored as a JSON array string.
    Idempotent: every DDL uses IF NOT EXISTS.
    """
    logger.info("Migration 012: Creating ai_media_blurb table")

    async with engine.begin() as conn:
        try:
            await conn.execute(text("""
                CREATE TABLE IF NOT EXISTS ai_media_blurb (
                    tmdb_id    INTEGER NOT NULL,
                    media_type TEXT    NOT NULL,
                    lang       TEXT    NOT NULL,
                    summary    TEXT    NOT NULL,
                    tags       TEXT    NOT NULL,
                    model      TEXT    NOT NULL,
                    created_at INTEGER NOT NULL,
                    PRIMARY KEY (tmdb_id, media_type, lang)
                )
            """))

            for idx_sql in [
                "CREATE INDEX IF NOT EXISTS ix_media_blurb_tmdb ON ai_media_blurb(tmdb_id)",
                "CREATE INDEX IF NOT EXISTS ix_media_blurb_lang ON ai_media_blurb(lang)",
            ]:
                await conn.execute(text(idx_sql))

            logger.info("Migration 012: ai_media_blurb table created")
        except Exception as e:
            logger.warning(f"Migration 012: Table may already exist: {e}")


async def _migration_013_add_media_is_adult(engine: AsyncEngine) -> None:
    """Add is_adult flag to media table (adult/X-rated tagging).

    Set per-sync by category_service.update_media_adult_flags based on the
    Xtream category name/id. Idempotent: column existence is probed first
    (CR-C05) so a fresh DB (create_all already added it) is a silent no-op;
    try/except remains as a safety net for a race with another process.
    """
    logger.info("Migration 013: Adding is_adult to media")

    async with engine.begin() as conn:
        if await _column_exists(conn, "media", "is_adult"):
            logger.debug("Migration 013: is_adult already present, skipping ADD COLUMN")
        else:
            try:
                await conn.execute(text("""
                    ALTER TABLE media
                    ADD COLUMN is_adult INTEGER NOT NULL DEFAULT 0
                """))
                logger.info("Migration 013: is_adult column added")
            except Exception as e:
                logger.warning(f"Migration 013: Column may already exist: {e}")

        # CREATE INDEX IF NOT EXISTS is already a silent no-op on a fresh DB
        # (create_all built it too, cf. Media.__table_args__) — run it
        # unconditionally so the index always exists even if a previous
        # run of this migration only got as far as adding the column.
        await conn.execute(text("""
            CREATE INDEX IF NOT EXISTS ix_media_adult
            ON media(is_adult)
        """))


async def _migration_014_add_nfo_metadata(engine: AsyncEngine) -> None:
    """Add tinyMediaManager NFO metadata columns to the media table.

    Populated only by services/nfo_import_service (never by the Xtream sync):
    - identity / descriptive: original_title, tagline, premiered, status,
      studio, country
    - external IDs: tvdb_id, wikidata_id
    - per-source ratings + vote counts: imdb_rating/imdb_votes,
      tmdb_rating/tmdb_votes (feed the IMDb/TMDb badges)
    - structured cast: cast_json (the legacy `cast` CSV is kept untouched)

    Idempotent: each column is probed (PRAGMA table_info) before ADD COLUMN
    is attempted, so a column already present (fresh DB via create_all,
    CR-C05) is a silent no-op instead of a raise-and-warn; the try/except
    remains as a safety net for a race with another process's init_db().
    """
    logger.info("Migration 014: Adding NFO metadata columns to media")

    columns = [
        ("original_title", "TEXT"),
        ("tagline", "TEXT"),
        ("premiered", "TEXT"),
        ("status", "TEXT"),
        ("studio", "TEXT"),
        ("country", "TEXT"),
        ("tvdb_id", "TEXT"),
        ("wikidata_id", "TEXT"),
        ("imdb_rating", "REAL"),
        ("imdb_votes", "INTEGER"),
        ("tmdb_rating", "REAL"),
        ("tmdb_votes", "INTEGER"),
        ("cast_json", "TEXT"),
    ]

    for name, sql_type in columns:
        async with engine.begin() as conn:
            if await _column_exists(conn, "media", name):
                logger.debug("Migration 014: %s already present, skipping ADD COLUMN", name)
                continue
            try:
                await conn.execute(text(
                    f"ALTER TABLE media ADD COLUMN {name} {sql_type}"
                ))
                logger.info("Migration 014: %s column added", name)
            except Exception as e:
                logger.warning("Migration 014: %s may already exist: %s", name, e)

    async with engine.begin() as conn:
        try:
            await conn.execute(text(
                "CREATE INDEX IF NOT EXISTS ix_media_tvdb ON media(tvdb_id)"
            ))
            logger.info("Migration 014: ix_media_tvdb index created")
        except Exception as e:
            logger.warning("Migration 014: index may already exist: %s", e)


async def _migration_015_add_missing_media_indexes(engine: AsyncEngine) -> None:
    """Backfill the media indexes declared on the ORM model (CR-P02).

    On a FRESH database, ``Base.metadata.create_all`` (db/database.py:92)
    creates EVERY ``Index(...)`` declared on ``Media`` (models/database.py)
    in one shot. But this hand-rolled migration chain only ever issued
    ``CREATE INDEX`` for three of them (ix_media_category_visible/003,
    ix_media_adult/013, ix_media_tvdb/014) — any database that existed
    before those migrations landed silently lacks the rest, causing full
    scans / filesorts on the hot list/sort/filter queries (invisible on a
    fresh DB because create_all builds them all).

    This migration creates every remaining ORM-declared index, with the
    exact same name and column tuple as ``Media.__table_args__``, so
    create_all (fresh DB) and this chain (upgraded DB) converge on the
    identical index set — no divergence, no duplicate-name conflict.

    Idempotent: every statement uses ``IF NOT EXISTS`` and is individually
    guarded so one failure can't block the others.
    """
    logger.info("Migration 015: Backfilling missing media indexes")

    # Non-unique indexes: safe to (re)create even if the table already
    # holds rows that would violate a uniqueness constraint.
    index_statements = [
        ("ix_media_guid", "CREATE INDEX IF NOT EXISTS ix_media_guid ON media(guid)"),
        ("ix_media_type_added", "CREATE INDEX IF NOT EXISTS ix_media_type_added ON media(type, added_at)"),
        ("ix_media_imdb", "CREATE INDEX IF NOT EXISTS ix_media_imdb ON media(imdb_id)"),
        ("ix_media_tmdb", "CREATE INDEX IF NOT EXISTS ix_media_tmdb ON media(tmdb_id)"),
        ("ix_media_server_lib", "CREATE INDEX IF NOT EXISTS ix_media_server_lib ON media(server_id, library_section_id)"),
        ("ix_media_unification", "CREATE INDEX IF NOT EXISTS ix_media_unification ON media(unification_id)"),
        ("ix_media_type_rating", "CREATE INDEX IF NOT EXISTS ix_media_type_rating ON media(type, display_rating)"),
        ("ix_media_parent", "CREATE INDEX IF NOT EXISTS ix_media_parent ON media(parent_rating_key)"),
        ("ix_media_title_sort", "CREATE INDEX IF NOT EXISTS ix_media_title_sort ON media(title_sortable)"),
        ("ix_media_broken", "CREATE INDEX IF NOT EXISTS ix_media_broken ON media(is_broken)"),
        ("ix_media_updated", "CREATE INDEX IF NOT EXISTS ix_media_updated ON media(updated_at)"),
        ("ix_media_server_type", "CREATE INDEX IF NOT EXISTS ix_media_server_type ON media(server_id, type)"),
        ("ix_media_server_visible", "CREATE INDEX IF NOT EXISTS ix_media_server_visible ON media(server_id, is_in_allowed_categories)"),
        ("ix_media_parent_visible", "CREATE INDEX IF NOT EXISTS ix_media_parent_visible ON media(parent_rating_key, is_in_allowed_categories)"),
        ("ix_media_grandparent", "CREATE INDEX IF NOT EXISTS ix_media_grandparent ON media(grandparent_rating_key)"),
    ]

    for name, stmt in index_statements:
        async with engine.begin() as conn:
            try:
                await conn.execute(text(stmt))
                logger.info("Migration 015: %s index created", name)
            except Exception as e:
                logger.warning("Migration 015: %s may already exist: %s", name, e)

    # uix_media_pagination is UNIQUE: on an upgraded DB that never enforced
    # it, pre-existing duplicate (server_id, library_section_id, filter,
    # sort_order, page_offset) rows would make CREATE UNIQUE INDEX fail.
    # Isolated in its own transaction/try so that can't take down the
    # (non-unique) indexes created above.
    async with engine.begin() as conn:
        try:
            await conn.execute(text(
                "CREATE UNIQUE INDEX IF NOT EXISTS uix_media_pagination "
                "ON media(server_id, library_section_id, filter, sort_order, page_offset)"
            ))
            logger.info("Migration 015: uix_media_pagination index created")
        except Exception as e:
            logger.warning(
                "Migration 015: uix_media_pagination not created (likely duplicate "
                "pagination rows on an upgraded DB, needs manual dedup): %s", e
            )


async def _migration_016_encrypt_xtream_passwords(engine: AsyncEngine) -> None:
    """One-time, idempotent encryption of pre-existing xtream_accounts.password
    rows (CR-S03 — Xtream provider passwords were stored in plaintext).

    ``XtreamAccount.password`` is now mapped through
    ``app.utils.crypto_fields.EncryptedString`` (models/database.py), which
    transparently encrypts on write / decrypts on read for every ORM/Core
    access going forward. This migration handles the DATA that already
    exists on disk: rows written before this fix landed (and any DB backup
    snapshot taken since) are still plaintext.

    Uses raw ``text()`` SQL deliberately (bypassing the ORM type decorator)
    so it can inspect the byte-for-byte stored value and decide per-row
    whether encryption is needed — the exact same key resolution
    (`get_xtream_fernet`) as the column type, so what this migration writes
    round-trips correctly through the ORM afterwards.

    Idempotent / re-runnable:
    - A value already recognized as a Fernet token (`looks_encrypted`) is
      skipped -> re-running on an already-encrypted database is a no-op.
    - NULL/empty passwords are skipped.
    - Fail-open, consistent with `EncryptedString`: if no key is configured
      (`get_xtream_fernet()` returns None), this migration logs a warning
      and leaves rows untouched rather than failing the whole migration
      chain — safe to re-run once an operator sets a key and restarts.
    """
    logger.info("Migration 016: Encrypting existing xtream_accounts.password rows")

    async with engine.begin() as conn:
        try:
            rows = (
                await conn.execute(
                    text("SELECT id, password FROM xtream_accounts WHERE password IS NOT NULL AND password != ''")
                )
            ).fetchall()
        except Exception:  # noqa: BLE001 — table might not exist in partial test DBs
            return

        to_encrypt = [(row[0], row[1]) for row in rows if not looks_encrypted(row[1])]
        if not to_encrypt:
            return

        fernet = get_xtream_fernet()
        for acc_id, raw_pwd in to_encrypt:
            encrypted = fernet.encrypt(raw_pwd.encode("utf-8")).decode("ascii")
            await conn.execute(
                text("UPDATE xtream_accounts SET password = :pwd WHERE id = :id"),
                {"pwd": encrypted, "id": acc_id},
            )
        logger.info(
            "Migration 016: encrypted %d pre-existing plaintext password row(s) "
            "out of %d total (rest already encrypted, empty, or missing)",
            len(to_encrypt), len(rows),
        )


async def _migration_017_create_media_group_snapshot(engine: AsyncEngine) -> None:
    """Create the CR-P01 unified-group snapshot tables (media_group +
    media_group_member).

    These hold the precomputed output of the whole-catalog unified aggregation
    (services.unified_group_service), so the UNFILTERED /movies|shows/unified
    browse endpoints page over already-grouped rows with a DB LIMIT instead of
    loading + aggregating the entire catalog per request. Purely additive — no
    existing table/column/data is touched; the snapshot is (re)built by the
    pipeline, and the read path falls back to live aggregation whenever it is
    empty (fresh DB before the first build), so an empty/absent snapshot is
    always safe.

    Idempotent: CREATE TABLE/INDEX IF NOT EXISTS; a fresh DB already has these
    via Base.metadata.create_all (models/database.py) so this is a silent no-op
    there, and an upgraded DB gets them here.
    """
    logger.info("Migration 017: Creating media_group snapshot tables")

    async with engine.begin() as conn:
        try:
            await conn.execute(text("""
                CREATE TABLE IF NOT EXISTS media_group (
                    media_type    TEXT    NOT NULL,
                    group_key     TEXT    NOT NULL,
                    sort_added_at INTEGER NOT NULL DEFAULT 0,
                    version_count INTEGER NOT NULL DEFAULT 0,
                    built_at      INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (media_type, group_key)
                )
            """))
            await conn.execute(text("""
                CREATE TABLE IF NOT EXISTS media_group_member (
                    media_type TEXT NOT NULL,
                    group_key  TEXT NOT NULL,
                    server_id  TEXT NOT NULL,
                    rating_key TEXT NOT NULL,
                    PRIMARY KEY (media_type, group_key, server_id, rating_key)
                )
            """))
            await conn.execute(text(
                "CREATE INDEX IF NOT EXISTS ix_media_group_type_sort "
                "ON media_group(media_type, sort_added_at)"
            ))
            # No secondary index on media_group_member: the composite-PK's
            # implicit index (leading media_type, group_key) already serves the
            # `WHERE media_type=? AND group_key IN (...)` page lookup.
            logger.info("Migration 017: media_group snapshot tables created")
        except Exception as e:
            logger.warning("Migration 017: tables may already exist: %s", e)


async def _migration_018_create_download_tables(engine: AsyncEngine) -> None:
    """Create the physical-media-download tables: download_batch + download_job
    (PH-DL-01, docs/20-impl-media-download.md §3).

    Two purely additive tables backing the new "Télécharger" feature (writes
    actual media bytes to DOWNLOAD_DIR, distinct from the existing PLEX_LIBRARY_DIR
    .strm catalog — nothing about /api/media, /api/plex or existing sync/enrichment
    flows is touched here). Nothing destructive: no ALTER on an existing table, no
    FK to enforce (batch_id is a soft pointer — a completed job is intentionally
    re-enqueue-able, and a movie has batch_id=NULL by design, spec §3.1).

    - `download_batch`: one row per "download the whole series" selection (a
      single movie download does NOT get a batch row — batch_id stays NULL on its
      job, spec §3.1's figée decision).
    - `download_job`: one row per downloaded FILE (one movie, or one episode of a
      series batch). Carries the state machine (queued/running/completed/failed/
      canceled), byte progress, and a server-relative `dest_path` — never an
      absolute path and never the upstream Xtream URL (which contains
      user/password and is re-derived at worker time, never persisted, spec §0.7).

    Idempotent: CREATE TABLE/INDEX IF NOT EXISTS throughout; a fresh DB already
    has both tables (+ every index below) via Base.metadata.create_all
    (models/database.py's DownloadBatch/DownloadJob), so this is a silent no-op
    there, and an upgraded DB gets them here — same convergence invariant as
    migration 017 (CR-C05/CR-P02).
    """
    logger.info("Migration 018: Creating download_batch/download_job tables")

    async with engine.begin() as conn:
        try:
            await conn.execute(text("""
                CREATE TABLE IF NOT EXISTS download_batch (
                    id              TEXT    PRIMARY KEY,
                    media_type      TEXT    NOT NULL,
                    unification_id  TEXT,
                    title           TEXT    NOT NULL,
                    server_id       TEXT    NOT NULL,
                    rating_key      TEXT    NOT NULL,
                    scope           TEXT    NOT NULL,
                    total_jobs      INTEGER NOT NULL DEFAULT 0,
                    created_at      BIGINT  NOT NULL
                )
            """))

            await conn.execute(text("""
                CREATE TABLE IF NOT EXISTS download_job (
                    id              TEXT    PRIMARY KEY,
                    batch_id        TEXT,
                    server_id       TEXT    NOT NULL,
                    rating_key      TEXT    NOT NULL,
                    media_type      TEXT    NOT NULL,
                    unification_id  TEXT,
                    title           TEXT    NOT NULL,
                    season          INTEGER,
                    episode         INTEGER,
                    dest_path       TEXT    NOT NULL,
                    state           TEXT    NOT NULL DEFAULT 'queued',
                    bytes_total     BIGINT,
                    bytes_done      BIGINT  NOT NULL DEFAULT 0,
                    error           TEXT,
                    attempts        INTEGER NOT NULL DEFAULT 0,
                    created_at      BIGINT  NOT NULL,
                    updated_at      BIGINT  NOT NULL,
                    started_at      BIGINT,
                    finished_at     BIGINT
                )
            """))

            for idx_sql in [
                # Drain (`WHERE state='queued'`) + boot reap (`WHERE state='running'`).
                "CREATE INDEX IF NOT EXISTS ix_download_job_state ON download_job(state)",
                # Batch detail view (list a series' jobs).
                "CREATE INDEX IF NOT EXISTS ix_download_job_batch ON download_job(batch_id)",
                # Queue ordering (ORDER BY created_at) for the drain loop + admin list.
                "CREATE INDEX IF NOT EXISTS ix_download_job_created ON download_job(created_at)",
                # Idempotent-enqueue dedup: find a non-terminal job for (server_id, rating_key).
                "CREATE INDEX IF NOT EXISTS ix_download_job_item ON download_job(server_id, rating_key)",
            ]:
                await conn.execute(text(idx_sql))

            logger.info("Migration 018: download_batch/download_job tables created")
        except Exception as e:
            logger.warning("Migration 018: tables may already exist: %s", e)


async def _migration_019_create_plex_tables(engine: AsyncEngine) -> None:
    """Create the Plex shared-servers catalogue tables: plex_server,
    plex_media_item, plex_sync_status (feature "Télécharger Plex",
    docs/10-prd-media-download.md).

    Purely additive, fully isolated from the existing `media`/Xtream schema:
    no ALTER on an existing table, no FK to enforce. `plex_media_item` is a
    lightweight, server-scoped mirror of `Media` used only as a download
    source (never surfaced by `/api/media` or the .strm/NFO generator).
    `plex_server` stores one row per discovered Plex Media Server (owned or
    shared) with its per-server `access_token` Fernet-encrypted at rest
    (`EncryptedString`, same convention as `XtreamAccount.password`,
    CR-S03) — never plaintext, never logged. `plex_sync_status` is a
    singleton (id=1) claimed via conditional UPDATE by the sync service.

    Idempotent: CREATE TABLE/INDEX IF NOT EXISTS throughout; a fresh DB
    already has all three tables (+ every index below) via
    Base.metadata.create_all (models/database.py's PlexServer/
    PlexMediaItem/PlexSyncStatus), so this is a silent no-op there, and an
    upgraded DB gets them here — same convergence invariant as migrations
    017/018 (CR-C05/CR-P02).
    """
    logger.info("Migration 019: Creating plex_server/plex_media_item/plex_sync_status tables")

    async with engine.begin() as conn:
        try:
            await conn.execute(text("""
                CREATE TABLE IF NOT EXISTS plex_server (
                    client_identifier TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    owner_title TEXT,
                    owned INTEGER NOT NULL DEFAULT 0,
                    access_token TEXT,
                    base_uri TEXT,
                    is_reachable INTEGER NOT NULL DEFAULT 0,
                    last_synced_at BIGINT,
                    last_sync_error TEXT,
                    created_at BIGINT NOT NULL,
                    updated_at BIGINT NOT NULL
                )
            """))

            await conn.execute(text("""
                CREATE TABLE IF NOT EXISTS plex_media_item (
                    server_id TEXT NOT NULL,
                    rating_key TEXT NOT NULL,
                    type TEXT NOT NULL,
                    title TEXT NOT NULL,
                    year INTEGER,
                    parent_rating_key TEXT,
                    grandparent_rating_key TEXT,
                    parent_index INTEGER,
                    "index" INTEGER,
                    imdb_id TEXT,
                    tmdb_id TEXT,
                    tvdb_id TEXT,
                    unification_id TEXT,
                    thumb_url TEXT,
                    added_at BIGINT,
                    height INTEGER,
                    width INTEGER,
                    video_codec TEXT,
                    audio_codec TEXT,
                    container TEXT,
                    bitrate INTEGER,
                    part_key TEXT,
                    part_size BIGINT,
                    duration_ms BIGINT,
                    synced_at BIGINT NOT NULL,
                    PRIMARY KEY (server_id, rating_key)
                )
            """))

            for idx_sql in [
                # Resolve a show/movie's unified group for the download-source picker.
                "CREATE INDEX IF NOT EXISTS ix_plex_item_type_unif ON plex_media_item(type, unification_id)",
                # List a show's episodes (same server) for "download whole series".
                "CREATE INDEX IF NOT EXISTS ix_plex_item_show ON plex_media_item(server_id, grandparent_rating_key)",
                # Recency-ordered browse per type.
                "CREATE INDEX IF NOT EXISTS ix_plex_item_type_added ON plex_media_item(type, added_at)",
                # Title search/sort per type.
                "CREATE INDEX IF NOT EXISTS ix_plex_item_type_title ON plex_media_item(type, title)",
            ]:
                await conn.execute(text(idx_sql))

            await conn.execute(text("""
                CREATE TABLE IF NOT EXISTS plex_sync_status (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    state TEXT NOT NULL DEFAULT 'idle',
                    started_at BIGINT,
                    finished_at BIGINT,
                    error TEXT
                )
            """))

            logger.info("Migration 019: plex_server/plex_media_item/plex_sync_status tables created")
        except Exception as e:
            logger.warning("Migration 019: tables may already exist: %s", e)


async def _migration_020_add_media_file_size(engine: AsyncEngine) -> None:
    """Add the `file_size` column to the media table (extension "download
    Xtream granulaire + taille", Tâche X1a fondation).

    Purely additive and nullable: `file_size` (BIGINT, bytes) is NOT
    backfilled by this migration — it stays NULL for every existing row
    until the health-check worker (Tâche X1b) captures the `Content-Length`
    header of the HEAD request it already issues during stream validation
    and writes it back. Consumed later by the download-selector UI to show
    file sizes before enqueueing a download job.

    Idempotent: the column is probed (PRAGMA table_info) before ADD COLUMN
    is attempted, so a column already present (fresh DB via create_all,
    CR-C05) is a silent no-op instead of a raise-and-warn; the try/except
    remains as a safety net for a race with another process's init_db().
    """
    logger.info("Migration 020: Adding file_size column to media")

    columns = [
        ("file_size", "BIGINT"),
    ]

    for name, sql_type in columns:
        async with engine.begin() as conn:
            if await _column_exists(conn, "media", name):
                logger.debug("Migration 020: %s already present, skipping ADD COLUMN", name)
                continue
            try:
                await conn.execute(text(
                    f"ALTER TABLE media ADD COLUMN {name} {sql_type}"
                ))
                logger.info("Migration 020: %s column added", name)
            except Exception as e:
                logger.warning("Migration 020: %s may already exist: %s", name, e)


async def _migration_021_add_plex_media_item_genres(engine: AsyncEngine) -> None:
    """Add the `genres` column to plex_media_item (feature "écran de
    téléchargement unifié Plex+Xtream", Vague W1 — genre filter parity with
    the Xtream `media.genres` column).

    Purely additive and nullable: `genres` (TEXT, comma-separated Plex
    `Genre[].tag`) is NOT backfilled — it stays NULL for every existing
    `plex_media_item` row until the next Plex catalogue sync
    (`plex_sync_service`) re-upserts it with the value captured by
    `plex_api_service.parse_genres`. Consumed by `plex_catalog_service`'s and
    the unified download screen's genre filter (`.ilike('%genre%')`).

    Idempotent: the column is probed (PRAGMA table_info) before ADD COLUMN, so
    a column already present (fresh DB via create_all, CR-C05) is a silent
    no-op; the try/except remains as a safety net for a race with another
    process's init_db().
    """
    logger.info("Migration 021: Adding genres column to plex_media_item")

    async with engine.begin() as conn:
        if await _column_exists(conn, "plex_media_item", "genres"):
            logger.debug("Migration 021: genres already present, skipping ADD COLUMN")
            return
        try:
            await conn.execute(text(
                "ALTER TABLE plex_media_item ADD COLUMN genres TEXT"
            ))
            logger.info("Migration 021: genres column added")
        except Exception as e:
            logger.warning("Migration 021: genres may already exist: %s", e)


async def _migration_022_create_omdb_scrape_cache(engine: AsyncEngine) -> None:
    """Create the omdb_scrape_cache table (imdb-id consistency validator).

    Persistent cache of an OMDb lookup, keyed directly on `imdb_id` — the
    validator always has an imdb_id in hand (it's cross-checking an existing
    resolution), so this is a direct point cache, unlike `tmdb_scrape_cache`
    (title-signature keyed, because TMDB resolution starts from a title).
    Purely additive: no existing table/column/data is touched.

    Idempotent: CREATE TABLE/INDEX IF NOT EXISTS; a fresh DB already has this
    table (+ its index) via Base.metadata.create_all (models/database.py's
    OmdbScrapeCache), so this is a silent no-op there, and an upgraded DB
    gets it here — same convergence invariant as migrations 017/018/019
    (CR-C05/CR-P02): the DDL below byte-matches the ORM model's columns/types
    and index name.
    """
    logger.info("Migration 022: Creating omdb_scrape_cache table")

    async with engine.begin() as conn:
        try:
            await conn.execute(text("""
                CREATE TABLE IF NOT EXISTS omdb_scrape_cache (
                    imdb_id    TEXT    PRIMARY KEY,
                    result     TEXT    NOT NULL,
                    payload    TEXT,
                    fetched_at INTEGER NOT NULL
                )
            """))
            await conn.execute(text(
                "CREATE INDEX IF NOT EXISTS ix_omdb_scrape_cache_fetched_at "
                "ON omdb_scrape_cache(fetched_at)"
            ))
            logger.info("Migration 022: omdb_scrape_cache table created")
        except Exception as e:
            logger.warning("Migration 022: table may already exist: %s", e)


async def _migration_023_analyze(engine: AsyncEngine) -> None:
    """One-shot `ANALYZE`, populating `sqlite_stat1` (AUDIT-P3-001,
    docs/audit/v1/30-perf.md).

    Without planner statistics, SQLite picks `ix_media_category_visible` —
    a boolean index matching ~90.5% of `media` rows — for virtually every
    hot list/search/count query, ignoring the 20 composite indexes
    migration 015 (CR-P02) already created: they exist on disk
    (`PRAGMA index_list(media)` confirms it) but are simply never chosen
    without stats. Measured on a real 102,721-row/189MB copy: films
    `COUNT(*)` 113.5ms -> 0.6ms (x188), search `LIKE` 116.3ms -> 18.2ms,
    one-shot `ANALYZE` cost 196ms.

    ⚠️ **Runs AT MOST ONCE per database — never again once `sqlite_stat1`
    holds a row.** `ANALYZE` is semantically safe to replay, but it is not
    *cheap* to replay: it reads every index in full, in rowid order, which
    on a large catalogue is hundreds of megabytes of RANDOM 4 KiB reads.
    The 196 ms measured below was a 189 MB / 102k-row copy with a warm page
    cache. Measured in production on 2026-09-20 (1.9 GB, 876k media, cold
    cache, spinning disk shared with Jellyfin): **535 MB read at ~200 random
    IOPS — 14 minutes of `Waiting for application startup`, with the API
    down the whole time.** It ran on the boot path, before the app serves
    its first request, on every single container restart.

    This is also, retroactively, the real cause of the "17-minute restart"
    blamed on WAL replay at the v1.10.0 deploy: a replay would have WRITTEN
    hundreds of MB, and only 86 KB were written. Checkpointing the WAL
    "fixed" it only because the retry found a warm page cache.

    Stats still refresh over time: `app.main._rebuild_unified_groups` calls
    `run_sqlite_maintenance` at the end of every pipeline pass, whose
    `PRAGMA optimize` re-analyzes only the tables SQLite judges to have
    drifted — off the boot path, and incremental by design.

    Idempotent / rejouable (house law piège 6): the guard makes a re-run a
    metadata-only probe. On a brand-new (empty) database `sqlite_stat1` does
    not exist yet, so `ANALYZE` runs — instantly, there is nothing to learn —
    and the guard engages once real rows have been analyzed.
    Non-destructive: it never touches `media`/any application table or row,
    only its own bookkeeping tables. Delegates to
    `app.db.maintenance.run_analyze` (never fatal — a stats refresh must
    never break the boot sequence), which the end-of-pipeline maintenance
    call (`app.main._rebuild_unified_groups`) also reuses so both the
    boot-time and the recurring refresh share one implementation.
    """
    from app.db.maintenance import run_analyze

    async with engine.begin() as conn:
        has_stats = (await conn.execute(text(
            "SELECT 1 FROM sqlite_master "
            "WHERE type='table' AND name='sqlite_stat1' LIMIT 1"
        ))).first() is not None
        if has_stats:
            has_stats = (await conn.execute(
                text("SELECT 1 FROM sqlite_stat1 LIMIT 1")
            )).first() is not None

    if has_stats:
        logger.info(
            "Migration 023: sqlite_stat1 already populated — skipping ANALYZE"
        )
        return

    logger.info("Migration 023: Running one-shot ANALYZE (sqlite_stat1)")
    await run_analyze(engine)


async def _migration_024_add_media_youtube_trailer(engine: AsyncEngine) -> None:
    """Add the `youtube_trailer` column to the media table (feature "trailers
    Home overlay pour les médias non-Plex", Lot A).

    Purely additive and nullable: `youtube_trailer` (TEXT, a bare YouTube
    video id such as "dQw4w9WgXcQ") is NOT backfilled by this migration — it
    stays NULL for every existing row until the next Xtream sync captures it
    from `get_vod_info`/`get_series_info` (`sync_worker.py`) or the TMDB
    enrichment fill-missing write (`enrichment_worker.py`) resolves one via
    `append_to_response=...,videos`. Consumed by the new
    `GET /api/media/trailer/resolve` endpoint (`app/services/trailer_service.py`)
    to avoid a live TMDB lookup when a value is already on the row.

    Idempotent: the column is probed (PRAGMA table_info) before ADD COLUMN is
    attempted, so a column already present (fresh DB via create_all, CR-C05)
    is a silent no-op instead of a raise-and-warn; the try/except remains as
    a safety net for a race with another process's init_db().
    """
    logger.info("Migration 024: Adding youtube_trailer column to media")

    async with engine.begin() as conn:
        if await _column_exists(conn, "media", "youtube_trailer"):
            logger.debug("Migration 024: youtube_trailer already present, skipping ADD COLUMN")
            return
        try:
            await conn.execute(text(
                "ALTER TABLE media ADD COLUMN youtube_trailer TEXT"
            ))
            logger.info("Migration 024: youtube_trailer column added")
        except Exception as e:
            logger.warning("Migration 024: youtube_trailer may already exist: %s", e)


async def _migration_025_add_account_outage_tracking(engine: AsyncEngine) -> None:
    """Add provider-outage tracking columns to `xtream_accounts`.

    Both columns are purely additive and describe ONE thing: how many
    consecutive validation runs found this account's provider down (the
    circuit breaker in `health_check_worker` tripping, i.e. >=90% failures
    over >=10 checks), and since when.

      - `outage_strikes` (INTEGER NOT NULL DEFAULT 0) -- consecutive tripped
        runs. Reset to 0 by the first healthy run.
      - `outage_since`   (BIGINT NULL) -- `now_ms()` of the FIRST trip of the
        current streak (NULL when not in outage), so the admin UI can say
        "down since <date>" rather than just "3 strikes".

    No backfill: 0/NULL is the correct neutral state for every existing row
    (an account genuinely in outage earns its first strike on the next
    validation run).

    Deliberately NOT reusing `is_active`: that flag is a global kill switch
    read by the Plex/Jellyfin generator (plex_generator/source.py),
    sync_worker, the DAV relay and download_service -- flipping it would
    purge the generated library. These columns are consumed ONLY by the
    `media_service` read paths (see `account_outage_service`).

    Idempotent: each column is probed (PRAGMA table_info) before ADD COLUMN,
    so a fresh DB (already created by `Base.metadata.create_all`, CR-C05) is
    a silent no-op; the try/except stays as a safety net for a race with
    another process's init_db().
    """
    logger.info("Migration 025: Adding outage tracking columns to xtream_accounts")

    columns = (
        ("outage_strikes", "INTEGER NOT NULL DEFAULT 0"),
        ("outage_since", "BIGINT"),
    )
    async with engine.begin() as conn:
        for name, ddl in columns:
            if await _column_exists(conn, "xtream_accounts", name):
                logger.debug("Migration 025: %s already present, skipping ADD COLUMN", name)
                continue
            try:
                await conn.execute(text(
                    f"ALTER TABLE xtream_accounts ADD COLUMN {name} {ddl}"
                ))
                logger.info("Migration 025: %s column added", name)
            except Exception as e:
                logger.warning("Migration 025: %s may already exist: %s", name, e)


async def _migration_026_add_media_match_lock(engine: AsyncEngine) -> None:
    """Add the manual-scrape lock columns to `media` (ADR 0005 D7).

    - `match_locked` (INTEGER NOT NULL DEFAULT 0) -- an operator fixed this
      row's identity via the manual scraper. Once set, enrichment, the sync
      upsert, NFO import and the two id-consistency scripts must never
      overwrite the identity/rich metadata again (see the `_media_is_locked`
      guard in `enrichment_worker.py`, the `CASE` in `sync_worker.py`'s
      upsert, and the fill-only branch in `nfo_import_service.py`).
    - `match_source` (TEXT, nullable) -- 'manual' | 'batch_auto' |
      'batch_pair' | NULL, set alongside `match_locked=1`.

    `match_locked` carries a `server_default=text("0")` on the ORM column
    (models/database.py) -- the migration-025 lesson (CLAUDE.md piège 6): a
    Python-only default lets `create_all` emit the column `NOT NULL` WITHOUT
    a SQL `DEFAULT`, which breaks any raw `INSERT` enumerating columns.

    No backfill: 0/NULL is the correct neutral state for every existing row.

    Idempotent: each column is probed (PRAGMA table_info) before ADD COLUMN,
    so a fresh DB (already created by `Base.metadata.create_all`, CR-C05) is
    a silent no-op; the try/except stays as a safety net for a race with
    another process's init_db() (piège 7).
    """
    logger.info("Migration 026: Adding match_locked/match_source columns to media")

    columns = (
        ("match_locked", "INTEGER NOT NULL DEFAULT 0"),
        ("match_source", "TEXT"),
    )
    async with engine.begin() as conn:
        for name, ddl in columns:
            if await _column_exists(conn, "media", name):
                logger.debug("Migration 026: %s already present, skipping ADD COLUMN", name)
                continue
            try:
                await conn.execute(text(
                    f"ALTER TABLE media ADD COLUMN {name} {ddl}"
                ))
                logger.info("Migration 026: %s column added", name)
            except Exception as e:
                logger.warning("Migration 026: %s may already exist: %s", name, e)


async def _migration_027_create_scrape_review(engine: AsyncEngine) -> None:
    """Create the manual-scrape review queue table (ADR 0005 D8).

    `scrape_review` holds one row per media item the batch scraper could not
    settle automatically (`decide()` returned `review`), with the top-5
    candidates it had already scored frozen as JSON so the admin "À vérifier"
    view can render them with ZERO network calls.

    - PK `(rating_key, server_id)` is the plan's UNIQUE constraint: one review
      per media item, `upsert_review` re-opens it with `ON CONFLICT DO UPDATE`.
      It deliberately does NOT include `filter`/`sort_order` (unlike `media`'s
      4-column PK, ADR 0005 F1) — a review is about the ITEM, not about one of
      its category-variant rows.
    - `status`/`candidates_json` carry a SQL-level `DEFAULT` (not just a Python
      one): the migration-025 lesson (CLAUDE.md piège 6) — a `NOT NULL` column
      whose default lives only in the ORM breaks every raw `INSERT` that
      enumerates columns.
    - Index `(status, media_type)` serves the only two hot reads: "pending
      reviews for movies/shows" (the admin list) and the `review_pending`
      counter.

    Orphans (rows whose media disappeared) are masked at read time by an
    `EXISTS media` correlation (ADR 0005 F1 forbids an INNER JOIN here: a
    4-column-PK item would multiply rows) and purged for real when the owning
    account is deleted (`account_service.delete_account_cascade`).

    Idempotent (`IF NOT EXISTS` on both the table and the index): a fresh DB
    already has the table from `Base.metadata.create_all` (CR-C05), an
    upgraded one gets it here, and a re-run is a silent no-op.
    """
    logger.info("Migration 027: Creating scrape_review table")

    async with engine.begin() as conn:
        await conn.execute(text("""
            CREATE TABLE IF NOT EXISTS scrape_review (
                rating_key       TEXT    NOT NULL,
                server_id        TEXT    NOT NULL,
                media_type       TEXT    NOT NULL,
                title            TEXT,
                year             INTEGER,
                reason           TEXT    NOT NULL,
                candidates_json  TEXT    NOT NULL DEFAULT '[]',
                best_confidence  REAL,
                best_image_score REAL,
                status           TEXT    NOT NULL DEFAULT 'pending',
                created_at       INTEGER NOT NULL,
                resolved_at      INTEGER,
                PRIMARY KEY (rating_key, server_id)
            )
        """))
        await conn.execute(text(
            "CREATE INDEX IF NOT EXISTS ix_scrape_review_status_type "
            "ON scrape_review(status, media_type)"
        ))


async def _migration_028_epg_dedup_unique_index(engine: AsyncEngine) -> None:
    """Make the `epg_entries` dedup contract real: one row per
    `(server_id, stream_id, start_time)` (FR-BE-554, Lot 10 sub-lot D).

    The ORM model has always declared `uix_epg_dedup`, but migration 006
    created the table with only four plain indexes, and `Base.metadata
    .create_all` never adds an index to a table that already exists. On a
    production database created before the model declared it, the unique index
    therefore does NOT exist, and the on-demand short-EPG path
    (`live_service.ingest_short_epg`, formerly a bare `db.add`) could insert the
    same programme twice on two concurrent cache misses. Both the new upsert
    (`INSERT ... ON CONFLICT(server_id, stream_id, start_time)`) and the bulk
    EPG sync (`epg_sync_service`) REQUIRE the unique index: SQLite rejects an
    `ON CONFLICT` target that matches no unique constraint.

    Steps, in ONE transaction (all-or-nothing):
      1. De-duplicate: keep exactly one row per triplet, the one with the
         highest `id` (the most recently inserted; short-EPG ingestion only
         ever appends, so the highest id is the freshest fetch).
      2. `CREATE UNIQUE INDEX IF NOT EXISTS uix_epg_dedup`.

    Rows with `stream_id IS NULL` are left untouched: SQLite treats NULLs as
    distinct inside a UNIQUE index, so they can never violate it, and nothing
    in the app writes a NULL `stream_id` anyway.

    Idempotent and cheap on every boot after the first: if a UNIQUE
    `uix_epg_dedup` already exists (fresh DB from `create_all`, or a previous
    run), the de-dup is skipped entirely -- the index itself guarantees there
    is nothing to remove. A same-named NON-unique index (never produced by this
    code, but cheap to handle) is dropped and rebuilt as UNIQUE.

    Unlike the additive `ADD COLUMN` migrations, a failure here is NOT
    swallowed: a missing unique index would turn every short-EPG cache miss and
    the whole bulk sync into runtime errors, so the failure is logged at ERROR
    and re-raised rather than leaving the schema half-migrated in silence.
    """
    try:
        async with engine.begin() as conn:
            table = (await conn.execute(text(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='epg_entries'"
            ))).fetchone()
            if table is None:
                logger.debug("Migration 028: epg_entries absent, nothing to do")
                return

            indexes = (await conn.execute(text(
                'PRAGMA index_list("epg_entries")'
            ))).fetchall()
            # PRAGMA index_list columns: seq, name, unique, origin, partial.
            existing = next((r for r in indexes if r[1] == "uix_epg_dedup"), None)
            if existing is not None and existing[2]:
                logger.debug("Migration 028: uix_epg_dedup already UNIQUE, skipping")
                return
            # Only now is there real work to do: stay silent (debug above) on
            # every boot after the first.
            logger.info("Migration 028: de-duplicating epg_entries and creating uix_epg_dedup")
            if existing is not None:
                await conn.execute(text("DROP INDEX uix_epg_dedup"))

            removed = (await conn.execute(text("""
                DELETE FROM epg_entries
                WHERE stream_id IS NOT NULL
                  AND id NOT IN (
                      SELECT MAX(id) FROM epg_entries
                      WHERE stream_id IS NOT NULL
                      GROUP BY server_id, stream_id, start_time
                  )
            """))).rowcount
            await conn.execute(text(
                "CREATE UNIQUE INDEX IF NOT EXISTS uix_epg_dedup "
                "ON epg_entries(server_id, stream_id, start_time)"
            ))
            logger.info(
                "Migration 028: uix_epg_dedup created (%s duplicate row(s) removed)",
                removed,
            )
    except Exception:
        logger.error(
            "Migration 028 FAILED: epg_entries is not de-duplicated and "
            "uix_epg_dedup is missing -- EPG upserts will not work until this "
            "migration succeeds",
            exc_info=True,
        )
        raise


async def _migration_029_scrape_cache(engine: AsyncEngine) -> None:
    """Create the scrape-gateway cache table (ADR 0009 D2.1, Lot B1).

    One table for every family (`movie`, `show`, `season`, `match`, `omdb`,
    `find`): purge and stats in a single query. Not to be confused with the
    TMDB worker cache `tmdb_scrape_cache` (migration 010).

    No column carries a SQL `DEFAULT` (ADR 0009 D2.1): every write goes through
    the gateway code, which supplies all values. Types are `TEXT`/`INTEGER`
    only (no BIGINT) so the DDL is byte-for-byte what the ORM model
    `ScrapeCacheEntry` emits through `create_all`.

    Idempotent (`IF NOT EXISTS` on table and index): a fresh DB already has the
    table from `Base.metadata.create_all` (CR-C05), an upgraded one gets it
    here, and a re-run is a silent no-op.
    """
    logger.info("Migration 029: Creating scrape_cache table")

    async with engine.begin() as conn:
        await conn.execute(text("""
            CREATE TABLE IF NOT EXISTS scrape_cache (
                family          TEXT    NOT NULL,
                key_version     INTEGER NOT NULL,
                language        TEXT    NOT NULL,
                cache_key       TEXT    NOT NULL,
                result          TEXT    NOT NULL,
                schema_version  INTEGER NOT NULL,
                payload         TEXT,
                fetched_at      INTEGER NOT NULL,
                expires_at      INTEGER NOT NULL,
                PRIMARY KEY (family, key_version, language, cache_key)
            )
        """))
        await conn.execute(text(
            "CREATE INDEX IF NOT EXISTS ix_scrape_cache_expires_at "
            "ON scrape_cache (expires_at)"
        ))


async def _migration_030_api_key_scopes(engine: AsyncEngine) -> None:
    """Add `api_keys.scopes` (ADR 0008 D2.1, Lot B1).

    `scopes` (TEXT NOT NULL DEFAULT '') -- space-separated, sorted, deduplicated
    scope names; the empty string means "key without scope" (behaviour of every
    existing key is unchanged). The SQL-level `DEFAULT ''` is deliberate (the
    migration-025 lesson, CLAUDE.md piege 6): a `NOT NULL` column without it
    breaks every raw `INSERT` that enumerates columns, and the ORM column
    carries `server_default=text("''")` so `create_all` emits the same DDL.

    No backfill: '' is the correct state for every existing key. Validation of
    the scope values lives in `api_key_service.create_key`, not here.

    Idempotent: the column is probed (PRAGMA table_info) before ADD COLUMN, so
    a fresh DB (already built by `Base.metadata.create_all`, CR-C05) is a
    silent no-op; the try/except stays as a safety net for a race with another
    process's init_db() (piege 7).
    """
    logger.info("Migration 030: Adding scopes column to api_keys")

    async with engine.begin() as conn:
        if await _column_exists(conn, "api_keys", "scopes"):
            logger.debug("Migration 030: scopes already present, skipping ADD COLUMN")
            return
        try:
            await conn.execute(text(
                "ALTER TABLE api_keys ADD COLUMN scopes TEXT NOT NULL DEFAULT ''"
            ))
            logger.info("Migration 030: scopes column added")
        except Exception as e:
            # Only a concurrent init_db() that added the column first is benign.
            # Any other failure (lock past busy_timeout, disk error, missing
            # table) must stop the boot: without `scopes`, every ORM read of
            # ApiKey fails and api_key_service.resolve() turns that into a
            # silent 401 for every per-user key.
            if "duplicate column" not in str(e).lower():
                raise
            logger.warning("Migration 030: scopes added concurrently: %s", e)


async def _migration_031_metadata_edits(engine: AsyncEngine) -> None:
    """Create the metadata edit journal (ADR 0011 D2.5, Lot B2).

    `metadata_edits` is append-only from the API's point of view (only
    `reverted_by` is ever updated, in the revert transaction): one row per
    validated write (`kind` = patch | revert | lock) holding the before/after
    image of EVERY variant of the item, the derived values and the exact
    response (replayed on an idempotent retry).

    - `edit_id` is a time-ordered ULID generated by the service.
    - Unique `(key_id, idempotency_key)`: a plain UNIQUE index already lets any
      number of rows carry a NULL `idempotency_key` (SQLite treats NULLs as
      distinct), which is what lock/revert edits by the master key need.
    - The three JSON columns carry a SQL-level `DEFAULT '{}'` (the migration-025
      lesson, CLAUDE.md piege 6): the ORM column has the same `server_default`
      so `create_all` emits byte-identical DDL.
    - The table lives in the main database file, hence in the daily backup.

    Idempotent (`IF NOT EXISTS` on table and indexes): a fresh DB already has
    the table from `Base.metadata.create_all` (CR-C05), an upgraded one gets it
    here, and a re-run is a silent no-op.
    """
    logger.info("Migration 031: Creating metadata_edits table")

    async with engine.begin() as conn:
        await conn.execute(text("""
            CREATE TABLE IF NOT EXISTS metadata_edits (
                edit_id          TEXT    NOT NULL,
                kind             TEXT    NOT NULL,
                at_ms            INTEGER NOT NULL,
                server_id        TEXT    NOT NULL,
                rating_key       TEXT    NOT NULL,
                item_type        TEXT    NOT NULL,
                key_id           TEXT    NOT NULL,
                request_id       TEXT,
                idempotency_key  TEXT,
                body_sha256      TEXT,
                reason           TEXT,
                revision_before  TEXT    NOT NULL,
                revision_after   TEXT    NOT NULL,
                before_json      TEXT    NOT NULL DEFAULT '{}',
                after_json       TEXT    NOT NULL DEFAULT '{}',
                response_json    TEXT    NOT NULL DEFAULT '{}',
                reverts          TEXT,
                reverted_by      TEXT,
                PRIMARY KEY (edit_id)
            )
        """))
        await conn.execute(text(
            "CREATE INDEX IF NOT EXISTS ix_metadata_edits_item "
            "ON metadata_edits (server_id, rating_key, at_ms)"
        ))
        await conn.execute(text(
            "CREATE UNIQUE INDEX IF NOT EXISTS ux_metadata_edits_idempotency "
            "ON metadata_edits (key_id, idempotency_key)"
        ))


async def _migration_032_media_scrape_fields(engine: AsyncEngine) -> None:
    """Add the lot-B4 scrape columns to `media` (ADR 0013).

    Twelve nullable columns written only through the metadata API: the user-entered
    poster/fanart URLs, the two gallery and the trailer lists (JSON text), the
    directors/writers/spoken-languages CSVs and the Metacritic / Rotten Tomatoes
    ratings (0..10). No `NOT NULL`, no `DEFAULT`, no backfill: NULL is the correct
    state of every existing row (so no row is rewritten and the migration stays cheap
    on the ~126 000-row table).

    Idempotent: each column is probed (PRAGMA table_info) before ADD COLUMN, so a
    fresh DB (already created by `Base.metadata.create_all`, CR-C05) is a silent
    no-op; the try/except is a safety net for a race with another init_db().
    """
    logger.info("Migration 032: Adding scrape columns to media")

    columns = (
        ("poster_url", "TEXT"),
        ("fanart_url", "TEXT"),
        ("poster_gallery_json", "TEXT"),
        ("fanart_gallery_json", "TEXT"),
        ("available_trailers_json", "TEXT"),
        ("directors", "TEXT"),
        ("writers", "TEXT"),
        ("spoken_languages", "TEXT"),
        ("metacritic_rating", "REAL"),
        ("metacritic_votes", "INTEGER"),
        ("rt_rating", "REAL"),
        ("rt_votes", "INTEGER"),
    )
    async with engine.begin() as conn:
        for name, ddl in columns:
            if await _column_exists(conn, "media", name):
                logger.debug("Migration 032: %s already present, skipping ADD COLUMN", name)
                continue
            try:
                await conn.execute(text(f"ALTER TABLE media ADD COLUMN {name} {ddl}"))
                logger.info("Migration 032: %s column added", name)
            except Exception as e:
                logger.warning("Migration 032: %s may already exist: %s", name, e)


async def _migration_033_media_fts5(engine: AsyncEngine) -> None:
    """Create and backfill FTS5 trigram index on media(title, genres) (CR-P03).

    Uses an indexed `media_fts_map(rating_key, server_id -> fts_rowid)` lookup
    table so trigger maintenance deletes/inserts by FTS5 `rowid` in O(1)
    instead of scanning `media_fts`.
    """
    logger.info("Migration 033: Ensuring FTS5 trigram index media_fts")

    async with engine.begin() as conn:
        map_exists = (
            await conn.execute(
                text(
                    "SELECT 1 FROM sqlite_master "
                    "WHERE type='table' AND name='media_fts_map'"
                )
            )
        ).first() is not None

        if not map_exists:
            # Drop any legacy trigger/table layout lacking O(1) rowid map.
            await conn.execute(text("DROP TRIGGER IF EXISTS trg_media_fts_insert"))
            await conn.execute(text("DROP TRIGGER IF EXISTS trg_media_fts_update"))
            await conn.execute(text("DROP TRIGGER IF EXISTS trg_media_fts_delete"))
            await conn.execute(text("DROP TABLE IF EXISTS media_fts"))

            await conn.execute(
                text(
                    "CREATE TABLE IF NOT EXISTS media_fts_map ("
                    "fts_rowid INTEGER PRIMARY KEY AUTOINCREMENT, "
                    "rating_key TEXT NOT NULL, "
                    "server_id TEXT NOT NULL, "
                    "UNIQUE (rating_key, server_id)"
                    ")"
                )
            )
            await conn.execute(
                text(
                    "CREATE VIRTUAL TABLE IF NOT EXISTS media_fts "
                    "USING fts5(rating_key UNINDEXED, server_id UNINDEXED, "
                    "title, genres, tokenize='trigram')"
                )
            )
            await conn.execute(
                text(
                    "INSERT OR IGNORE INTO media_fts_map(rating_key, server_id) "
                    "SELECT rating_key, server_id FROM media GROUP BY rating_key, server_id"
                )
            )
            await conn.execute(
                text(
                    "INSERT INTO media_fts(rowid, rating_key, server_id, title, genres) "
                    "SELECT m_map.fts_rowid, m.rating_key, m.server_id, "
                    "COALESCE(MAX(m.title), ''), COALESCE(MAX(m.genres), '') "
                    "FROM media m "
                    "JOIN media_fts_map m_map "
                    "  ON m_map.rating_key = m.rating_key AND m_map.server_id = m.server_id "
                    "GROUP BY m.rating_key, m.server_id"
                )
            )
            await conn.execute(text("ANALYZE media_fts_map"))

        await conn.execute(
            text(
                "CREATE TRIGGER IF NOT EXISTS trg_media_fts_insert "
                "AFTER INSERT ON media BEGIN "
                "INSERT OR IGNORE INTO media_fts_map(rating_key, server_id) "
                "VALUES (NEW.rating_key, NEW.server_id); "
                "DELETE FROM media_fts WHERE rowid = ("
                "SELECT fts_rowid FROM media_fts_map "
                "WHERE rating_key = NEW.rating_key AND server_id = NEW.server_id"
                "); "
                "INSERT INTO media_fts(rowid, rating_key, server_id, title, genres) "
                "SELECT fts_rowid, NEW.rating_key, NEW.server_id, "
                "COALESCE(NEW.title, ''), COALESCE(NEW.genres, '') "
                "FROM media_fts_map "
                "WHERE rating_key = NEW.rating_key AND server_id = NEW.server_id; "
                "END"
            )
        )
        await conn.execute(
            text(
                "CREATE TRIGGER IF NOT EXISTS trg_media_fts_update "
                "AFTER UPDATE OF title, genres ON media "
                "WHEN (NEW.title IS NOT OLD.title OR NEW.genres IS NOT OLD.genres) BEGIN "
                "INSERT OR IGNORE INTO media_fts_map(rating_key, server_id) "
                "VALUES (NEW.rating_key, NEW.server_id); "
                "DELETE FROM media_fts WHERE rowid = ("
                "SELECT fts_rowid FROM media_fts_map "
                "WHERE rating_key = NEW.rating_key AND server_id = NEW.server_id"
                "); "
                "INSERT INTO media_fts(rowid, rating_key, server_id, title, genres) "
                "SELECT fts_rowid, NEW.rating_key, NEW.server_id, "
                "COALESCE(NEW.title, ''), COALESCE(NEW.genres, '') "
                "FROM media_fts_map "
                "WHERE rating_key = NEW.rating_key AND server_id = NEW.server_id; "
                "END"
            )
        )
        await conn.execute(
            text(
                "CREATE TRIGGER IF NOT EXISTS trg_media_fts_delete "
                "AFTER DELETE ON media "
                "WHEN NOT EXISTS ("
                "SELECT 1 FROM media "
                "WHERE rating_key = OLD.rating_key AND server_id = OLD.server_id"
                ") BEGIN "
                "DELETE FROM media_fts WHERE rowid = ("
                "SELECT fts_rowid FROM media_fts_map "
                "WHERE rating_key = OLD.rating_key AND server_id = OLD.server_id"
                "); "
                "DELETE FROM media_fts_map "
                "WHERE rating_key = OLD.rating_key AND server_id = OLD.server_id; "
                "END"
            )
        )


async def _migration_034_retention_indexes(engine: AsyncEngine) -> None:
    """Lot 7 (T7.4): standalone indexes for nightly retention sweeps.

    `scrape_cache(fetched_at)` avoids full table scans + temp B-tree sorts when
    evicting oldest entries above `SCRAPE_CACHE_MAX_ENTRIES`.
    `metadata_edits(at_ms)` avoids full table scans during `purge_old_edits`.
    """
    async with engine.begin() as conn:
        await conn.execute(
            text("CREATE INDEX IF NOT EXISTS ix_scrape_cache_v1_fetched_at ON scrape_cache (fetched_at)")
        )
        await conn.execute(
            text("CREATE INDEX IF NOT EXISTS ix_metadata_edits_at_ms ON metadata_edits (at_ms)")
        )


async def _migration_035_create_jellyfin_tables(engine: AsyncEngine) -> None:
    """Create Jellyfin download-source tables: jellyfin_server, jellyfin_media_item, jellyfin_sync_status."""
    logger.info("Migration 035: Creating jellyfin_server/jellyfin_media_item/jellyfin_sync_status tables")

    async with engine.begin() as conn:
        try:
            await conn.execute(text("""
                CREATE TABLE IF NOT EXISTS jellyfin_server (
                    id TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    base_url TEXT NOT NULL,
                    username TEXT NOT NULL,
                    password TEXT,
                    access_token TEXT,
                    user_id TEXT,
                    is_reachable INTEGER NOT NULL DEFAULT 0,
                    from_env INTEGER NOT NULL DEFAULT 0,
                    last_synced_at BIGINT,
                    last_sync_error TEXT,
                    created_at BIGINT NOT NULL,
                    updated_at BIGINT NOT NULL
                )
            """))

            await conn.execute(text("""
                CREATE TABLE IF NOT EXISTS jellyfin_media_item (
                    server_id TEXT NOT NULL,
                    rating_key TEXT NOT NULL,
                    jellyfin_item_id TEXT,
                    type TEXT NOT NULL,
                    title TEXT NOT NULL,
                    year INTEGER,
                    parent_rating_key TEXT,
                    grandparent_rating_key TEXT,
                    series_title TEXT,
                    parent_index INTEGER,
                    "index" INTEGER,
                    imdb_id TEXT,
                    tmdb_id TEXT,
                    tvdb_id TEXT,
                    unification_id TEXT,
                    genres TEXT,
                    added_at BIGINT,
                    height INTEGER,
                    width INTEGER,
                    video_codec TEXT,
                    audio_codec TEXT,
                    container TEXT,
                    bitrate INTEGER,
                    media_source_id TEXT,
                    source_name TEXT,
                    audio_langs TEXT,
                    sub_langs TEXT,
                    part_size BIGINT,
                    duration_ms BIGINT,
                    synced_at BIGINT NOT NULL,
                    PRIMARY KEY (server_id, rating_key)
                )
            """))

            for idx_sql in [
                "CREATE INDEX IF NOT EXISTS ix_jellyfin_item_type_unif ON jellyfin_media_item(type, unification_id)",
                "CREATE INDEX IF NOT EXISTS ix_jellyfin_item_show ON jellyfin_media_item(server_id, grandparent_rating_key)",
                "CREATE INDEX IF NOT EXISTS ix_jellyfin_item_type_added ON jellyfin_media_item(type, added_at)",
                "CREATE INDEX IF NOT EXISTS ix_jellyfin_item_type_title ON jellyfin_media_item(type, title)",
            ]:
                await conn.execute(text(idx_sql))

            await conn.execute(text("""
                CREATE TABLE IF NOT EXISTS jellyfin_sync_status (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    state TEXT NOT NULL DEFAULT 'idle',
                    started_at BIGINT,
                    finished_at BIGINT,
                    error TEXT
                )
            """))

            logger.info("Migration 035: jellyfin_server/jellyfin_media_item/jellyfin_sync_status tables created")
        except Exception as e:
            logger.warning("Migration 035: tables may already exist: %s", e)

        # Additive columns for stream language/source metadata on existing DBs
        for col_name in ("source_name", "audio_langs", "sub_langs"):
            if not await _column_exists(conn, "jellyfin_media_item", col_name):
                try:
                    await conn.execute(
                        text(f"ALTER TABLE jellyfin_media_item ADD COLUMN {col_name} TEXT")
                    )
                except Exception as e:
                    logger.warning("Migration 035: add column %s skipped: %s", col_name, e)
