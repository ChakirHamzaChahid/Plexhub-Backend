"""Prometheus metrics — HTTP instrumentation + business counters/gauges.

Exposed at GET /metrics. The instrumentator wraps every request automatically;
business metrics below are incremented from the workers/services/routers.

Audit v1 remediation (AUDIT-P8-001, AUDIT-P8-002 — see
`docs/audit/v1/60-release-observability.md` and
`docs/plans/2026-07-26-refacto-audit-v1-plan.md` §VAGUE 1 S1.4):

1. AUDIT-P8-001 — labelled metrics with no zero-init have no series at all
   until the first event fires, so `rate(...) == 0` (pipeline dead) is
   indistinguishable from "no data" (metric never touched). Every metric
   below whose label set is a KNOWN, CLOSED enumeration is zero-initialised
   at import time (`.labels(...)` called for every combination, or the bare
   metric constructed with no labels — either way a series exists at `0`
   before any business event happens).

   Labels with OPEN cardinality (`account_id`, `rating_key`, `server_id`,
   any Xtream/Plex identifier) are deliberately left UN-initialised — and, in
   the new metrics below, avoided entirely as label dimensions. Blowing up
   cardinality to fix an absence-of-data problem would trade one operational
   blind spot for a worse one. This is also why the S5.1 freshness gauges
   (`*_last_success_timestamp_seconds`) are keyed by a short closed list of
   job names, never by instance/account.

2. AUDIT-P8-002 — only sync/enrichment/health/tmdb call sites emit metrics
   today; downloads, the DAV relay, OMDb and Plex catalogue sync are
   completely invisible. This module DECLARES the full metric surface for
   all of those areas in one place (V-3 in the plan, §1.2) so that later
   steps (S2.4, S2.6, S5.1, S5.2, S5.3, S5.4) only need to *import and
   increment* from their own module — `metrics.py` stops being a shared
   hotspot for the rest of the remediation lot.

   This file only DECLARES those new metrics and zero-initialises their
   closed label sets. **No call site for them is wired here** — that is the
   explicit responsibility of the steps listed above; wiring them here would
   defeat the whole point of the decoupling.

No label anywhere on this page carries a secret, a URL, a title, a
rating_key or a full server_id (piège §9-10) — several of the metrics below
guard exactly that (downloads, DAV relay, OMDb).
"""
from __future__ import annotations

import itertools

from prometheus_client import Counter, Gauge, Histogram
from prometheus_fastapi_instrumentator import Instrumentator


# ─── Business metrics (pre-existing) ─────────────────────────────────────

sync_duration_seconds = Histogram(
    "plexhub_sync_duration_seconds",
    "Wall time of a per-account Xtream sync.",
    labelnames=("account_id", "result"),  # result: success | error
    buckets=(1, 5, 15, 30, 60, 120, 300, 600, 1800, 3600, 7200),
)
# NOTE: `account_id` is open cardinality -> deliberately NOT zero-initialised.

tmdb_requests_total = Counter(
    "plexhub_tmdb_requests_total",
    "TMDB HTTP requests, partitioned by outcome.",
    labelnames=("kind", "result"),  # kind: search_movie|search_tv|details|other, result: ok|error|rate_limited
)

tmdb_match_total = Counter(
    "plexhub_tmdb_match_total",
    "TMDB enrichment outcomes, to track auto-match rate before/after.",
    labelnames=("media_type", "result"),  # result: matched | nomatch | ambiguous
)

head_transport_fallback_total = Counter(
    "plexhub_head_transport_fallback_total",
    "Stream probes falling back to Range GET after a HEAD transport error.",
)

streams_alive_ratio = Gauge(
    "plexhub_streams_alive_ratio",
    "Ratio (0-1) of non-broken streams per account, computed at health check end.",
    labelnames=("account_id",),
)
# NOTE: `account_id` is open cardinality -> deliberately NOT zero-initialised.

