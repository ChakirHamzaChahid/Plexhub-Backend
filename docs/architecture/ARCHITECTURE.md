# PlexHub Backend — Architecture

> Régénéré le **2026-12-06** contre le code à HEAD `717c0ad` (`develop`, `APP_VERSION = "1.17.7"` `app/main.py:42`, migration courante **035**) par `/refresh-context` (A0). Chaque fait porte une ancre `fichier:ligne` ; ce qui n'a pas pu être vérifié est marqué « à confirmer ». Les flux détaillés vivent dans [`flux-cles.md`](flux-cles.md) (§5.1–§5.19), la dette suivie dans [`../context/etat-reel.md`](../context/etat-reel.md). Base de référence antérieure : audit clean-room [`../audit/cleanroom-2026-11-14/`](../audit/cleanroom-2026-11-14/README.md), recoupé ici au code (écarts : Jellyfin, meta locale, routage bibliothèques, migrations 034/035 postérieurs à l'audit).

## 1. Vue d'ensemble

Backend **FastAPI async** du stack PlexHub (client : app Android `PlexHubTV`). Sources de catalogue : **Xtream-IPTV** (VOD, séries, Live, EPG), **Plex** (plex.tv + PMS) et **Jellyfin** (NOUVEAU, `develop`). Fonctions : enrichissement TMDB + OMDb, validation de flux, génération de bibliothèque Plex/Jellyfin (NFO + `.strm`), téléchargement physique vers des bibliothèques Films/Séries/Anime, WebDAV virtuel, passerelle de scraping, API d'édition de métadonnées, API meta locale multi-scrapers (opt-in), IA vectorielle, LLM Ollama, appairage TV.

Déploiement **Docker/Linux** : `import fcntl` (`app/main.py:204`) + `fcntl.flock` (`:220`) dans le lifespan → `uvicorn` ne démarre pas sous Windows natif (les tests, eux, tournent). Image `python:3.12-slim` (`Dockerfile:1`), non-root (`Dockerfile:65`).

```mermaid
flowchart TB
    Android[PlexHubTV] -->|/api + X-API-Key| API
    TMM[plexhubTMM] -->|/api/scrape/v1, /api/metadata/v1| API
    Admin[Opérateur] -->|/admin Basic Auth| API
    Rclone[rclone] -->|/dav Basic Auth| API
    subgraph Backend [FastAPI]
        API[api/] --> SVC[services/]
        SCHED[APScheduler master] --> W[workers/]
        W --> SVC
        SVC --> DB[(plexhub.db WAL)]
        SVC --> META[(meta_local.db)]
        W --> GEN[plex_generator/] --> FS[(PLEX_LIBRARY_DIR)]
        W --> DL[(DOWNLOAD_DIR Movies/Series/Anime)]
    end
    SVC --> XT[Xtream] & TMDB[TMDB] & OMDB[OMDb] & PLEX[plex.tv / PMS] & JF[Jellyfin] & OLL[Ollama]
    SVC --> PROV[TVDB / fanart / TVmaze / Jikan / AniList / IMDb datasets]
```

## 2. Graphe de modules

```mermaid
flowchart LR
    main[main.py lifespan+scheduler] --> api & db & workers
    api --> services
    api --> models
    workers --> services
    workers --> plexgen[plex_generator]
    services --> db & utils & models
    services --> dav
    plexgen --> services
    db --> models
    config -.-> main
```

