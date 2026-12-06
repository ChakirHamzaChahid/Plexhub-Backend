> 🕒 **À JOUR AU : 2026-12-06 (HEAD `91bed00` sur `develop`, APP_VERSION 1.17.7, migration 035)** — depuis `717c0ad` : correctifs meta locale (`2eaa7f4`, `97de7ed`, `91bed00` : lookup isolé sur `meta_local.db`, garde anime par genres TMDb + synonymes avec année, proxys `detail` parallèles bornés par `META_DETAIL_PROVIDER_TIMEOUT_S`, timeout Jikan court, champ `matchMethod` — §5.18). Avant : `/refresh-context` A0 après le delta `5c4d15b..098cec6`. Release `v1.17.7` = `e8d03aa` sur `main` (catalogue `/admin`, nettoyage titres, routage Films/Séries/Anime, filtres de l'écran unifié) ; sur `develop` seulement, non releasés : **source Jellyfin** (4 services, router `admin_jellyfin_downloads`, job `jellyfin_catalogue_sync`, migration 035 — §5.17), **API meta locale** `/api/meta` opt-in (`META_LOCAL_ENABLED=false`, base séparée `meta_local.db`, `POST /sync` maître seul — §5.18), **routage bibliothèques** une-par-série + filtres avant plafond (§5.19). §2/§3/§10 et `ARCHITECTURE.md` recalés au code (`fichier:ligne`). Lots précédents : [`docs/context/journal.md`](docs/context/journal.md).

> 📓 **Historique des lots : [`docs/context/journal.md`](docs/context/journal.md)** (bandeaux précédents, déplacés tels quels le 2026-09-24, le plus récent en tête). **Ce fichier est un noyau** : n'y ré-empile pas d'historique — la doc Claude Code prévient qu'un CLAUDE.md trop long fait ignorer ses règles. Flux détaillés : `docs/architecture/flux-cles.md` ; dette et findings : `docs/context/etat-reel.md`.

> Maintenance (anti-dérive, OBLIGATOIRE) : tout commit qui touche les modules (§2), le schéma SQLite / les migrations, les flux (§5) ou les conventions (§3) **met à jour le bandeau ci-dessus (date + HEAD) + la section concernée dans le même commit**, OU lance **`/sync-context`** avant de clôturer le workflow. Le détecteur SessionStart (`.claude/hooks/session-start.js`) signale la dérive. En cas de doute sur un fait, **vérifier dans le code** (`fichier:ligne`).

# CLAUDE.md — PlexHub Backend

## §1. Résumé
Backend **FastAPI** (Python, async) du stack PlexHub, consommé par l'app Android `PlexHubTV`. Il fait miroir des bibliothèques **Xtream-IPTV** (VOD, séries, Live, EPG) et des catalogues **Plex** et **Jellyfin**, enrichit via **TMDB + OMDb**, valide les flux, génère une **bibliothèque Plex/Jellyfin** (NFO + `.strm` + images), télécharge physiquement (Xtream/Plex/Jellyfin → bibliothèques Films/Séries/Anime), expose une **passerelle de scraping** (`/api/scrape/v1`), une **API d'édition de métadonnées** (`/api/metadata/v1`), une **API meta locale multi-scrapers** opt-in (`/api/meta`), des **recommandations IA** (fastembed + sqlite-vec), de la **génération LLM** (Ollama) et l'**appairage TV**. Pas d'historique utilisateur côté IA (`ai_tmdb_cache`/`ai_embeddings` clés sur `tmdb_id`). Cible **Docker/Linux** : élection master-worker par `fcntl.flock` (`app/main.py:204,220`).

## §2. Modules (`app/`) — détail et graphe : [`docs/architecture/ARCHITECTURE.md`](docs/architecture/ARCHITECTURE.md)
- **`main.py`** (749 LOC) — `APP_VERSION = "1.17.7"` (`:42`, = `pyproject.toml:3`, renvoyé par `GET /api/health` via `request.app.version`, `api/health.py:93`). Logger `httpx` épinglé WARNING (`:112`, **ne pas retirer** : URLs Xtream/Jellyfin à credentials). `lifespan` (`:156`) : garde `WEB_CONCURRENCY>1` (`:168-172`), `init_db()` (`:177`), `BACKGROUND_JOBS_ENABLED` (`:193`), élection master `fcntl.flock` sur `DATA_DIR/server_start.lock` (`:204,220`), APScheduler master seul (13 jobs, `:277-494`, cf. ARCHITECTURE §7), tâches de fond (download worker `:527`, reap Plex `:543`, init Jellyfin `:552-561`, run initial `:564-582`). Middlewares CORS (`:644`) / GZip (`:654`) / `ScrapeBodyLimitMiddleware` (`:664`) / `RequestIdMiddleware` (`:670`) / `AdminCsrfMiddleware` (`:673`). Routers : `_MOUNT_GUARDED_ROUTERS` **13** (`:688-702`) + `_SELF_OR_ROUTE_GUARDED_ROUTERS` **11** (`:707-719`) ; `assert_api_routes_authenticated(app)` (`:743`) ; `/metrics` derrière Basic Auth (`:749`).
- **`config.py`** (726 LOC) — classe `Settings` **maison** (`os.getenv` + `python-dotenv`, `:6-8,64`), pas `BaseSettings`. ⚠️ `CORS_ORIGINS` défaut **liste vide** (`:243-245`). Nouveaux blocs : `DOWNLOAD_MOVIES_DIR|SERIES_DIR|ANIME_DIR` (`:310-312`), `JELLYFIN_*` (`:357-362`, `JELLYFIN_SYNC_INTERVAL_HOURS=0` ⇒ job off), `META_*` + `THETVDB_*`/`FANART_API_KEY` (`:368-391`, `META_LOCAL_ENABLED=false`). `.env.example` couvre ces clés (`:247-259`, `:329-357`).
- **`api/`** (27 modules) — routers : `health`, `accounts`, `categories`, `live`, `media`, **`meta`** (NOUVEAU, §5.18), `stream`, `sync`, `plex`, `tv_auth`, `ai`, `api_keys`, `downloads`, `plex_downloads`, `enrichment`, `scrape_v1`, `metadata_v1`, `dav`, UI HTMX `admin`, `admin_downloads`, `admin_plex_downloads`, **`admin_jellyfin_downloads`** (NOUVEAU, `/admin/jellyfin-downloads`, 9 routes, §5.17), `admin_unified_downloads` (+ origine Jellyfin). ≈ **174 routes décorées** hors `dav` (comptage grep, à confirmer via OpenAPI). Transverses : `deps.py` (gardes), `route_audit.py`, `csrf.py`, `body_limit.py`. Gardes (`api/deps.py`) : `verify_backend_secret` `:143`, `verify_api_key` `:152`, `verify_scrape_scope` `:181`, `verify_scrape_admin_scope` `:189`, `verify_media_read_scope` `:198`, `verify_media_write_scope` `:208`, `verify_master_key` `:217`, `verify_admin_basic_auth` `:266`, `verify_dav_basic_auth` `:307`, `verify_metrics_basic_auth` `:350` ; `Principal` `:66` posé sur `request.state.principal` par `_resolve_principal` `:85`.
- **`services/`** (60 modules) — métier. Familles : Xtream/sync (`xtream_service`, `xtream_credentials`, `account_service`, `account_outage_service`, `category_service`, `live_service`, `epg_sync_service`, `stream_service`) ; scraping (`tmdb_service`, `omdb_service`, `scrape_cache_service`, `omdb_scrape_cache_service`, `manual_scrape_service`, `poster_match_service`, `media_identity_writer`, `scrape_gateway_*`, `scrape_keys`, `scrape_mappers`, `scrape_provider_errors`) ; métadonnées (`metadata_*`, `backup_status_service`, `nfo_import_service`) ; catalogue/dédup (`media_service`, `aggregation_service`, `unified_group_service`) ; **Plex** (`plex_api_service`, `plex_sync_service`, `plex_catalog_service`, `plex_download_service`, `plex_generation_service`) ; **Jellyfin (NOUVEAU)** (`jellyfin_api_service`, `jellyfin_sync_service` 1001 LOC, `jellyfin_catalog_service`, `jellyfin_download_service`) ; **meta locale (NOUVEAU)** (`meta_local_db`, `meta_sync_service`, `meta_v2_v3_sync_service`, `meta_lookup_service`, `meta_proxy_service`, `meta_consolidator_service`) ; téléchargement (`download_service` 1668 LOC — routage bibliothèques §5.19 —, `download_nfo`, `unified_download_catalog_service`) ; IA/LLM (`embedding_service`, `recommendation_service`, `ai_blurb_service`, `ollama_service`, `subtitle_service`, `trailer_service`) ; divers (`api_key_service`, `tv_auth_service`, `notification_service`, `job_registry`, `startup_tasks`).
- **`workers/`** (7) — `sync_worker` (`sync_account` `:1217`, `run_all_accounts` `:1851`), `enrichment_worker` (`run` `:629`), `enrichment_backfill_worker`, `health_check_worker` (`run` `:340`, `run_pipeline_validation` `:641`), `embedding_worker` (`run_embedding_rebuild` `:57`, jamais au boot), `download_worker` (master ; dispatch Xtream/Plex/**Jellyfin** `:197-200`, `:760-790`), `manual_scrape_batch_worker`.
- **`db/`** — `database.py` (engine requête `pool_size=20/max_overflow=30` `:20-26` + `worker_engine` `pool_size=2` `:37-43` ; `init_db` `:147`, WAL `:162`, `busy_timeout=60000` `:166`), `migrations.py` (chaîne **001→035**, `:20-70`), `immediate_tx.py`, `maintenance.py`.
- **`models/`** — `database.py` (**25 entités ORM**, dont `JellyfinServer` `:727` / `JellyfinMediaItem` `:751` / `JellyfinSyncStatus` `:806`), `schemas.py`, `scrape_schemas.py`, `metadata_schemas.py`.
- **`utils/`** (18) — `db_retry`, `rate_limit` (+ `meta_rate_limiter` `:287`), `server_id` (+ préfixe `jellyfin_` `:42-57`), `unification` (+ `unification_id_filter_clause` `:83`), `string_normalizer` (nettoyage `FR_`/`|FR|`/« intégrale » `:158-223`), `ssrf`, `metrics`, `request_context`, `crypto_fields`, `payload_crypto`, `rating_blend`, `job_health`, `path_naming`, `tasks`, `time`, `ttl_cache`, `ulid`, `youtube`.
- **`plex_generator/`** (7), **`dav/`** (5, no-op si `DAV_ENABLED=false`), **`scripts/`** (7, dont `backup_db`/`restore_db` — ne couvrent **pas** `meta_local.db`), **`cli.py`** (Typer, **2 commandes** : `recompute-unification` `:106`, `generate` `:140`), **`templates/`** (`admin/` + `pairing/`, + 4 partiels Jellyfin).

> Règle d'archi : métier dans `services/`/`workers/`, routers = validation + délégation. DB via `async_session_factory` / `get_db` (`db/database.py:47,136`). **Base annexe** : `DATA_DIR/meta_local.db` (`sqlite3` synchrone en `asyncio.to_thread`, `services/meta_local_db.py:40-47`), hors migrations.

## §3. Conventions
| Sujet | Règle | Référence |
|---|---|---|
| Runtime | Python ≥3.12 ; image `python:3.12-slim` ; async partout (FastAPI, SQLAlchemy[asyncio], aiosqlite, httpx) | `pyproject.toml:4`, `Dockerfile:1` |
| Couches | router → service → db ; pas de SQL métier dans `api/` (dette résiduelle : etat-reel) | `api/meta.py:225` → `meta_lookup_service.py:423` |
| Validation | Pydantic v2 camelCase (`to_camel`, `populate_by_name`, `response_model_by_alias=True`) aux frontières ; ⚠️ dicts bruts restants (`sync`, `/api/meta/resolve|detail|episodes`) | `api/tv_auth.py:103,205` |
| Auth | **fail-closed** sur `/api/*` ; `X-API-Key` comparé en temps constant au maître `AI_API_KEY` ou à une clé `api_keys` ; clés à scopes confinées à leur préfixe ; Basic Auth pour `/admin`, `/docs`, `/dav`, `/metrics` ; allow-list publique (méthode, chemin) | `api/deps.py:58-62`, `api/route_audit.py:88-93,115` |
| Erreurs IA | 503 `verify_api_key` (sqlite-vec absent, `deps.py:157-161`) ; 503 « AI model unavailable » (`ai.py:385,484,583,687`) ; 503 LLM `_ollama_503` (`ai.py:887`) ; sous-titres 422/413 (`ai.py:1032,1037`) | `api/ai.py` |
| `request_id` | contextvar + middleware, filtre de log | `utils/request_context.py:12,18`, `main.py:670` |
| Logs | logger `plexhub` (fichier DEBUG `SafeRotatingFileHandler` / console INFO), tiers WARNING ; jamais de secret (TMDB tronqué) | `main.py:47-112`, `config.py:600` |
| DB / écriture | WAL + `busy_timeout=60 s` ; **`write_with_retry`** (session neuve par tentative) = primitive correcte ; `commit_with_retry` ne retente pas vraiment en même session | `utils/db_retry.py:63,131`, `services/account_outage_service.py:51` |
| Migrations | idempotentes (`IF NOT EXISTS`, `ADD COLUMN` gardé par `_column_exists`), ajoutées **en fin** de `run_migrations()` ; 008 sur connexion dédiée | `db/migrations.py:20-70,75` |
| Async I/O | bloquant → `asyncio.to_thread` (sqlite synchrone meta, ONNX, backup) ; exception connue : écritures du générateur Plex sur la boucle (CR-C01) | `services/meta_proxy_service.py:108`, `plex_generator/generator.py` |
| Lint / tests | `ruff check .` (E/F/W/I) bloquant ; `mypy app` **non bloquant** (`|| true`) ; pytest-asyncio auto, `--cov-fail-under=73` | `.github/workflows/tests.yml:34,38`, `pyproject.toml:35,63` |
| Secrets | jamais dans le repo ; `.env` gitignored, injecté via `env_file` | `docker-compose.yml:40`, `.env.example` |

## §4. Build / Run / Test
- **Lancer** : `uvicorn app.main:app --reload` (dev, Linux/WSL — `fcntl` requis au lifespan) ; `docker-compose up` (`env_file` `docker-compose.yml:40`, limite mémoire **2G** `:76`).
- **CLI** : `python -m app.cli generate --output ./Media [--account-id … | --all] [--dry-run] [--strm-only]` ; `python -m app.cli recompute-unification` (`cli.py:106`).
- **Tests** : `pytest -v` (`asyncio_mode=auto` `pyproject.toml:9`, `testpaths=["tests"]` `:15`, gate `--cov-fail-under=73` `:35` — le commentaire `:26` cite encore 70, périmé). CI `tests.yml` : branches `main`+`develop` (`:5,7`), job lint Python 3.12 (`:20`), matrice tests **3.12 + 3.13** (`:50`). Derniers chiffres de suite : voir `docs/context/journal.md` (non re-mesurés ici).
- **Docker** : `docker.yml` (GHCR, `linux/amd64,linux/arm64` `:54`) ; image non-root `USER plexhub` (`Dockerfile:65`) + `HEALTHCHECK` (`:62`) ; prérequis `chown -R 1000:1000` des volumes (`docs/32-ops-docker-nonroot.md`).
- **Versioning** : `APP_VERSION` (`main.py:42`) = `pyproject.toml:3` = **1.17.7** ; tag `v1.17.7` = `e8d03aa` sur `main`. ⚠️ Les commits Jellyfin/meta (`1c9f45f`..`098cec6`) sont sur `develop` **seulement**, non releasés, sans bump de version. Historique des releases : `docs/context/journal.md`.

## §5. Flux clés (bout-en-bout)

> 📍 **Le détail vit dans [`docs/architecture/flux-cles.md`](docs/architecture/flux-cles.md)** (même numérotation). **Avant de toucher un flux, lis sa section** ; tout changement de flux la met à jour dans le même commit.

| § | Flux |
|---|---|
| §5.1 | Sync Xtream (+ EPG opt-in) |
| §5.2 | Enrichissement TMDB + OMDb |
| §5.3 | Validation de flux |
| §5.4 | Dédup unifiée (API + générateur) ; pipeline planifié (master seul) |
| §5.5 | Recommandations IA vectorielles |
| §5.6 | Appairage TV |
| §5.7 | Génération LLM (Ollama) |
| §5.8 | Pack IA (search / assistant / blurb / sous-titres) |
| §5.9 | Téléchargement Plex |
| §5.10 | Écran de téléchargement unifié (Xtream + Plex + Jellyfin) |
| §5.11 | WebDAV virtuel Plex |
| §5.12 | Trailers |
| §5.13 | Panne fournisseur prolongée |
| §5.14 | Scraper manuel + score poster |
| §5.15 | Passerelle de scraping `/api/scrape/v1` |
| §5.16 | API d'édition des métadonnées `/api/metadata/v1` (+ §5.16 bis Lot B4) |
| §5.17 | **Source Jellyfin** : sync catalogue + téléchargement (migration 035) — NOUVEAU |
| §5.18 | **API meta locale multi-scrapers** `/api/meta` (opt-in, `meta_local.db`) — NOUVEAU |
| §5.19 | **Routage des téléchargements** Films / Séries / Anime + filtres avant plafond — NOUVEAU |

## §7. Agents & ownership (`.claude/agents/` — 45 fichiers)
22 rôles de base + variantes `-high` (+ `backend-developer-low`). **Direction** : `ceo`, `cpo`, `cto`, `tech-lead`, `tech-manager`. **IC** : `backend-developer`. **Qualité** : `qa-engineer`, `code-reviewer`, `security-reviewer`, `integration-agent`, `full-auditor`. **Run/ops** : `devops-engineer`, `release-manager`, `perf-benchmarker`, `observability-analyst`. **Audit/contexte** : `cleanroom-auditor`, `cleanroom-fixer`, `a0-cartographer`. **Domaine** : `db-migration-specialist`, `sync-specialist`, `ai-recsys-specialist`, `plex-generator-specialist`.

## §7bis. Skills projet (`.claude/skills/` — 11)
`house-conventions` (packs `.claude/knowledge/`, tous) ; `pitfalls` (§9) ; `model-effort-routing` (orchestrateurs) ; `parallel-orchestrator`, `sprint-planner` (tech-manager) ; `architecture-builder` (cto/tech-lead) ; `requirements-intake`, `prd-builder` (cpo) ; `brownfield-onboarding` (a0-cartographer) ; `retro-spec`, `spec-quality` (fiches `docs/retro-spec/`). Marketplace utiles : `systematic-debugging`, `code-review`, `security-audit`, `production-code-audit`, `api-design-principles`.

## §9. Pièges (house law — INDEX)
27 pièges issus de bugs réels, texte intégral dans `.claude/skills/pitfalls/references/` (index généré par domaine : `.claude/skills/pitfalls/index/`) : `db-migrations` (4), `sync-xtream` (4), `api-auth` (4), `scrape-enrichment` (2), `ai-media-plex` (11), `ops-runtime` (2). **Lire les pièges du domaine AVANT d'éditer** (rappel `pitfalls-guard.js`) ; tout bug résolu ajoute un piège dans `references/<domaine>.md` puis `python .claude/tools/pitfalls-index.py` (index généré, ne pas l'éditer). Aucun piège encore pour Jellyfin / meta locale.

## §10. État réel (recalé **2026-12-06**, HEAD `717c0ad`, `develop`)
**Stack runtime** (`requirements.txt`) : **`fastapi>=0.115,<0.116`** ⚠️ épinglée (`:6`) · uvicorn[standard]≥0.27 · sqlalchemy[asyncio]≥2.0 · aiosqlite≥0.20 · httpx≥0.27 (aussi Ollama, Jellyfin, proxys meta — aucun SDK) · pydantic≥2.6 · apscheduler≥3.10 · rapidfuzz≥3.6 · python-dotenv≥1.0,<2.0 · typer≥0.9.0 · **`prometheus-fastapi-instrumentator>=7.0,<8`** ⚠️ épinglée (`:16`) · prometheus-client≥0.20 · jinja2≥3.1 · python-multipart≥0.0.9 · fastembed≥0.7,<1.0 · onnxruntime≥1.20,<2.0 · sqlite-vec≥0.1,<0.2 · numpy≥1.26,<3.0 · psutil≥6.0,<7.0 · cryptography≥42,<46 · **yt-dlp≥2024.1** (`:31`) · pillow≥10.3,<13 (`:36`). ⚠️ Bornes FastAPI/instrumentator **liées** (outage `a8a0ce7`) — ne pas les délier.
**Tests & lint** (`requirements-dev.txt`) : pytest≥7.0 · pytest-asyncio≥0.23 · pytest-cov≥5.0,<6.0 · respx≥0.21 · ruff≥0.6,<0.9 · mypy≥1.10,<2.0.
**Migration courante** : **035** (`jellyfin_server` / `jellyfin_media_item` / `jellyfin_sync_status` + 4 index, échec non avalé, `db/migrations.py:1726`) ; 034 = index de rétention (`:1710`) ; 033 = FTS5 trigram `media_fts` (`:1592`). Chaîne **001→035** (`db/migrations.py:29-70`).
**Dette, métriques, findings** → [`docs/context/etat-reel.md`](docs/context/etat-reel.md) (section « Delta Jellyfin / meta locale 2026-12-06 » ajoutée).

## §11. Workflows
`.claude/WORKFLOWS-ROUTER.md` (routeur court, auto-injecté au SessionStart) et `.claude/WORKFLOWS.md` (référence ; diagrammes `.claude/WORKFLOWS-DIAGRAMS.md`). 8 workflows : `/audit-full`, `/wf-audit-incremental`, `/benchmark`, `/sync-context`, `/feature`, `/refacto`, `/incident`, `/lot`. Routage modèle×effort : skill `model-effort-routing` + `python .claude/tools/routage.py`. DoD : `python .claude/tools/dod-gate.py run` (`--fast` par ticket). Anti-dérive : hook SessionStart + hook git `post-commit`.