account_outage_strikes = Gauge(
    "plexhub_account_outage_strikes",
    "Consecutive validation runs whose circuit breaker tripped for this "
    "account (0 = provider healthy). At or above ACCOUNT_OUTAGE_STRIKES the "
    "account's media are hidden from the app's /api/media reads.",
    labelnames=("account_id",),
)
# NOTE: same `account_id` open-cardinality caveat as streams_alive_ratio above
# -> deliberately NOT zero-initialised. Sibling of that gauge by design: both
# are written from health_check_worker at the end of a per-account pass.

enrichment_queue_size = Gauge(
    "plexhub_enrichment_queue_size",
    "Pending/skipped/failed item count in enrichment_queue.",
    labelnames=("status",),  # status: pending|processing|done|failed|skipped (models/database.py EnrichmentQueue.status)
)

# Closed label enumerations for the 3 pre-existing metrics above whose full
# value set is known and bounded (AUDIT-P8-001). `.labels(...)` alone (no
# `.inc()`/`.set()`) is enough to make prometheus_client materialise the
# series at 0.
_TMDB_REQUEST_KINDS = ("search_movie", "search_tv", "details", "other")
_TMDB_REQUEST_RESULTS = ("ok", "error", "rate_limited")
for _kind, _result in itertools.product(_TMDB_REQUEST_KINDS, _TMDB_REQUEST_RESULTS):
    tmdb_requests_total.labels(kind=_kind, result=_result)

_TMDB_MATCH_MEDIA_TYPES = ("movie", "tv")
_TMDB_MATCH_RESULTS = ("matched", "nomatch", "ambiguous")
for _media_type, _match_result in itertools.product(_TMDB_MATCH_MEDIA_TYPES, _TMDB_MATCH_RESULTS):
    tmdb_match_total.labels(media_type=_media_type, result=_match_result)

_ENRICHMENT_QUEUE_STATUSES = ("pending", "processing", "done", "failed", "skipped")
for _status in _ENRICHMENT_QUEUE_STATUSES:
    enrichment_queue_size.labels(status=_status)


# ─── Audit v1 remediation — declared surface, no call sites yet ─────────
#
# Everything below is consumed by later steps of the same remediation lot
# (see module docstring). Declared here, zero-initialised where the label
# set is closed, and left at 0 until the owning step wires an increment.

# S2.4 (AUDIT-P3-002 volet visibilité) — distinguishes the precomputed
# `media_group` snapshot path from the live in-memory aggregation fallback
# in `media_service.get_unified_list`. `live_fallback` (snapshot missing/
# empty) is the anomalous case; `live_filtered` (search/genre/year query)
# is expected and normal.
unified_path_total = Counter(
    "plexhub_unified_path_total",
    "Which code path served a GET /api/media/{movies,shows}/unified request.",
    labelnames=("path",),  # path: snapshot | live_filtered | live_fallback
)
_UNIFIED_PATHS = ("snapshot", "live_filtered", "live_fallback")
for _path in _UNIFIED_PATHS:
    unified_path_total.labels(path=_path)

# S2.6 (AUDIT-P5-004) — counts requests to GET /api/media/episodes rejected
# with 400 for missing the now-mandatory `server_id`. Unlabelled: a single
# counter is enough to tell whether any legacy client is still hitting the
# old contract; it needs no per-caller dimension.
media_episodes_missing_server_id_total = Counter(
    "plexhub_media_episodes_missing_server_id_total",
    "GET /api/media/episodes requests rejected with 400 for a missing server_id.",
)

# S5.1 (AUDIT-P8-001 volet b / P8-005) — liveness of the scheduled jobs.
# `job` is a short, closed, hand-maintained list of pipeline job names (NOT
# an account/instance dimension) so alerting can do
# `time() - plexhub_pipeline_last_success_timestamp_seconds{job="..."}`
# per job from boot, without waiting for a first success.
pipeline_last_success_timestamp_seconds = Gauge(
    "plexhub_pipeline_last_success_timestamp_seconds",
    "Unix timestamp (seconds) of the last successful run of a scheduled job.",
    labelnames=("job",),
)
_PIPELINE_JOB_NAMES = (
    "pipeline",  # scheduled_sync_enrich_generate (sync+enrichment+validation+generation+snapshot)
    "health_check",
    "epg_cleanup",
    "subtitle_cache_cleanup",
    "db_backup",
    "plex_catalogue_sync",
    "epg_sync",  # bulk XMLTV ingestion (Lot 10-D); registered only when EPG_SYNC_ENABLED
)
for _job in _PIPELINE_JOB_NAMES:
    pipeline_last_success_timestamp_seconds.labels(job=_job)