| Package | Modules | Rôle | Ancres |
|---|---|---|---|
| `app/main.py` | 1 (749 LOC) | app, lifespan, élection master, scheduler, middlewares, montage des routers | `:156`, `:204-220`, `:277-494`, `:644-673`, `:688-749` |
| `app/config.py` | 1 (726 LOC) | `Settings` maison (`os.getenv` + dotenv) | `:6-8`, `:64` |
| `app/api/` | 27 | routers + gardes (`deps.py`), audit d'auth au boot (`route_audit.py`), CSRF (`csrf.py`), limite de corps (`body_limit.py`) | §5 ci-dessous |
| `app/services/` | 60 | logique métier (familles listées dans `CLAUDE.md` §2) | — |
| `app/workers/` | 7 | sync, enrichissement (+ backfill OMDb), validation, embeddings, téléchargement, lot de scraping | `sync_worker.py:1217,1851`, `download_worker.py:204` |
| `app/db/` | 4 | engines, migrations, `BEGIN IMMEDIATE`, maintenance | `database.py:20-47`, `migrations.py:20` |
| `app/models/` | 4 | ORM (25 entités) + schémas Pydantic | `database.py`, `schemas.py`, `scrape_schemas.py`, `metadata_schemas.py` |
| `app/utils/` | 18 | retry DB, rate-limit, SSRF, métriques, unification, normalisation | — |
| `app/plex_generator/` | 7 | `DatabaseSource` → `PlexLibraryGenerator` → `LocalStorage` | `source.py:38`, `generator.py:177`, `storage.py:43` |
| `app/dav/` | 5 | WebDAV lecture seule (no-op si `DAV_ENABLED=false`) | `vfs.py:150` |
| `app/scripts/` | 7 | backup/restore, maintenance one-shot | `backup_db`, `restore_db`, `validate_id_consistency`… |
| `app/cli.py` | 1 | Typer : `recompute-unification` (`:106`), `generate` (`:140`) | — |

Écarts vs l'ancienne version de ce document : `api/` 25 → 27 (`meta`, `admin_jellyfin_downloads`), `services/` 49 → 60 (4 Jellyfin, 6 meta, `unified_download_catalog_service`, …), ORM 22 → 25 entités, CLI 1 → 2 commandes.

## 3. Stack & versions réelles

