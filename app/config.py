import os
import logging
import re
import uuid
from pathlib import Path
from dotenv import load_dotenv

load_dotenv()

logger = logging.getLogger("plexhub.config")


def _env_flag_default_true(env_var: str) -> bool:
    """True unless the variable is EXPLICITLY false/0/no/off.

    A mistyped, empty (`FOO=` injected by an `env_file`) or unknown value must never switch a
    production safety feature off silently — the opposite of the usual `in ("true", "1")` idiom,
    used here only for a flag whose "off" state kills every background job."""
    return os.getenv(env_var, "true").strip().lower() not in ("false", "0", "no", "off")


def _safe_int(env_var: str, default: int) -> int:
    """Parse env var as int with safe fallback and clear error message."""
    raw = os.getenv(env_var, str(default))
    try:
        return int(raw)
    except (ValueError, TypeError):
        logger.warning(f"Invalid integer for {env_var}={raw!r}, using default {default}")
        return default


def _safe_float(env_var: str, default: float) -> float:
    """Parse env var as float with safe fallback and clear error message."""
    raw = os.getenv(env_var, str(default))
    try:
        return float(raw)
    except (ValueError, TypeError):
        logger.warning(f"Invalid float for {env_var}={raw!r}, using default {default}")
        return default


DEFAULT_SCRAPE_ALLOWED_LANGUAGES = ("fr-FR", "en-US")
_LANGUAGE_TAG_RE = re.compile(r"[a-z]{2}-[A-Z]{2}")