# S5.1 — whether this process currently holds the fcntl master election
# (piège §9-7: POSIX-only, always 0/false under an un-shimmed Windows dev
# run). Single value, no labels: defaults to 0 until the lifespan sets it.
is_master = Gauge(
    "plexhub_is_master",
    "1 if this process holds the master election lock (fcntl.flock), else 0.",
)

# S5.2 (AUDIT-P8-002 / F-103) — the physical-download subsystem ("Télécharger"
# + "Télécharger Plex", shared `download_job` table/worker) is today totally
# invisible to Prometheus.
download_jobs = Gauge(
    "plexhub_download_jobs",
    "Number of download_job rows per state (queue depth), refreshed each drain tick.",
    labelnames=("state",),  # state: queued|running|completed|failed|canceled (DownloadJob.state)
)
_DOWNLOAD_JOB_STATES = ("queued", "running", "completed", "failed", "canceled")
for _state in _DOWNLOAD_JOB_STATES:
    download_jobs.labels(state=_state)

# Lot 12 T12.2 (AUDIT-P8-002) — terminal download job counters by source & status,
# plus scalar active queue size (queued + running).
DOWNLOAD_SOURCES = ("xtream", "plex")
DOWNLOAD_TERMINAL_STATUSES = ("completed", "failed", "canceled")
download_jobs_total = Counter(
    "plexhub_download_job_outcomes_total",
    "Total download jobs reaching a terminal state, partitioned by source and status.",
    labelnames=("source", "status"),
)
for _dl_src, _dl_status in itertools.product(DOWNLOAD_SOURCES, DOWNLOAD_TERMINAL_STATUSES):
    download_jobs_total.labels(source=_dl_src, status=_dl_status)

download_queue_size = Gauge(
    "plexhub_download_queue_size",
    "Total number of queued + running download jobs.",
)

download_bytes_total = Counter(
    "plexhub_download_bytes_total",
    "Total bytes written to disk by the download worker (Xtream + Plex jobs).",
)

download_failures_total = Counter(
    "plexhub_download_failures_total",
    "Download job failures, partitioned by reason. Never labelled with a URL, "
    "rating_key, filename or server_id (piège 17c).",
    labelnames=("reason",),
)
# CLOSED enumeration — bounded cardinality, safe to zero-init.
#
# S5.2 shipped only the first four and left every other real failure mode
# (404, 5xx, generic network error, blocked redirect, bad content-type,
# missing source row) UNLABELLED rather than mislabel them — a deliberate,
# documented gap handed back to this module's owner. It is closed here: a
# 404 is very likely the single most common download failure in practice,
# so leaving it invisible would have gutted the point of instrumenting a
# subsystem the audit called "totally blind" (AUDIT-P8-002).
#
# `other` is the catch-all that keeps the metric HONEST: every failure now
# increments exactly one series, so `sum(download_failures_total)` matches
# the real failure count. A rising `other` means this enum needs a new
# value — it is a signal, not a dumping ground.
_DOWNLOAD_FAILURE_REASONS = (
    "http_403",          # provider forbids download (Plex share w/o "Allow Downloads")
    "http_404",          # upstream says the media is gone
    "http_5xx",          # upstream server error
    "http_other",        # any other non-2xx status
    "disk_full",         # no space left / OSError while writing
    "timeout",           # network timeout (transient)
    "network",           # other transport error (transient)
    "unsafe_redirect",   # SSRF guard blocked a redirect target (CR-S08)
    "invalid_content",   # upstream returned an error page instead of media
    "source_missing",    # account/media/Plex source row absent or unresolvable
    "confinement",       # F-007 path confinement / DOWNLOAD_DIR unset
    "other",             # unmapped — see note above
)
for _reason in _DOWNLOAD_FAILURE_REASONS:
    download_failures_total.labels(reason=_reason)