### Runtime — `requirements.txt`
| Paquet | Contrainte | Note |
|---|---|---|
| fastapi | **≥0.115,<0.116** (`:6`) | épinglé **avec** l'instrumentator (FastAPI 0.116+ casse le route-walker → tous les `/api/*` en 500, outage `a8a0ce7`) |
| prometheus-fastapi-instrumentator | **≥7.0,<8** (`:16`) | idem, ne pas délier |
| uvicorn[standard] | ≥0.27 | |
| sqlalchemy[asyncio] / aiosqlite | ≥2.0 / ≥0.20 | |
| httpx | ≥0.27 | unique client HTTP (Xtream, TMDB, OMDb, Plex, Jellyfin, Ollama, proxys meta) |
| pydantic | ≥2.6 | `pydantic-settings` n'est plus dans les dépendances |
| apscheduler | ≥3.10 | |
| rapidfuzz | ≥3.6 | |
| python-dotenv | ≥1.0.0,<2.0.0 | |
| typer | ≥0.9.0 | |
| prometheus-client | ≥0.20 | |
| jinja2 / python-multipart | ≥3.1 / ≥0.0.9 | |
| fastembed / onnxruntime | ≥0.7,<1.0 / ≥1.20,<2.0 | |
| sqlite-vec | ≥0.1,<0.2 | |
| numpy / psutil / cryptography | ≥1.26,<3.0 / ≥6.0,<7.0 / ≥42,<46 | |
| **yt-dlp** | ≥2024.1 (`:31`) | trailers (absent de l'ancienne liste) |
| pillow | ≥10.3,<13 (`:36`) | score poster |

### Tests & lint — `requirements-dev.txt` + `pyproject.toml`
pytest≥7.0, pytest-asyncio≥0.23 (`asyncio_mode = auto`, `pyproject.toml:9`), pytest-cov≥5.0,<6.0 (`--cov-fail-under=73` `:35`, branches `:38` ; le commentaire `:26` dit encore 70), respx≥0.21, ruff≥0.6,<0.9 (`line-length=100`, py312, select E/F/W/I, `:54-81`), mypy≥1.10,<2.0.

### CI & runtimes
- `.github/workflows/tests.yml` : `main` + `develop` (`:5,7`) ; lint Python 3.12 (`:20`) avec `ruff check .` (`:34`) et `mypy app || true` (`:38`, **non bloquant**) ; tests en matrice **3.12 / 3.13** (`:50`).
- `.github/workflows/docker.yml` : GHCR, `linux/amd64,linux/arm64` (`:54`).
- `docker-compose.yml` : `env_file` (`:40`), mémoire 2G (`:76`).

## 4. Schéma SQLite & migrations

`init_db()` (`app/db/database.py:147`) : listener sqlite-vec, PRAGMA `journal_mode=WAL` (`:162`), `busy_timeout=60000` (`:166`), `create_all`, puis `run_migrations()` (`app/db/migrations.py:20`). Engine requête `pool_size=20`, `max_overflow=30`, `pool_timeout=10`, `connect_args timeout=60` (`database.py:20-26`) ; `worker_engine` dédié `pool_size=2` (`:37-43`) pour que les workers ne prennent pas les slots de l'API.

### Entités ORM (`app/models/database.py`, 25)
`Media` `:14` · `XtreamAccount` `:162` · `XtreamCategory` `:195` · `LiveChannel` `:213` · `EpgEntry` `:258` · `TvAuthSession` `:286` · `AiSubtitleCache` `:318` · `AiMediaBlurb` `:337` · `EnrichmentQueue` `:357` · `TmdbScrapeCache` `:382` · `OmdbScrapeCache` `:406` · `ApiKey` `:428` · `MediaGroup` `:465` · `MediaGroupMember` `:497` · `DownloadBatch` `:521` · `DownloadJob` `:545` · `PlexServer` `:599` · `PlexMediaItem` `:632` · `PlexSyncStatus` `:702` · **`JellyfinServer` `:727`** (mot de passe + jeton `EncryptedString`) · **`JellyfinMediaItem` `:751`** (PK `(server_id, rating_key)`) · **`JellyfinSyncStatus` `:806`** · `ScrapeReview` `:820` · `ScrapeCacheEntry` `:858` · `MetadataEdit` `:885`.

Hors ORM (SQL brut) : `ai_tmdb_cache` + `ai_embeddings` (`vec0 FLOAT[384]`, migration 008), `media_fts` (FTS5 trigram) + `media_fts_map` (migration 033).

### Chaîne de migrations (`app/db/migrations.py:29-70`, 001→035)
Toutes idempotentes (`CREATE … IF NOT EXISTS`, `ADD COLUMN` gardé par `_column_exists` `:75`). 008 tourne sur une **connexion dédiée** (`:40-41`) et dépend de sqlite-vec.

| N° | Objet | N° | Objet |
|---|---|---|---|
| 001 | `xtream_categories` | 019 | `plex_server` / `plex_media_item` / `plex_sync_status` |
| 002 | `xtream_accounts.category_filter_mode` | 020 | `media.file_size` |
| 003 | `media.is_in_allowed_categories` | 021 | `plex_media_item.genres` |
| 004 | `enrichment_queue.existing_*_id` | 022 | `omdb_scrape_cache` |
| 005 | `media."cast"` | 023 | `ANALYZE` one-shot |
| 006 | `live_channels` + `epg_entries` | 024 | `media.youtube_trailer` (`:1145`) |
| 007 | index validation de flux | 025 | `xtream_accounts.outage_*` (`:1178`) |
| 008 | `ai_embeddings` (vec0) + `ai_tmdb_cache` | 026 | `media.match_locked/match_source` (`:1227`) |
| 009 | `tv_auth_sessions` | 027 | `scrape_review` (`:1271`) |
| 010 | `existing_summary` + `tmdb_scrape_cache` | 028 | dédoublonnage `epg_entries` + `uix_epg_dedup` (`:1327`) |
| 011 | `ai_subtitle_cache` | 029 | `scrape_cache` (`:1413`) |
| 012 | `ai_media_blurb` | 030 | `api_keys.scopes` (`:1452`) |
| 013 | `media.is_adult` | 031 | `metadata_edits` (`:1492`) |
| 014 | 13 colonnes NFO `media` | 032 | 12 colonnes scrape `media` (`:1550`) |
| 015 | index `media` manquants | 033 | FTS5 `media_fts` + `media_fts_map` + triggers (`:1592`) |
| 016 | chiffrement mot de passe Xtream | **034** | index de rétention `ix_scrape_cache_v1_fetched_at`, `ix_metadata_edits_at_ms` (`:1710`) |
| 017 | `media_group` / `media_group_member` | **035** | `jellyfin_server` / `jellyfin_media_item` / `jellyfin_sync_status` + 4 index, échec **non avalé** (`:1726`) |
| 018 | `download_job` / `download_batch` | | |

### Base annexe `meta_local.db`
`DATA_DIR/meta_local.db` (`app/services/meta_local_db.py:40-44`), `sqlite3` synchrone appelé en `asyncio.to_thread`, schéma créé par `ensure_schema` (`:77`) : `imdb_titles`, `imdb_episodes`, `imdb_akas`, `tmdb_exports`, `meta_source_status`, `tmdb_details`, `anime_entries`, `tvmaze_shows`, `meta_provider_cache` (`:84-193`). **Hors** chaîne de migrations et **hors** `scripts/backup_db.py` (reconstructible par resync).

## 5. Surface API & auth

| Montage | Routers | Garde |
|---|---|---|
| `_MOUNT_GUARDED_ROUTERS` (`main.py:688-702`, 13) | `accounts`, `categories`, `live`, `media`, **`meta`**, `stream`, `sync`, `plex` sous `/api` | `verify_backend_secret` |
| idem | `admin`, `admin_downloads`, **`admin_jellyfin_downloads`**, `admin_plex_downloads`, `admin_unified_downloads` (sans préfixe) | `verify_admin_basic_auth` |
| `_SELF_OR_ROUTE_GUARDED_ROUTERS` (`main.py:707-719`, 11) | `health`, `tv_auth`, `ai`, `api_keys`, **`meta.admin_router`**, `downloads`, `plex_downloads`, `enrichment`, `scrape_v1`, `metadata_v1`, `dav` | garde module-level ou par route |
| `/docs`, `/openapi.json` | — | `verify_admin_basic_auth` |
| `/metrics` | instrumentator (`main.py:749`) | `verify_metrics_basic_auth` (`deps.py:350`) |

- **Fail-closed** : `X-API-Key` comparé en temps constant au maître (`deps.py:58-62`) ou à une clé `api_keys` (`_resolve_principal` `:85`) ; `Principal` (`:66`) sur `request.state.principal`.
- **Scopes** : `scrape`/`scrape.admin` valables sous `/api/scrape/v1/`, `media.read`/`media.write` sous `/api/metadata/v1/` (`route_audit.py:88-93`) ; une clé à scopes est refusée (403) ailleurs ; `meta.admin_router` exige le maître (`meta.py:256-264`, 401 pour une clé à scopes, commit `098cec6`).
- **Allow-list publique** (`route_audit.py:115`) : `GET /api/health`, `tv-auth` start/status/complete + page `GET /api/tv-auth/approve`. `assert_api_routes_authenticated` refuse le boot sinon (`main.py:743`).
- **503 IA** : sqlite-vec absent (`deps.py:157-161`), « AI model unavailable » (`ai.py:385,484,583,687`), LLM `_ollama_503` (`ai.py:887`).
- **`/api/meta`** : 503 si `META_LOCAL_ENABLED=false` (`meta.py:48`), 429 limiteur (`:55`), 409 sync déjà en cours (`:267`).
- **`GET /api/media/episodes`** exige `server_id` (400 sinon, `api/media.py:247`) : un `parent_rating_key` n'est unique que par compte.
- **Limite de corps** `ScrapeBodyLimitMiddleware` (`main.py:664`) : 256 Kio sous `/api/metadata/v1`, 4 Mio par défaut pour les mutations `/api`.

## 6. Flux (résumé — détail dans `flux-cles.md`)

| Flux | Entrée → sortie | Ancres |
|---|---|---|
| Sync Xtream (§5.1) | `run_all_accounts` → `sync_account` → `media`/`live_channels` (+ EPG opt-in `epg_sync_service`) | `sync_worker.py:1851,1217`, `epg_sync_service.py:583,632` |
| Enrichissement (§5.2) | `enrichment_worker.run` → TMDB + 1 OMDb/média, cap `ENRICHMENT_DAILY_LIMIT`/`OMDB_DAILY_LIMIT` | `enrichment_worker.py:629` |
| Validation (§5.3) | `run_pipeline_validation` / `run` (cron 2 h) → `is_broken` | `health_check_worker.py:641,340` |
| Dédup (§5.4) | `aggregate_movies` partagé API + générateur ; snapshot `unified_group_service.rebuild_all` | `aggregation_service.py:300`, `unified_group_service.py:142` |
| Génération Plex (§5.4) | `DatabaseSource` → `PlexLibraryGenerator` → `LocalStorage` | `source.py:38`, `generator.py:177` |
| IA `/rank` (§5.5) | refs → `load_cached_vectors` → `hydrate_misses` (cap 20) → `cosine_rank` | `recommendation_service.py:33,173,568` |
| Appairage TV (§5.6) | start → approve → status (one-shot) → complete | `api/tv_auth.py` |
| Téléchargement Plex (§5.9) | `enqueue_plex_selection` → `download_worker` → `resolve_job_urls` (fallback 403) | `plex_download_service.py:401,460` |
| Écran unifié (§5.10) | Xtream + Plex + Jellyfin, filtres avant plafond | `unified_download_catalog_service.py:98` |
| **Jellyfin (§5.17)** | `run_full_sync` (claim atomique, ré-auth sérialisée, mark-and-sweep) → `jellyfin_media_item` ; download via `resolve_job_urls` | `jellyfin_sync_service.py:970,712,427,835`, `jellyfin_download_service.py:187,407` |
| **Meta locale (§5.18)** | datasets IMDb/TMDB/anime/TVmaze → `meta_local.db` ; lectures + proxys cachés | `meta_sync_service.py:583`, `meta_lookup_service.py:423`, `meta_proxy_service.py:48-83` |
| **Routage bibliothèques (§5.19)** | anime par jeton entier ; une bibliothèque par série ; `Movies/`/`Series/`/`Anime/` confinés | `download_service.py:183-187,197,237,281,362` |

## 7. Ordonnancement (master seul)
Pipeline `sync_enrich_generate` (sync → enrichissement → validation → génération → rebuild snapshot), sérialisé avec le run initial par `_PIPELINE_LOCK` (`main.py:123`, CR-F04 résolu).

| Job | Ligne | Déclencheur |
|---|---|---|
| `sync_enrich_generate` | `:277` | intervalle `SYNC_INTERVAL_HOURS` |
| `health_check` | `:286` | cron 2 h |
| `epg_cleanup` | `:295` | cron 3 h |
| `subtitle_cache_cleanup` | `:310` | cron |
| `trailer_cache_purge` | `:330` | cron |
| `retention_cleanup` | `:343` | cron 3 h 30 |
| `db_backup` | `:360` | si `BACKUP_ENABLED` |
| `epg_sync` | `:377` | si `EPG_SYNC_ENABLED` |
| `plex_catalogue_sync` | `:415` | si `PLEX_ACCOUNT_TOKEN` et intervalle > 0 |
| **`jellyfin_catalogue_sync`** | `:433` | si `JELLYFIN_SYNC_INTERVAL_HOURS > 0` (défaut 0) |
| **`meta_local_sync`** | `:456` | si `META_LOCAL_ENABLED` et intervalle > 0 |
| **`meta_anime_sync`** | `:475` | idem, `META_ANIME_SYNC_INTERVAL_HOURS` |
| **`meta_tvmaze_sync`** | `:494` | idem, `META_TVMAZE_SYNC_INTERVAL_HOURS` |

Tâches de fond au boot : `download_worker` (`:527`), reap Plex (`:543-550`), init Jellyfin (`:552-561`), run initial (`:564-582`). Shutdown : fermeture des clients xtream/tmdb/health-check/dav/poster/ollama/notification (`:609-619`) — **pas** de `jellyfin_api_service` (à confirmer : client singleton `jellyfin_api_service.py:402`).

## 8. Intégrations externes
Xtream (`player_api.php`, XMLTV) · TMDB v3 · OMDb (budget partagé worker + proxy meta) · plex.tv + PMS · **Jellyfin** (`X-Emby-Token`, `follow_redirects=False`, `jellyfin_api_service.py:199` ; jeton `api_key=` en query string pour les URLs de téléchargement, jamais persisté) · Ollama · YouTube via yt-dlp · **datasets IMDb + exports TMDB** (`meta_sync_service.py:33-37`) · **TVDB / fanart.tv / TVmaze / Jikan / AniList** (`meta_proxy_service.py`, `meta_v2_v3_sync_service.py`) · fastembed (poids ONNX au cold start, ~30 s). Le consolidateur meta utilise `follow_redirects=True` sur des hôtes fixes (`meta_consolidator_service.py:79`).

## 9. Observabilité
- Logs : logger `plexhub`, `SafeRotatingFileHandler` (`main.py:50,79`), `request_id` (`utils/request_context.py:12,18`), `httpx` en WARNING (`main.py:112`).
- Métriques (`utils/metrics.py:53-356`, `setup_instrumentator` `:364`) : sync, TMDB/OMDb, validation, outage, enrichissement, unification, pipeline, master, téléchargements, DAV, Plex sync, passerelle de scraping, édition de métadonnées, Ollama. **Aucune métrique Jellyfin ni meta locale.**
- Santé : `GET /api/health` (version live), `/api/ai/embed/status`, `/api/ai/llm/status`, `/admin` (jobs, audit).

## 10. Dette technique
Le registre suivi (IDs `CR-*`/`AUDIT-*`, statut de la remédiation clean-room 2026-11-14) est dans [`../context/etat-reel.md`](../context/etat-reel.md). Constats ouverts relevés à HEAD `717c0ad` sur le delta Jellyfin/meta (non audités par un clean-room) :

1. `/api/meta/resolve`, `/detail`, `/episodes/{imdb_id}` renvoient des dicts bruts sans `response_model` (`api/meta.py:174,195,246`).
2. Jeton Jellyfin dans la query string des URLs de transfert (`jellyfin_download_service.py:407`) : non persisté, logger `httpx` en WARNING ; fuite via `str(exc)` dans les erreurs persistées **à confirmer**.
3. Client `jellyfin_api_service` non fermé au shutdown (`main.py:609-619`).
4. Pas de métrique Prometheus Jellyfin / meta.
5. `meta_local.db` non sauvegardée par `backup_db` (reconstructible, mais resync longue).
6. `jellyfin_sync_service.py` = 1001 LOC (god-file naissant) ; `download_service.py` 1668 LOC ; `admin.py` 1825 LOC.
7. Proxys meta : un `httpx.AsyncClient` par appel (`meta_proxy_service.py:125+`).
8. Garde de sync meta et limiteur meta **process-local** (`meta_sync_service.py:68`, `rate_limit.py:287`) : valables seulement avec un worker uvicorn.
9. `mypy app || true` non bloquant en CI (`tests.yml:38`) ; commentaire de gate de couverture périmé (`pyproject.toml:26`).
10. Ancre périmée dans l'index de pièges généré (`.claude/skills/pitfalls/index/db-migrations.md` cite `main.py:226-227` → `:204,220`) : corriger la source `references/` puis régénérer.