def parse_language_list(raw: str | None) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Split a comma-separated list of ``xx-XX`` tags into ``(valid, invalid)``.

    Elements are stripped, empty ones skipped silently, duplicates dropped
    (first occurrence wins, order kept). Pure: callers decide what to log."""
    valid: list[str] = []
    invalid: list[str] = []
    for item in (raw or "").split(","):
        item = item.strip()
        if not item:
            continue
        if _LANGUAGE_TAG_RE.fullmatch(item) is None:
            invalid.append(item)
        elif item not in valid:
            valid.append(item)
    return tuple(valid), tuple(invalid)


class Settings:
    TMDB_API_KEY: str = os.getenv("TMDB_API_KEY", "")
    # OMDb (imdb-id consistency validator) — separate provider/key from TMDB,
    # used to cross-check imdb_id resolutions. "" = validator disabled.
    OMDB_API_KEY: str = os.getenv("OMDB_API_KEY", "")
    # User's plan = 100k requests/day; default keeps margin, env-overridable.
    OMDB_DAILY_LIMIT: int = _safe_int("OMDB_DAILY_LIMIT", 95000)
    AI_API_KEY: str = os.getenv("AI_API_KEY", "")

    # Admin web UI (/admin) — HTTP Basic Auth, separate from the X-API-Key
    # backend secret. Browser-friendly (custom headers can't be sent on a
    # navigation). When ADMIN_PASSWORD is empty the UI is fail-closed (503).
    ADMIN_USERNAME: str = os.getenv("ADMIN_USERNAME", "admin")
    ADMIN_PASSWORD: str = os.getenv("ADMIN_PASSWORD", "")

    # /metrics — HTTP Basic Auth, dedicated secret (AUDIT-P2-001 / CR-S02,
    # ADR 0004 §Décision 3). Prometheus speaks `basic_auth:` natively, so this
    # mirrors verify_admin_basic_auth rather than reusing X-API-Key — same
    # rationale as DAV_USERNAME/DAV_PASSWORD for rclone. Deliberately its own
    # secret pair, separate from ADMIN_* (a compromised scraper must not open
    # the admin UI) and from AI_API_KEY. Fail-closed by default: an empty
    # METRICS_PASSWORD 503s /metrics, exactly like ADMIN_PASSWORD/DAV_PASSWORD.
    METRICS_USERNAME: str = os.getenv("METRICS_USERNAME", "plexhub-metrics")
    METRICS_PASSWORD: str = os.getenv("METRICS_PASSWORD", "")
    # Explicit escape hatch (default false = safe): lets an operator deploy
    # before reconfiguring their Prometheus scraper's basic_auth, or roll back
    # if needed. When true, /metrics stays open with NO credential check and
    # boot logs a WARNING naming the debt — never silent. See
    # docs/plans/2026-07-26-refacto-audit-v1-plan.md §7.1 for the operator
    # migration procedure.
    METRICS_PUBLIC: bool = os.getenv("METRICS_PUBLIC", "false").lower() in ("true", "1", "yes")

    # TV pairing (device-flow) — Mission 18
    # Optional explicit Fernet key (urlsafe base64, 32 bytes) for payload
    # encryption at rest. When empty, a key is derived from AI_API_KEY.
    # When neither is set, tv-auth endpoints return 503.
    TV_AUTH_ENCRYPTION_KEY: str = os.getenv("TV_AUTH_ENCRYPTION_KEY", "")
    TV_AUTH_TTL_SECONDS: int = _safe_int("TV_AUTH_TTL_SECONDS", 900)  # 15 min

    # Rate-limit / flood cap on the UNAUTHENTICATED POST /api/tv-auth/start
    # endpoint (AUDIT-P2-004 / CR-S05, S4.2) — see app/utils/rate_limit.py's
    # module docstring for the full doctrine. Deliberately narrow in scope:
    # NO global API rate limiter (PlexHubTV polls several authenticated
    # endpoints on a legitimate schedule; a blanket limiter risks throttling
    # that). Generic X-API-Key/Basic-Auth brute-force protection is
    # delegated to the WAF/ingress (same doctrine already documented for
    # /dav, CLAUDE.md §9 piège 18b) — this repo does not attempt it.
    # Per-client-IP request-rate cap: max calls per rolling window.
    TV_AUTH_START_RATE_LIMIT_MAX: int = _safe_int("TV_AUTH_START_RATE_LIMIT_MAX", 5)
    TV_AUTH_START_RATE_LIMIT_WINDOW_SECONDS: int = _safe_int(
        "TV_AUTH_START_RATE_LIMIT_WINDOW_SECONDS", 60
    )
    # In-process, per-apparent-IP APPROXIMATION of "sessions this client
    # started that haven't expired yet" (window = TV_AUTH_TTL_SECONDS,
    # deliberately an over-count — see rate_limit.py). <=0 disables this
    # specific check.
    TV_AUTH_PENDING_SESSIONS_CAP_PER_IP: int = _safe_int(
        "TV_AUTH_PENDING_SESSIONS_CAP_PER_IP", 20
    )
    # THE real bound on unauthenticated table growth: a DB-authoritative
    # COUNT(status='pending') ceiling, GLOBAL (not per-IP) — correct even if
    # client identification above is fully spoofed. <=0 disables the cap
    # (not recommended).
    TV_AUTH_PENDING_SESSIONS_CAP: int = _safe_int("TV_AUTH_PENDING_SESSIONS_CAP", 500)

    # Lot 10 sous-lot B — rate limit of the PUBLIC pairing page
    # GET /api/tv-auth/approve (static HTML, no DB access): per-client-IP cap,
    # max requests per rolling window. <=0 disables it.
    TV_AUTH_APPROVE_PAGE_RATE_LIMIT_MAX: int = _safe_int(
        "TV_AUTH_APPROVE_PAGE_RATE_LIMIT_MAX", 30
    )
    TV_AUTH_APPROVE_PAGE_RATE_LIMIT_WINDOW_SECONDS: int = _safe_int(
        "TV_AUTH_APPROVE_PAGE_RATE_LIMIT_WINDOW_SECONDS", 60
    )

    # Xtream credential encryption at rest (CR-S03) — see
    # app/utils/crypto_fields.py for full key-resolution semantics.
    # Optional explicit Fernet key (urlsafe base64, 32 bytes) used to encrypt
    # XtreamAccount.password at rest. When empty, a key is derived from
    # AI_API_KEY (domain-separated from the tv-auth derivation above). When
    # neither is set, passwords are stored in PLAINTEXT (fail-open — see
    # crypto_fields.py docstring) rather than breaking account creation/sync.
    XTREAM_ENCRYPTION_KEY: str = os.getenv("XTREAM_ENCRYPTION_KEY", "")
    AI_EMBED_CACHE_DIR: str = os.getenv("AI_EMBED_CACHE_DIR", "")
    AI_EMBED_MODEL: str = os.getenv("AI_EMBED_MODEL", "")
    DATA_DIR: Path = Path(os.getenv("DATA_DIR", "./data"))
    LOG_DIR: Path = Path(os.getenv("LOG_DIR", "./logs"))
    DB_PATH: Path
    SYNC_INTERVAL_HOURS: int = _safe_int("SYNC_INTERVAL_HOURS", 6)
    ENRICHMENT_DAILY_LIMIT: int = _safe_int("ENRICHMENT_DAILY_LIMIT", 50000)
    HEALTH_CHECK_BATCH_SIZE: int = _safe_int("HEALTH_CHECK_BATCH_SIZE", 1000)

    # Stream Validation
    STREAM_VALIDATION_ENABLED: bool = os.getenv("STREAM_VALIDATION_ENABLED", "true").lower() in ("true", "1", "yes")
    STREAM_VALIDATION_CONCURRENCY: int = _safe_int("STREAM_VALIDATION_CONCURRENCY", 20)
    STREAM_VALIDATION_TIMEOUT: int = _safe_int("STREAM_VALIDATION_TIMEOUT", 15)
    STREAM_BROKEN_THRESHOLD: int = _safe_int("STREAM_BROKEN_THRESHOLD", 3)
    STREAM_VALIDATION_RECHECK_HOURS: int = _safe_int("STREAM_VALIDATION_RECHECK_HOURS", 24)
    STREAM_FILTER_BROKEN: bool = os.getenv("STREAM_FILTER_BROKEN", "true").lower() in ("true", "1", "yes")

    # Provider outage (M025) — a whole Xtream provider being down for several
    # consecutive validation runs, as opposed to individual broken streams.
    # ACCOUNT_OUTAGE_STRIKES: consecutive tripped validation runs (circuit
    # breaker: >=90% failures over >=10 checks) before the account's media are
    # hidden from the app's /api/media reads. With a long SYNC_INTERVAL_HOURS
    # the default of 3 means "down for several days", never a blip.
    # ACCOUNT_OUTAGE_MASK_ENABLED: kill switch — false still counts strikes,
    # logs and exports the metric, but hides nothing.
    # NB: neither ever touches `is_active` / `is_broken`, so the generated
    # Plex/Jellyfin library is never purged by an outage.
    ACCOUNT_OUTAGE_STRIKES: int = _safe_int("ACCOUNT_OUTAGE_STRIKES", 3)
    ACCOUNT_OUTAGE_MASK_ENABLED: bool = os.getenv(
        "ACCOUNT_OUTAGE_MASK_ENABLED", "true"
    ).lower() in ("true", "1", "yes")

    PLEX_LIBRARY_DIR: str = os.getenv("PLEX_LIBRARY_DIR", "")
    # AUDIT-P6-006: `write_file`/`download_image` (plex_generator/storage.py)
    # preserve any existing generated file forever — a `.nfo` is never
    # refreshed after a re-enrichment (new OMDb notes, ids corrected by
    # validate_id_consistency, blended display_rating...). Opt-in refresh:
    # when true, NFO files ARE rewritten on the next generation even if they
    # already exist. Images are NEVER affected by this flag (posters/fanart
    # hand-retouched with Tiny Media Manager are out of scope by design).
    # Default false = strictly unchanged behaviour; also settable per-request
    # via `forceRefreshMetadata` on POST /api/plex/generate (see api/plex.py).
    PLEX_FORCE_REFRESH_METADATA: bool = os.getenv(
        "PLEX_FORCE_REFRESH_METADATA", "false"
    ).lower() in ("true", "1", "yes")

    # DB backups (online sqlite .backup snapshots)
    BACKUP_ENABLED: bool = os.getenv("BACKUP_ENABLED", "true").lower() in ("true", "1", "yes")
    # Lot B2 (ADR 0012 D2.4): "false" = throwaway TEST instance — no master election
    # (no `fcntl`, so it also boots on Windows), no scheduler, no boot pipeline, no
    # download worker, no Plex reap. Default "true": production is unchanged.
    BACKGROUND_JOBS_ENABLED: bool = _env_flag_default_true("BACKGROUND_JOBS_ENABLED")
    BACKUP_DIR: Path = Path(os.getenv("BACKUP_DIR", "./data/backups"))
    BACKUP_RETENTION_DAYS: int = _safe_int("BACKUP_RETENTION_DAYS", 7)
    BACKUP_HOUR: int = _safe_int("BACKUP_HOUR", 4)  # daily cron hour

    # Bulk EPG sync (Lot 10 sub-lot D, FR-BE-222, ADR 0006) — pulls each active
    # Xtream account's XMLTV (`xmltv.php`) into `epg_entries` so the TV's
    # "now playing" seed is warm instead of filled channel-by-channel on demand.
    # NO-OP BY DEFAULT (same convention as DAV_ENABLED / the backups): the cron
    # is not even registered until the operator sets EPG_SYNC_ENABLED=true.
    # Master-only like every other cron. Measure on a prod-scale copy BEFORE
    # enabling in production (docs/architecture/adr/0006-epg-sync-en-masse.md).
    EPG_SYNC_ENABLED: bool = os.getenv("EPG_SYNC_ENABLED", "false").lower() in ("true", "1", "yes")
    EPG_SYNC_INTERVAL_HOURS: int = _safe_int("EPG_SYNC_INTERVAL_HOURS", 6)
    # Retained window [now - PAST, now + FUTURE]: a programme is kept when it
    # OVERLAPS the window (so a film that started 2 h ago and is still airing is
    # kept even with PAST=1). Wider = more rows written per run.
    EPG_SYNC_PAST_HOURS: int = _safe_int("EPG_SYNC_PAST_HOURS", 1)
    EPG_SYNC_FUTURE_HOURS: int = _safe_int("EPG_SYNC_FUTURE_HOURS", 12)
    # Hard ceilings per account and per run: decompressed XMLTV bytes streamed
    # to a temp file (default 256 MiB) and rows written (default 500 000).
    # Hitting the byte cap FAILS that account (a truncated XML is not parseable);
    # hitting the programme cap stops that account cleanly (partial, reported).
    EPG_SYNC_MAX_BYTES: int = _safe_int("EPG_SYNC_MAX_BYTES", 256 * 1024 * 1024)
    EPG_SYNC_MAX_PROGRAMMES: int = _safe_int("EPG_SYNC_MAX_PROGRAMMES", 500_000)
    # Rows per write transaction: small on purpose, so the single SQLite writer
    # is never held for long while the pipeline / the API also write. Capped at
    # 2000 in the service (9 bound values per row; ~3 600 rows would exceed
    # SQLite's 32 766-variable limit and fail every batch).
    EPG_SYNC_BATCH_SIZE: int = _safe_int("EPG_SYNC_BATCH_SIZE", 500)
    # Pause between two batches (ms). 0 = just yield to the event loop. The XML
    # parsing thread shares the GIL with the loop (measured: API reads 2-4x
    # slower while it parses), so on the 1-CPU container a few ms of pause
    # trades sync duration for API latency -- tune only from a prod-scale
    # measurement.
    EPG_SYNC_BATCH_PAUSE_MS: int = _safe_int("EPG_SYNC_BATCH_PAUSE_MS", 0)
    # Wall-clock ceiling for ONE XMLTV download attempt (seconds).
    EPG_SYNC_DOWNLOAD_TIMEOUT_SECONDS: int = _safe_int("EPG_SYNC_DOWNLOAD_TIMEOUT_SECONDS", 600)

    # Notifications (Webhook / Discord) — Lot 8 (T8.1)
    NOTIFY_ENABLED: bool = os.getenv("NOTIFY_ENABLED", "false").lower() in ("true", "1", "yes")
    NOTIFY_WEBHOOK_URL: str = os.getenv("NOTIFY_WEBHOOK_URL", "")
    NOTIFY_EVENTS: str = os.getenv("NOTIFY_EVENTS", "outage,download,backup")
    NOTIFY_COOLDOWN_SECONDS: int = _safe_int("NOTIFY_COOLDOWN_SECONDS", 300)

    CORS_ORIGINS: list[str] = [
        o.strip() for o in os.getenv("CORS_ORIGINS", "").split(",") if o.strip()
    ]
    # Trusted reverse-proxy / tunnel peer IPs allowed to supply
    # CF-Connecting-IP / X-Forwarded-For (CR-S08). Untrusted peers cannot spoof.
    TRUSTED_PROXY_IPS: set[str] = {
        ip.strip()
        for ip in os.getenv("TRUSTED_PROXY_IPS", "127.0.0.1,::1,testclient").split(",")
        if ip.strip()
    }
    BASIC_AUTH_FAIL_RATE_LIMIT_MAX: int = _safe_int("BASIC_AUTH_FAIL_RATE_LIMIT_MAX", 10)
    BASIC_AUTH_FAIL_RATE_LIMIT_WINDOW_SECONDS: int = _safe_int("BASIC_AUTH_FAIL_RATE_LIMIT_WINDOW_SECONDS", 60)
    TV_AUTH_STATUS_RATE_LIMIT_MAX: int = _safe_int("TV_AUTH_STATUS_RATE_LIMIT_MAX", 120)
    TV_AUTH_APPROVE_RATE_LIMIT_MAX: int = _safe_int("TV_AUTH_APPROVE_RATE_LIMIT_MAX", 30)
    TV_AUTH_COMPLETE_RATE_LIMIT_MAX: int = _safe_int("TV_AUTH_COMPLETE_RATE_LIMIT_MAX", 30)
    TMDB_LANGUAGE: str = os.getenv("TMDB_LANGUAGE", "fr-FR")

    # Ollama LLM (gemma4 via khoj-ollama)
    OLLAMA_URL: str = os.getenv("OLLAMA_URL", "http://khoj-ollama:11434")
    OLLAMA_MODEL: str = os.getenv("OLLAMA_MODEL", "gemma4:e4b")

    # AI subtitle translation
    SUBTITLE_CHUNK_CUES: int = _safe_int("SUBTITLE_CHUNK_CUES", 20)          # cues per LLM call
    SUBTITLE_CONCURRENCY: int = _safe_int("SUBTITLE_CONCURRENCY", 4)         # max concurrent LLM calls
    SUBTITLE_MAX_CUES: int = _safe_int("SUBTITLE_MAX_CUES", 3000)            # reject above (413); long film ≈ 2500 cues
    SUBTITLE_MAX_BYTES: int = _safe_int("SUBTITLE_MAX_BYTES", 2000000)       # ~2 MB, reject above (413)
    SUBTITLE_PER_CHUNK_TIMEOUT: int = _safe_int("SUBTITLE_PER_CHUNK_TIMEOUT", 120)  # seconds per chunk
    SUBTITLE_TOTAL_TIMEOUT: int = _safe_int("SUBTITLE_TOTAL_TIMEOUT", 600)   # whole-request deadline (seconds)
    SUBTITLE_CACHE_RETENTION_DAYS: int = _safe_int("SUBTITLE_CACHE_RETENTION_DAYS", 30)  # 0 = keep forever

    # Xtream account auto-provisioning from env
    XTREAM_BASE_URL: str = os.getenv("XTREAM_BASE_URL", "")
    XTREAM_PORT: int = _safe_int("XTREAM_PORT", 80)
    XTREAM_USERNAME: str = os.getenv("XTREAM_USERNAME", "")
    XTREAM_PASSWORD: str = os.getenv("XTREAM_PASSWORD", "")
    # Some providers sit behind Cloudflare, which 403-blocks the default
    # python-httpx User-Agent. Send a real media-player UA on every request
    # to the provider (player_api.php and stream validation alike).
    XTREAM_USER_AGENT: str = os.getenv("XTREAM_USER_AGENT", "VLC/3.0.20 LibVLC/3.0.20")

    # Adult / X-rated content tagging.
    # Movies whose Xtream category name matches one of ADULT_CATEGORY_KEYWORDS
    # (or whose category_id is in ADULT_CATEGORY_IDS) are flagged is_adult,
    # get content_rating forced to ADULT_CONTENT_RATING (NFO <mpaa>), and are
    # prefixed in the API title (see api/media.py / schemas.py).
    ADULT_CONTENT_RATING: str = os.getenv("ADULT_CONTENT_RATING", "XXX")
    ADULT_CATEGORY_KEYWORDS: list[str] = [
        kw.strip().lower()
        for kw in os.getenv(
            "ADULT_CATEGORY_KEYWORDS", "adult,xxx,+18,18+,porn,porno,x-rated"
        ).split(",")
        if kw.strip()
    ]
    ADULT_CATEGORY_IDS: list[str] = [
        cid.strip()
        for cid in os.getenv("ADULT_CATEGORY_IDS", "").split(",")
        if cid.strip()
    ]

    # Physical media download (feature "Télécharger") — separate from
    # PLEX_LIBRARY_DIR; the .strm catalogue is untouched by this feature.
    # docs/20-impl-media-download.md §2. "" = feature disabled (config guard
    # in download_service.enqueue_selection / download_worker.run_drain_loop).
    DOWNLOAD_DIR: str = os.getenv("DOWNLOAD_DIR", "")
    # Optional per-library target directories (when set, Movies/, Series/, and
    # Anime/ relative dest_paths are confined under these directories instead of
    # DOWNLOAD_DIR). "" = fall back to DOWNLOAD_DIR.
    DOWNLOAD_MOVIES_DIR: str = os.getenv("DOWNLOAD_MOVIES_DIR", "").strip()
    DOWNLOAD_SERIES_DIR: str = os.getenv("DOWNLOAD_SERIES_DIR", "").strip()
    DOWNLOAD_ANIME_DIR: str = os.getenv("DOWNLOAD_ANIME_DIR", "").strip()
    DOWNLOAD_CONCURRENCY: int = _safe_int("DOWNLOAD_CONCURRENCY", 1)
    DOWNLOAD_CHUNK_BYTES: int = _safe_int("DOWNLOAD_CHUNK_BYTES", 1_048_576)        # 1 MiB
    DOWNLOAD_MAX_RETRIES: int = _safe_int("DOWNLOAD_MAX_RETRIES", 3)               # transient auto-retries
    DOWNLOAD_MIN_FREE_DISK_MB: int = _safe_int("DOWNLOAD_MIN_FREE_DISK_MB", 2048)  # préflight, see download_service.check_free_disk_space (<=0 disables)
    DOWNLOAD_POLL_INTERVAL: int = _safe_int("DOWNLOAD_POLL_INTERVAL", 2)           # worker drain poll (s)
    DOWNLOAD_CONNECT_TIMEOUT: int = _safe_int("DOWNLOAD_CONNECT_TIMEOUT", 30)      # httpx connect (s)
    DOWNLOAD_READ_TIMEOUT: int = _safe_int("DOWNLOAD_READ_TIMEOUT", 120)           # httpx read/chunk (s)
    # Max HTTP redirects a download will follow. Xtream stream URLs legitimately
    # 302 to a CDN host, so downloads must follow — but each hop's target is
    # verified to resolve to a PUBLIC IP first (DL-01 SSRF guard). Set to 0 to
    # restore the old strict behaviour (any 3xx = permanent failure).
    DOWNLOAD_MAX_REDIRECTS: int = _safe_int("DOWNLOAD_MAX_REDIRECTS", 5)
    # Optional target language (e.g. "fr") for best-effort post-download
    # subtitle translation into a `.<lang>.srt` sidecar. "" = disabled.
    DOWNLOAD_AUTO_SUBTITLES_LANG: str = os.getenv("DOWNLOAD_AUTO_SUBTITLES_LANG", "").strip()
    # Per-source ceiling for the unified "Téléchargements" screen's in-memory
    # cross-catalogue merge (Xtream + Plex). Beyond this a source's window is
    # truncated and the UI says so (never a silent cap). The admin screen is
    # search/genre-driven in practice, so the default is comfortable.
    UNIFIED_DOWNLOAD_MERGE_CAP: int = _safe_int("UNIFIED_DOWNLOAD_MERGE_CAP", 5000)

    # Plex shared-servers download source (feature "Télécharger Plex").
    # "" = feature disabled (no plex.tv discovery, no catalogue sync). The
    # per-server accessTokens fetched from plex.tv are stored encrypted
    # (PlexServer.access_token, EncryptedString). Isolated from the `media`
    # table — Plex items never enter the Android API / .strm generation.
    PLEX_ACCOUNT_TOKEN: str = os.getenv("PLEX_ACCOUNT_TOKEN", "")
    PLEX_PROBE_TIMEOUT: int = _safe_int("PLEX_PROBE_TIMEOUT", 5)          # per-connection probe (s)
    PLEX_SYNC_INTERVAL_HOURS: int = _safe_int("PLEX_SYNC_INTERVAL_HOURS", 0)  # 0 = no periodic cron (manual only)
    # Opt-in HLS transcode + ffmpeg remux fallback when a Plex share rejects
    # both `?download=1` and direct-play with HTTP 403 (transcode-only shares).
    PLEX_HLS_FALLBACK_ENABLED: bool = (
        os.getenv("PLEX_HLS_FALLBACK_ENABLED", "false").strip().lower() in ("1", "true", "yes", "on")
    )
    # Stable UUID sent as X-Plex-Client-Identifier to plex.tv. Resolved in
    # __init__: explicit env value wins; otherwise read/generate-and-persist
    # a uuid4 under DATA_DIR/plex_client_id so it survives restarts (plex.tv
    # ties resource visibility to this identifier). Class attribute below is
    # only for typing/defaults — the real value is always set in __init__.
    PLEX_CLIENT_IDENTIFIER: str = ""

    # --- Serveurs Jellyfin (source de téléchargement unifiée) ----------------
    # Serveur Jellyfin par défaut auto-seedé au démarrage. Les identifiants sont
    # chiffrés en base (EncryptedString) et ne sont jamais loggés ni exposés.
    # Supporte JELLYFIN_SERVEUR (principal) et JELLYFIN_SERVER (alias).
    JELLYFIN_SERVEUR: str = (os.getenv("JELLYFIN_SERVEUR") or os.getenv("JELLYFIN_SERVER", "")).strip()
    JELLYFIN_USER: str = os.getenv("JELLYFIN_USER", "").strip()
    JELLYFIN_PASSWORD: str = os.getenv("JELLYFIN_PASSWORD", "")
    JELLYFIN_PROBE_TIMEOUT: int = _safe_int("JELLYFIN_PROBE_TIMEOUT", 10)
    JELLYFIN_SYNC_INTERVAL_HOURS: int = _safe_int("JELLYFIN_SYNC_INTERVAL_HOURS", 0)

    # --- Base locale de métadonnées (/api/meta/*) ----------------------------
    # Opt-in (défaut false) : désactivé, toutes les routes /api/meta/* répondent
    # 503 (fail-closed, même convention que DAV) et aucun job de synchro n'est
    # planifié.
    META_LOCAL_ENABLED: bool = (
        os.getenv("META_LOCAL_ENABLED", "false").strip().lower() in ("1", "true", "yes", "on")
    )
    # Limite par clé API (fenêtre glissante 60 s) sur /api/meta/* ; <= 0 désactive.
    META_RATE_LIMIT_PER_MINUTE: int = _safe_int("META_RATE_LIMIT_PER_MINUTE", 300)
    # Taille max d'un dump téléchargé par la synchro (IMDb/TMDb/anime) ; abandon au-delà.
    META_SYNC_MAX_DOWNLOAD_MB: int = _safe_int("META_SYNC_MAX_DOWNLOAD_MB", 1024)
    # Taille max du JSON anime-offline-database (chargé entièrement en mémoire).
    META_ANIME_MAX_JSON_MB: int = _safe_int("META_ANIME_MAX_JSON_MB", 128)
    META_LOCAL_SYNC_INTERVAL_HOURS: int = _safe_int("META_LOCAL_SYNC_INTERVAL_HOURS", 24)
    META_IMDB_INCLUDE_EPISODES: bool = (
        os.getenv("META_IMDB_INCLUDE_EPISODES", "false").strip().lower() in ("1", "true", "yes", "on")
    )
    META_IMDB_AKAS_REGIONS: str = os.getenv("META_IMDB_AKAS_REGIONS", "FR,US,GB,CA,BE,CH,JP").strip()
    # Backend v2 (TMDb library details & FR/US certifications)
    META_TMDB_DETAIL_BATCH_SIZE: int = _safe_int("META_TMDB_DETAIL_BATCH_SIZE", 2000)
    META_TMDB_DETAIL_TTL_DAYS: int = _safe_int("META_TMDB_DETAIL_TTL_DAYS", 30)
    # Per-provider budget (seconds) of GET /api/meta/detail for cached proxies
    # (OMDb, TVDB, Fanart, TVmaze, Jikan, AniList), run concurrently.
    META_DETAIL_PROVIDER_TIMEOUT_S: float = _safe_float("META_DETAIL_PROVIDER_TIMEOUT_S", 4.0)
    # Jikan (MyAnimeList unofficial API) is often unreachable/rate-limited and adds
    # multi-second latency for marginal value when AniList is already enabled.
    META_JIKAN_ENABLED: bool = (
        os.getenv("META_JIKAN_ENABLED", "false").strip().lower() in ("1", "true", "yes", "on")
    )
    # Plan B3/B4/B6: Seasons endpoint, batch resolve concurrency, background tmdb_details prefetch.
    META_SEASONS_ENABLED: bool = _env_flag_default_true("META_SEASONS_ENABLED")
    META_DETAILS_PREFETCH_ENABLED: bool = _env_flag_default_true("META_DETAILS_PREFETCH_ENABLED")
    META_DETAILS_PREFETCH_MAX_QUEUE: int = _safe_int("META_DETAILS_PREFETCH_MAX_QUEUE", 5000)
    META_DETAILS_PREFETCH_INTERVAL_S: float = _safe_float("META_DETAILS_PREFETCH_INTERVAL_S", 0.15)
    META_RESOLVE_BATCH_CONCURRENCY: int = _safe_int("META_RESOLVE_BATCH_CONCURRENCY", 8)
    # Backend v3 (Anime offline DB, TVmaze full index, TVDB/OMDb/Fanart cached proxies)
    META_ANIME_SYNC_INTERVAL_HOURS: int = _safe_int("META_ANIME_SYNC_INTERVAL_HOURS", 168)
    META_TVMAZE_SYNC_INTERVAL_HOURS: int = _safe_int("META_TVMAZE_SYNC_INTERVAL_HOURS", 168)
    META_TVMAZE_MAX_PAGES: int = _safe_int("META_TVMAZE_MAX_PAGES", 500)
    THETVDB_API_KEY: str = os.getenv("THETVDB_API_KEY", "").strip()
    THETVDB_PIN: str = os.getenv("THETVDB_PIN", "").strip()
    FANART_API_KEY: str = os.getenv("FANART_API_KEY", "").strip()

    # Trailer resolution (feature "trailers popup Home pour les médias
    # non-Plex", Lot A) — resolves a YouTube trailer key to a cached local
    # mp4 via yt-dlp, served under /api/media/trailer/*. Unlike DOWNLOAD_DIR
    # (default "" = off), this one defaults ON: `TRAILER_CACHE_DIR` is
    # resolved in __init__ to `DATA_DIR/trailers` when the env var is
    # UNSET, so it rides the already-mounted DATA_DIR volume with no new
    # docker-compose mount needed. Setting `TRAILER_CACHE_DIR=` (empty)
    # explicitly opts out (mirrors DOWNLOAD_DIR's convention).
    TRAILER_CACHE_DIR: str = ""  # resolved in __init__ (depends on DATA_DIR)
    TRAILER_CACHE_MAX_MB: int = _safe_int("TRAILER_CACHE_MAX_MB", 2048)
    # Préflight disk-space guard before starting a yt-dlp download (code
    # review BM-3, motif `DOWNLOAD_MIN_FREE_DISK_MB`). <=0 disables. Lower
    # default than the physical-download feature's 2048 MB: a single
    # trailer is a few tens of MB at most, not a whole movie.
    TRAILER_MIN_FREE_DISK_MB: int = _safe_int("TRAILER_MIN_FREE_DISK_MB", 512)

    # WebDAV virtual filesystem for Plex (see docs/30-ops-plex-webdav.md).
    # Plex ignores .strm files at scan time, so a read-only WebDAV tree is
    # exposed at /dav (rclone-mounted on the same host) presenting Xtream
    # content as regular video files; bytes are relayed on GET with Range
    # pass-through. Additive/feature-gated: DAV_ENABLED=false by default, and
    # even when true /dav fail-closes with 503 until DAV_PASSWORD is set
    # (same fail-closed convention as ADMIN_PASSWORD above).
    DAV_ENABLED: bool = os.getenv("DAV_ENABLED", "false").lower() in ("true", "1", "yes")
    DAV_USERNAME: str = os.getenv("DAV_USERNAME", "plexdav")
    DAV_PASSWORD: str = os.getenv("DAV_PASSWORD", "")
    DAV_MOVIE_LIMIT: int = _safe_int("DAV_MOVIE_LIMIT", 25)    # 0 = unlimited
    DAV_SERIES_LIMIT: int = _safe_int("DAV_SERIES_LIMIT", 5)   # 0 = unlimited
    # csv of account ids; empty = every active account (mirrors DatabaseSource
    # default in app/plex_generator/source.py).
    DAV_ACCOUNT_IDS: list[str] = [
        aid.strip() for aid in os.getenv("DAV_ACCOUNT_IDS", "").split(",") if aid.strip()
    ]
    DAV_INCLUDE_ADULT: bool = os.getenv("DAV_INCLUDE_ADULT", "false").lower() in ("true", "1", "yes")
    DAV_SINGLE_VERSION: bool = os.getenv("DAV_SINGLE_VERSION", "true").lower() in ("true", "1", "yes")
    # A version without a known file_size is excluded — an unknown/wrong size
    # breaks rclone's VFS layer (Content-Length drives its read-ahead/cache).
    DAV_REQUIRE_KNOWN_SIZE: bool = os.getenv("DAV_REQUIRE_KNOWN_SIZE", "true").lower() in ("true", "1", "yes")
    DAV_TREE_TTL_MINUTES: int = _safe_int("DAV_TREE_TTL_MINUTES", 60)
    DAV_UPSTREAM_PER_ACCOUNT: int = _safe_int("DAV_UPSTREAM_PER_ACCOUNT", 1)
    DAV_QUEUE_TIMEOUT_SECONDS: int = _safe_int("DAV_QUEUE_TIMEOUT_SECONDS", 30)
    DAV_RANGE_SHIM: bool = os.getenv("DAV_RANGE_SHIM", "true").lower() in ("true", "1", "yes")
    # Reuse the physical-download HTTP timeouts by default (same upstream
    # class of Xtream provider connections) — independently env-overridable.
    DAV_CONNECT_TIMEOUT: float = _safe_float("DAV_CONNECT_TIMEOUT", float(DOWNLOAD_CONNECT_TIMEOUT))
    DAV_READ_TIMEOUT: float = _safe_float("DAV_READ_TIMEOUT", float(DOWNLOAD_READ_TIMEOUT))
    # Opt-in bounded disk cache for /dav Range probes (first 16 MiB header +
    # last 32 MiB tail) so Plex scans answer locally without holding upstream
    # permits or locking SQLite. "" = disabled.
    DAV_PROBE_CACHE_DIR: str = os.getenv("DAV_PROBE_CACHE_DIR", "").strip()
    DAV_PROBE_CACHE_MAX_MB: int = _safe_int("DAV_PROBE_CACHE_MAX_MB", 2048)

    # Manual scraper (ADR 0005 D9/D11) — `unified_group_service.schedule_rebuild`
    # debounce window: several `apply_candidate` calls in quick succession (a
    # propagate=True fan-out, or an operator working through several rows)
    # coalesce into a single snapshot rebuild per media_type instead of one
    # per write.
    #
    # Raised 5s -> 60s after production use on 2026-09-20: a rebuild is NOT a
    # small write (it reloads every row of the type, re-aggregates ~25k groups
    # and replaces that type's whole snapshot), and an operator scraping
    # interactively applies roughly one identity every 30s — so a 5s window
    # fired a FULL rebuild per media. With SQLite's single writer that rebuild
    # then blocked the NEXT apply, which burned all three `write_with_retry`
    # attempts (one full `busy_timeout=60s` each) and answered 500. A trailing
    # -edge 60s window collapses a whole scraping session into one rebuild,
    # fired once the operator pauses; the snapshot is therefore at most ~1min
    # behind, and browsing falls back to live aggregation meanwhile.
    SCRAPE_REBUILD_DEBOUNCE_SECONDS: float = _safe_float("SCRAPE_REBUILD_DEBOUNCE_SECONDS", 60.0)
    # How many of the top text-scored candidates get their posters downloaded
    # and compared (ADR 0005 D6/D11). The interactive value is higher because
    # an operator is waiting on ONE item and wants the best evidence; the
    # batch value is lower because it multiplies by thousands of items.
    SCRAPE_INTERACTIVE_POSTER_CANDIDATES: int = _safe_int(
        "SCRAPE_INTERACTIVE_POSTER_CANDIDATES", 5,
    )
    SCRAPE_BATCH_POSTER_CANDIDATES: int = _safe_int("SCRAPE_BATCH_POSTER_CANDIDATES", 3)
    # Batch scraper budgets (ADR 0005 D8/D11). The TMDB limit counts REAL
    # HTTP attempts (retries included) made inside the run, via the
    # `tmdb_service.count_requests()` ContextVar tally — NOT the global
    # `real_request_count`, which `enrichment_worker.run()` resets from under
    # us. Hitting either cap ends the run cleanly (`budgetExhausted`), it is
    # never an error.
    SCRAPE_BATCH_TMDB_LIMIT: int = _safe_int("SCRAPE_BATCH_TMDB_LIMIT", 3000)
    SCRAPE_BATCH_MAX_ITEMS: int = _safe_int("SCRAPE_BATCH_MAX_ITEMS", 2000)
    SCRAPE_BATCH_CONCURRENCY: int = _safe_int("SCRAPE_BATCH_CONCURRENCY", 4)
    # Rule B (ADR 0005 D6 `decide`): auto-apply a candidate on the strength of
    # ONE identical poster alone, with no text-safe verdict backing it. OFF by
    # default and it must STAY off until a dry-run's distance histogram has
    # been read on this deployment's real catalogue — a mis-calibrated
    # threshold here mass-applies wrong identities (and locks them).
    SCRAPE_BATCH_POSTER_ONLY_AUTO: bool = os.getenv(
        "SCRAPE_BATCH_POSTER_ONLY_AUTO", "false",
    ).lower() in ("true", "1", "yes")

    # Manual scraper poster-match (ADR 0005 D5/D11) — compares the Xtream
    # poster to TMDB/OMDb candidate posters via dHash/pHash, run through a
    # DEDICATED httpx client (never tmdb_service/omdb_service's, which inject
    # `api_key` on every request — ADR 0005 F2). Thresholds are LOWER =
    # stricter (Hamming distance on 64-bit hashes); "identical" requires both
    # hashes under their threshold, "close" only pHash. Calibrated by the W5
    # dry-run before SCRAPE_BATCH_POSTER_ONLY_AUTO is ever flipped on.
    POSTER_PHASH_IDENTICAL: int = _safe_int("POSTER_PHASH_IDENTICAL", 6)
    POSTER_DHASH_IDENTICAL: int = _safe_int("POSTER_DHASH_IDENTICAL", 10)
    POSTER_PHASH_CLOSE: int = _safe_int("POSTER_PHASH_CLOSE", 12)
    # Candidate poster variants (TMDB images.posters) compared per candidate;
    # distance = MIN over these, with early stop on the first "identical".
    POSTER_MAX_VARIANTS: int = _safe_int("POSTER_MAX_VARIANTS", 10)
    # Hard caps on any single fetched image — a compromised/malicious
    # provider poster URL must not be able to exhaust memory or CPU
    # (decompression-bomb: huge pixel dimensions decode to gigabytes of RAM
    # even from a small file, hence the pixel cap ENFORCED BEFORE Image.load(),
    # never via the global `Image.MAX_IMAGE_PIXELS`).
    POSTER_MAX_BYTES: int = _safe_int("POSTER_MAX_BYTES", 5_242_880)  # 5 MiB
    POSTER_MAX_PIXELS: int = _safe_int("POSTER_MAX_PIXELS", 25_000_000)
    # Total (not per-read) deadline for a single poster fetch — httpx's own
    # timeout only bounds each individual connect/read operation, so a
    # trickling upstream could otherwise hold a concurrency-semaphore slot
    # forever. Wrapped around the whole fetch via `asyncio.wait_for`.
    POSTER_FETCH_TIMEOUT: float = _safe_float("POSTER_FETCH_TIMEOUT", 8.0)
    POSTER_CONCURRENCY: int = _safe_int("POSTER_CONCURRENCY", 8)
    # Dedicated to the CPU-bound Pillow/numpy hashing step (asyncio.
    # to_thread), independent of the network-fetch semaphores above — the
    # one knob that actually bounds concurrent decode/hash memory on a
    # 2GB Docker container regardless of how many fetches are in flight.
    POSTER_HASH_CONCURRENCY: int = _safe_int("POSTER_HASH_CONCURRENCY", 3)
    # Per-host cap for any host OUTSIDE the known image CDNs
    # (image.tmdb.org, m.media-amazon.com) — an Xtream provider poster host
    # is untrusted and shouldn't be hammered concurrently by one search.
    POSTER_PER_HOST_CONCURRENCY: int = _safe_int("POSTER_PER_HOST_CONCURRENCY", 2)
    # A poster whose 32x32 grayscale thumbnail has a standard deviation below
    # this is treated as a flat placeholder ("coming soon" graphics etc.) —
    # never reported "identical" even on a byte-for-byte hash match.
    POSTER_GENERIC_STDDEV: float = _safe_float("POSTER_GENERIC_STDDEV", 8.0)
    # Same pHash seen across this many DISTINCT Xtream poster URLs also marks
    # it generic (a provider reusing one placeholder image across titles).
    POSTER_GENERIC_MIN_REPEAT: int = _safe_int("POSTER_GENERIC_MIN_REPEAT", 5)

    # SSRF guard (CR-S08, app/utils/ssrf.py) — shared by physical downloads,
    # the DAV relay, library image downloads, and stream health-check probes.
    # Comma-separated hostnames explicitly allowed to resolve to a private/
    # loopback/reserved address (operator opt-in for a self-hosted provider
    # that legitimately lives on a private network). Empty (the default) —
    # verified against this deployment's actual provider hosts, all public —
    # means no exception: every private range stays blocked.
    SSRF_ALLOW_PRIVATE_HOSTS: str = os.getenv("SSRF_ALLOW_PRIVATE_HOSTS", "")
    # How long a hostname's public/private DNS verdict is cached, in seconds.
    # A throughput tradeoff for the health-check worker (thousands of probes
    # against a handful of provider hostnames) — NOT a security control; a
    # longer cache widens the DNS-rebinding TOCTOU window documented in
    # app/utils/ssrf.py, it doesn't narrow it. <=0 disables caching entirely.
    SSRF_DNS_CACHE_SECONDS: int = _safe_int("SSRF_DNS_CACHE_SECONDS", 60)

    # Scrape gateway (lot B1, ADR 0009 D2.3 / PRD FR-012, FR-033, FR-034).
    # The config only READS the raw values; the clamping to the documented
    # ranges (TTL success 1..365 d, negative 1..30 d, timeout 5..28 s) lives in
    # the pure functions of app/services/scrape_keys.py — same split as the EPG
    # sync (config reads, the service bounds). These TTLs apply ONLY to the new
    # `scrape_cache` table; the constants of scrape_cache_service and
    # omdb_scrape_cache_service are deliberately left untouched.
    SCRAPE_TTL_SUCCESS_DAYS: int = _safe_int("SCRAPE_TTL_SUCCESS_DAYS", 30)
    SCRAPE_TTL_NEGATIVE_DAYS: int = _safe_int("SCRAPE_TTL_NEGATIVE_DAYS", 3)
    # Per-API-key rate limit over a sliding minute; <= 0 disables it.
    SCRAPE_RATE_LIMIT_PER_MINUTE: int = _safe_int("SCRAPE_RATE_LIMIT_PER_MINUTE", 300)
    # Overall deadline of one gateway request, in seconds.
    SCRAPE_REQUEST_TIMEOUT_SECONDS: int = _safe_int("SCRAPE_REQUEST_TIMEOUT_SECONDS", 25)
    # Languages a gateway client may ask for (comma-separated ``xx-XX`` tags).
    # Every (type, title, year, language) combination is a distinct row of
    # `scrape_cache`: an unbounded set of languages lets an authenticated
    # client grow the table at will (the purge only removes EXPIRED rows).
    # `TMDB_LANGUAGE` is always accepted on top of this list. Invalid elements
    # are ignored (WARNING at boot); an empty list falls back to the default.
    # Parsed by `scrape_keys.allowed_languages()`.
    SCRAPE_ALLOWED_LANGUAGES: str = os.getenv(
        "SCRAPE_ALLOWED_LANGUAGES", ",".join(DEFAULT_SCRAPE_ALLOWED_LANGUAGES),
    )
    SCRAPE_CACHE_MAX_ENTRIES: int = _safe_int("SCRAPE_CACHE_MAX_ENTRIES", 50000)

    # Metadata API (lot B2, ADR 0010 D2.4 / ADR 0011 D2.4). The config only READS
    # the raw values; the clamping (timeout 5..28 s, rate <= 0 disables) lives in
    # app/services/metadata_limits.py, same split as the scrape gateway.
    METADATA_RATE_LIMIT_PER_MINUTE: int = _safe_int("METADATA_RATE_LIMIT_PER_MINUTE", 300)
    METADATA_WRITE_RATE_LIMIT_PER_MINUTE: int = _safe_int("METADATA_WRITE_RATE_LIMIT_PER_MINUTE", 90)
    METADATA_REQUEST_TIMEOUT_SECONDS: int = _safe_int("METADATA_REQUEST_TIMEOUT_SECONDS", 15)
    METADATA_EDITS_RETENTION_DAYS: int = _safe_int("METADATA_EDITS_RETENTION_DAYS", 365)

    @property
    def has_xtream_env(self) -> bool:
        return bool(self.XTREAM_BASE_URL and self.XTREAM_USERNAME and self.XTREAM_PASSWORD)

    def __init__(self):
        _, ignored_languages = parse_language_list(self.SCRAPE_ALLOWED_LANGUAGES)
        if ignored_languages:
            logger.warning(
                "SCRAPE_ALLOWED_LANGUAGES: ignoring invalid element(s) %s "
                "(expected xx-XX tags such as fr-FR)",
                ", ".join(repr(item) for item in ignored_languages),
            )
        self.DB_PATH = self.DATA_DIR / "plexhub.db"

        env_client_id = os.getenv("PLEX_CLIENT_IDENTIFIER", "")
        if env_client_id:
            self.PLEX_CLIENT_IDENTIFIER = env_client_id
        else:
            self.PLEX_CLIENT_IDENTIFIER = uuid.uuid4().hex

        if self.TMDB_API_KEY:
            logger.info(f"TMDB API Key loaded: {self.TMDB_API_KEY[:4]}****")
        else:
            logger.warning("TMDB_API_KEY not set — enrichment will be disabled")

        if self.OMDB_API_KEY:
            logger.info(f"OMDb API Key loaded: {self.OMDB_API_KEY[:4]}****")
        else:
            logger.warning("OMDB_API_KEY not set — imdb-id consistency validator will be disabled")

        logger.info(
            "tv-auth/start rate limit: %s reqs/%ss per apparent IP, pending "
            "cap=%s (global, DB-authoritative) / %s (per-IP approx, %ss "
            "window) — generic brute-force protection on other endpoints is "
            "delegated to the WAF/ingress, not enforced here",
            self.TV_AUTH_START_RATE_LIMIT_MAX,
            self.TV_AUTH_START_RATE_LIMIT_WINDOW_SECONDS,
            self.TV_AUTH_PENDING_SESSIONS_CAP,
            self.TV_AUTH_PENDING_SESSIONS_CAP_PER_IP,
            self.TV_AUTH_TTL_SECONDS,
        )

        logger.info(f"Ollama LLM: {self.OLLAMA_URL} / model={self.OLLAMA_MODEL}")
        logger.info(
            f"Adult tagging: rating={self.ADULT_CONTENT_RATING!r}, "
            f"keywords={self.ADULT_CATEGORY_KEYWORDS}, "
            f"explicit_ids={self.ADULT_CATEGORY_IDS}"
        )

        if self.DOWNLOAD_DIR:
            logger.info(
                f"Physical download: dir={self.DOWNLOAD_DIR!r}, "
                f"concurrency={self.DOWNLOAD_CONCURRENCY}"
            )
        else:
            logger.info("Physical download: DOWNLOAD_DIR not set — feature disabled")

        env_trailer_dir = os.getenv("TRAILER_CACHE_DIR")
        if env_trailer_dir is None:
            self.TRAILER_CACHE_DIR = str(self.DATA_DIR / "trailers")
        else:
            self.TRAILER_CACHE_DIR = env_trailer_dir

        if self.PLEX_ACCOUNT_TOKEN:
            logger.info("Plex download source: enabled (client_id=%s…)", self.PLEX_CLIENT_IDENTIFIER[:8])
        else:
            logger.info("Plex download source: PLEX_ACCOUNT_TOKEN not set — feature disabled")

        if self.JELLYFIN_SERVEUR and self.JELLYFIN_USER:
            logger.info("Jellyfin download source: default server configured (%s)", self.JELLYFIN_SERVEUR)
        else:
            logger.info("Jellyfin download source: JELLYFIN_SERVEUR not set — DB-managed servers only")

        if self.METRICS_PUBLIC:
            logger.warning(
                "METRICS_PUBLIC=true — /metrics is served WITHOUT authentication "
                "(escape hatch, AUDIT-P2-001/CR-S02). Set METRICS_USERNAME/"
                "METRICS_PASSWORD and reconfigure your Prometheus scraper's "
                "basic_auth, then unset METRICS_PUBLIC."
            )
        elif not self.METRICS_PASSWORD:
            logger.warning("METRICS_PASSWORD not set — /metrics is fail-closed (503)")

        if self.DAV_ENABLED:
            logger.info(
                "DAV WebDAV: enabled=%s movies=%s series=%s accounts=%s single_version=%s",
                self.DAV_ENABLED,
                self.DAV_MOVIE_LIMIT or "unlimited",
                self.DAV_SERIES_LIMIT or "unlimited",
                self.DAV_ACCOUNT_IDS or "all-active",
                self.DAV_SINGLE_VERSION,
            )
        else:
            logger.info("DAV WebDAV: disabled (DAV_ENABLED=false)")

        if self.NOTIFY_ENABLED:
            logger.info(
                "Notifications: enabled (events=%r, cooldown=%ds, url=%s)",
                self.NOTIFY_EVENTS,
                self.NOTIFY_COOLDOWN_SECONDS,
                "configured" if self.NOTIFY_WEBHOOK_URL else "not set",
            )
        else:
            logger.info("Notifications: disabled (NOTIFY_ENABLED=false)")

    def ensure_dirs(self) -> None:
        """Create runtime directories and persist client identifier (CR-C01).

        Kept out of `__init__` so importing `app.config` performs no
        filesystem mutations. Called explicitly by `lifespan` and CLI.
        """
        self.DATA_DIR.mkdir(parents=True, exist_ok=True)
        self.LOG_DIR.mkdir(parents=True, exist_ok=True)

        if not os.getenv("PLEX_CLIENT_IDENTIFIER", ""):
            client_id_path = self.DATA_DIR / "plex_client_id"
            try:
                if client_id_path.exists():
                    persisted = client_id_path.read_text(encoding="utf-8").strip()
                    if persisted:
                        self.PLEX_CLIENT_IDENTIFIER = persisted
                    else:
                        client_id_path.write_text(self.PLEX_CLIENT_IDENTIFIER, encoding="utf-8")
                else:
                    client_id_path.write_text(self.PLEX_CLIENT_IDENTIFIER, encoding="utf-8")
            except OSError as exc:
                logger.warning(
                    "Could not read/persist plex_client_id (%s) — using a transient id", exc
                )

        if self.TRAILER_CACHE_DIR:
            try:
                Path(self.TRAILER_CACHE_DIR).mkdir(parents=True, exist_ok=True)
                logger.info(
                    f"Trailer cache: dir={self.TRAILER_CACHE_DIR!r}, "
                    f"max_mb={self.TRAILER_CACHE_MAX_MB}"
                )
            except OSError as exc:
                logger.warning(
                    "Could not create TRAILER_CACHE_DIR=%r (%s) — trailer "
                    "resolution will fail until the directory is writable",
                    self.TRAILER_CACHE_DIR, exc,
                )
        else:
            logger.info("Trailer cache: TRAILER_CACHE_DIR explicitly empty — feature disabled")


settings = Settings()