# S5.3 (AUDIT-P8-002) — DAV relay (`app/dav/{throttle,relay}.py`). All three
# are unlabelled by design: the per-account throttle state is process-local
# (piège 18c) and must never carry the upstream URL (piège 18f).
dav_throttle_rejections_total = Counter(
    "plexhub_dav_throttle_rejections_total",
    "503 rejections from the per-account DAV upstream throttle (queue timeout).",
)

dav_permit_wait_seconds = Histogram(
    "plexhub_dav_permit_wait_seconds",
    "Time spent waiting for a per-account DAV upstream permit before relaying.",
    buckets=(0.05, 0.1, 0.25, 0.5, 1, 2, 5, 10),
)

dav_relayed_bytes_total = Counter(
    "plexhub_dav_relayed_bytes_total",
    "Total bytes relayed to WebDAV clients (e.g. rclone) by the /dav GET handler.",
)

# Lot 12 T12.2 (AUDIT-P8-002) — DAV request counter & served-bytes counter.
DAV_METHODS = ("OPTIONS", "PROPFIND", "HEAD", "GET")
DAV_STATUS_CLASSES = ("2xx", "4xx", "5xx")
dav_requests_total = Counter(
    "plexhub_dav_requests_total",
    "WebDAV requests handled by /dav, partitioned by HTTP method and status class.",
    labelnames=("method", "status"),
)
for _dav_method, _dav_status in itertools.product(DAV_METHODS, DAV_STATUS_CLASSES):
    dav_requests_total.labels(method=_dav_method, status=_dav_status)

dav_bytes_served_total = Counter(
    "plexhub_dav_bytes_served_total",
    "Total bytes served to WebDAV clients (upstream relay + probe cache hits).",
)

# S5.4 (AUDIT-P8-002) — OMDb budget consumption (fail-open: exhausting
# OMDB_DAILY_LIMIT degrades enrichment silently today) and Plex catalogue
# sync outcomes.
omdb_requests_total = Counter(
    "plexhub_omdb_requests_total",
    "OMDb HTTP requests, partitioned by outcome.",
    labelnames=("result",),  # result: ok | not_found | error | rate_limited | budget_exhausted
)
_OMDB_RESULTS = ("ok", "not_found", "error", "rate_limited", "budget_exhausted")
for _omdb_result in _OMDB_RESULTS:
    omdb_requests_total.labels(result=_omdb_result)

plex_sync_total = Counter(
    "plexhub_plex_sync_total",
    "Plex catalogue sync (plex_sync_service.run_full_sync) outcomes.",
    labelnames=("result",),  # result: ok | disabled | already_running | error (PlexSyncReport.status)
)
_PLEX_SYNC_RESULTS = ("ok", "disabled", "already_running", "error")
for _plex_sync_result in _PLEX_SYNC_RESULTS:
    plex_sync_total.labels(result=_plex_sync_result)

# Lot B1 (ADR 0009 D2.12, PRD FR-036) — scrape gateway `/api/scrape/v1`.
# CLOSED labels only: the route NAME (never the path, a title or a key) and
# the outcome. `hit` = served without a provider call (for the three
# `/cache/*` routes, every success is a `hit`), `miss` = this request led a
# provider call (or ran `/search`), `coalesced` = it waited on another
# request's call, `error` = any error body produced by the gateway itself
# (400 and upstream errors; 401/403/422/429 of the guards/limiter/FastAPI
# never reach the route handler and are not counted here).
SCRAPE_GATEWAY_ROUTES = (
    "match", "search", "movie", "tv", "season", "find",
    "cache_stats", "cache_invalidate", "cache_purge",
)
SCRAPE_GATEWAY_OUTCOMES = ("hit", "miss", "coalesced", "error")
scrape_gateway_requests_total = Counter(
    "plexhub_scrape_gateway_requests_total",
    "Scrape gateway requests, partitioned by route and outcome.",
    labelnames=("route", "outcome"),
)
for _sg_route, _sg_outcome in itertools.product(SCRAPE_GATEWAY_ROUTES, SCRAPE_GATEWAY_OUTCOMES):
    scrape_gateway_requests_total.labels(route=_sg_route, outcome=_sg_outcome)

# Lot 4 (CR-O04) — Metadata API v1 (`/api/metadata/v1`) & Ollama metrics.
METADATA_EDIT_OPERATIONS = ("patch", "lock", "revert")
METADATA_EDIT_RESULTS = ("ok", "conflict", "error")
metadata_edits_total = Counter(
    "plexhub_metadata_edits_total",
    "Metadata API v1 write operations, partitioned by operation and outcome.",
    labelnames=("operation", "result"),
)
for _op, _res in itertools.product(METADATA_EDIT_OPERATIONS, METADATA_EDIT_RESULTS):
    metadata_edits_total.labels(operation=_op, result=_res)

metadata_edit_duration_seconds = Histogram(
    "plexhub_metadata_edit_duration_seconds",
    "Wall time of Metadata API v1 write operations.",
    labelnames=("operation",),
    buckets=(0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0),
)

OLLAMA_ENDPOINTS = ("generate", "chat", "stream_generate", "tags")
OLLAMA_RESULTS = ("ok", "error")
ollama_requests_total = Counter(
    "plexhub_ollama_requests_total",
    "Ollama HTTP API requests, partitioned by endpoint and outcome.",
    labelnames=("endpoint", "result"),
)
for _ep, _res in itertools.product(OLLAMA_ENDPOINTS, OLLAMA_RESULTS):
    ollama_requests_total.labels(endpoint=_ep, result=_res)

ollama_request_duration_seconds = Histogram(
    "plexhub_ollama_request_duration_seconds",
    "Wall time of Ollama HTTP API requests.",
    labelnames=("endpoint",),
    buckets=(0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 15.0, 30.0, 60.0, 120.0),
)

# Local meta API `/api/meta/*` (Plan B3/B4/B6/B9/B12).
META_API_ENDPOINTS = (
    "lookup", "resolve", "resolve_batch", "detail",
    "seasons", "season_episodes", "episodes", "status",
)
META_API_OUTCOMES = ("ok", "not_modified", "not_found", "disabled", "error")
meta_api_requests_total = Counter(
    "plexhub_meta_api_requests_total",
    "Local metadata API requests, partitioned by endpoint and outcome.",
    labelnames=("endpoint", "outcome"),
)
for _m_ep, _m_out in itertools.product(META_API_ENDPOINTS, META_API_OUTCOMES):
    meta_api_requests_total.labels(endpoint=_m_ep, outcome=_m_out)

META_PREFETCH_RESULTS = ("enqueued", "fetched", "not_found", "error", "dropped")
meta_details_prefetch_total = Counter(
    "plexhub_meta_details_prefetch_total",
    "Background tmdb_details prefetch queue events triggered by /api/meta/lookup (Plan B6).",
    labelnames=("result",),
)
for _pf_res in META_PREFETCH_RESULTS:
    meta_details_prefetch_total.labels(result=_pf_res)

meta_details_prefetch_queue_size = Gauge(
    "plexhub_meta_details_prefetch_queue_size",
    "Current number of pending (media_type, tmdb_id) items in the tmdb_details prefetch queue.",
)


def setup_instrumentator(app, *, dependencies: list | None = None) -> None:
    """Register the Prometheus instrumentator on the FastAPI app and expose /metrics.

    `dependencies` (S4.1, AUDIT-P2-001/CR-S02) is forwarded verbatim to the
    exposed route's `**kwargs` (see `Instrumentator.expose`, which passes them
    straight to `FastAPI.get(...)`) — this is how /metrics gets its Basic Auth
    guard (`app.api.deps.verify_metrics_basic_auth`) without this module
    importing `app.api.deps` itself. `None`/omitted = unguarded, so existing
    callers (tests building a bare instrumented app) are unaffected.
    """
    Instrumentator(
        excluded_handlers=["/metrics"],
        should_group_status_codes=True,
    ).instrument(app).expose(
        app,
        endpoint="/metrics",
        include_in_schema=False,
        dependencies=dependencies or [],
    )
