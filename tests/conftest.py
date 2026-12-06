"""Shared fixtures: async DB factory, FastAPI test client, TMDB/Xtream HTTP mocks."""
from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path

import pytest
import pytest_asyncio
import respx
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.models.database import Base

# Scrape gateway fixtures (B1-11): gw_db, gw_settings, gw_providers, gw_http,
# gw_client, gw_no_sleep, gw_logs, gw_flights_cleanup.
pytest_plugins = ["tests._scrape_v1_support"]


# ─── Async DB ────────────────────────────────────────────────────────────


@pytest_asyncio.fixture
async def db_engine():
    """Fresh in-memory SQLite engine for one test, with all tables created."""
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
    async with engine.begin() as conn:
        await conn.execute(text("PRAGMA journal_mode=WAL"))
        await conn.run_sync(Base.metadata.create_all)
    yield engine
    await engine.dispose()


@pytest_asyncio.fixture
async def db_session(db_engine) -> AsyncIterator[AsyncSession]:
    """One AsyncSession per test, rolled back at teardown for isolation."""
    factory = async_sessionmaker(db_engine, class_=AsyncSession, expire_on_commit=False)
    async with factory() as session:
        yield session


@pytest_asyncio.fixture
async def db_factory(db_engine):
    """Sessionmaker for tests that want to open multiple short sessions."""
    return async_sessionmaker(db_engine, class_=AsyncSession, expire_on_commit=False)


# ─── Rate limiting (S4.2) ────────────────────────────────────────────────


@pytest.fixture(autouse=True)
def _reset_rate_limiters():
    """`app.utils.rate_limit`'s two `SlidingWindowLimiter` singletons are
    process-local module state that persists for the whole pytest session
    (the `app.main` module — and therefore `app.utils.rate_limit` — is only
    imported once). Many tests across the suite hit `POST /api/tv-auth/
    start` from the same apparent client IP (the ASGITransport default,
    `127.0.0.1`) — without resetting between tests, an early test's hits
    would count against a later, unrelated test's rate-limit budget and
    fail it with an unrelated 429. Cheap (two small dicts): safe to run
    for every test, not just tv-auth ones."""
    from app.utils import rate_limit as rl

    rl.tv_auth_start_rate_limiter.reset()
    rl.tv_auth_start_pending_ip_limiter.reset()
    rl.tv_auth_approve_page_limiter.reset()
    rl.tv_auth_approve_limiter.reset()
    rl.tv_auth_status_limiter.reset()
    rl.tv_auth_complete_limiter.reset()
    rl.basic_auth_fail_limiter.reset()
    rl.scrape_gateway_rate_limiter.reset()
    rl.metadata_rate_limiter.reset()
    rl.metadata_write_rate_limiter.reset()
    rl.meta_rate_limiter.reset()
    yield
    rl.tv_auth_start_rate_limiter.reset()
    rl.tv_auth_start_pending_ip_limiter.reset()
    rl.tv_auth_approve_page_limiter.reset()
    rl.tv_auth_approve_limiter.reset()
    rl.tv_auth_status_limiter.reset()
    rl.tv_auth_complete_limiter.reset()
    rl.basic_auth_fail_limiter.reset()
    rl.scrape_gateway_rate_limiter.reset()
    rl.metadata_rate_limiter.reset()
    rl.metadata_write_rate_limiter.reset()


@pytest.fixture(autouse=True)
def _default_test_xtream_encryption_key(monkeypatch):
    """CR-S05 fail-closed: provide a test Fernet key by default when neither
    XTREAM_ENCRYPTION_KEY nor AI_API_KEY is set, so unrelated DB tests that
    insert XtreamAccount rows stay isolated without repeating key setup."""
    from cryptography.fernet import Fernet
    from app.config import settings

    if not settings.XTREAM_ENCRYPTION_KEY and not settings.AI_API_KEY:
        monkeypatch.setattr(settings, "XTREAM_ENCRYPTION_KEY", Fernet.generate_key().decode())


# ─── Provider outage mask (M025) ─────────────────────────────────────────


@pytest.fixture(autouse=True)
def _reset_outage_mask_cache():
    """`account_outage_service` memoises the masked-account set for 60s in
    process-local module state — same leak shape as the rate limiters above.
    Without a reset, one test's masked account would keep hiding media in the
    next test (or, worse, a freshly masked account would stay visible because
    an earlier test warmed the cache with an empty set)."""
    from app.services import account_outage_service

    account_outage_service.invalidate_mask_cache()
    yield
    account_outage_service.invalidate_mask_cache()


# ─── Scrape gateway counters (B1-10) ─────────────────────────────────────


@pytest.fixture(autouse=True)
def _reset_scrape_gateway_counters():
    """`scrape_gateway_cache.counters` (hits/misses/coalesced/upstream_errors)
    is process-local module state like the limiters above: reset it around
    every test so one test's traffic never leaks into another's `sinceStart`."""
    from app.services import scrape_gateway_cache

    scrape_gateway_cache.counters.reset()
    yield
    scrape_gateway_cache.counters.reset()


# ─── Job freshness / master election (S5.1) ─────────────────────────────


@pytest.fixture(autouse=True)
def _reset_job_health_state():
    """`app.utils.job_health` (S5.1) keeps its `_last_success_ms` dict and
    `_is_master` bool as process-local module state, same as the rate
    limiters above — the `app.main` import happens once per pytest session,
    so a test that calls `mark_job_success`/`set_master` would otherwise leak
    into every later test (e.g. `tests/test_api_health.py`'s `isMaster`/
    `lastPipelineSuccessAt` default-value assertions)."""
    from app.utils import job_health as jh
    from app.utils import metrics

    def _reset():
        jh._last_success_ms.clear()
        jh._is_master = False
        metrics.is_master.set(0)
        for _job in metrics._PIPELINE_JOB_NAMES:
            metrics.pipeline_last_success_timestamp_seconds.labels(job=_job).set(0)

    _reset()
    yield
    _reset()


# ─── FastAPI client ──────────────────────────────────────────────────────


@pytest_asyncio.fixture
async def api_client(monkeypatch, tmp_path) -> AsyncIterator[AsyncClient]:
    """ASGI in-process AsyncClient against `app.main.app`.

    Skips the master-election lifespan (uses `fcntl` which doesn't exist on
    Windows and isn't relevant for unit-level API tests).
    """
    # Redirect data/log dirs into tmp to avoid touching real filesystem.
    from app import config as cfg

    monkeypatch.setattr(cfg.settings, "DATA_DIR", tmp_path / "data")
    monkeypatch.setattr(cfg.settings, "LOG_DIR", tmp_path / "logs")
    (tmp_path / "data").mkdir()
    (tmp_path / "logs").mkdir()

    from app.main import app

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        yield client


# ─── External HTTP mocks ─────────────────────────────────────────────────


@pytest.fixture
def tmdb_mock():
    """respx context that mocks api.themoviedb.org for the test duration.

    Usage::

        async def test_x(tmdb_mock):
            tmdb_mock.get("/3/search/movie").respond(200, json={"results": [...]})
            ...
    """
    with respx.mock(base_url="https://api.themoviedb.org", assert_all_called=False) as r:
        yield r


@pytest.fixture
def omdb_mock():
    """respx context that mocks www.omdbapi.com for the test duration.

    Usage::

        async def test_x(omdb_mock):
            omdb_mock.get("/").respond(200, json={"Response": "True", ...})
            ...
    """
    with respx.mock(base_url="https://www.omdbapi.com", assert_all_called=False) as r:
        yield r


@pytest.fixture
def xtream_mock():
    """respx context with no base_url — caller registers full URLs."""
    with respx.mock(assert_all_called=False) as r:
        yield r


# ─── Physical media download (PH-DL-07) ─────────────────────────────────


@pytest.fixture
def download_dir(tmp_path, monkeypatch):
    """A tmp_path-backed `settings.DOWNLOAD_DIR` for download-feature tests.

    Never the real filesystem — every download test that writes bytes does so
    under this fixture's directory (F-007: 0 write outside DOWNLOAD_DIR is the
    blocking invariant, docs/40-testplan-media-download.md §3 F-007).
    """
    from app.config import settings

    d = tmp_path / "downloads"
    d.mkdir()
    monkeypatch.setattr(settings, "DOWNLOAD_DIR", str(d))
    return d


# ─── Trailer resolution (Lot A trailers) ─────────────────────────────────


@pytest.fixture
def trailer_dir(tmp_path, monkeypatch):
    """A tmp_path-backed `settings.TRAILER_CACHE_DIR` for trailer-feature
    tests. Never the real filesystem. `TRAILER_CACHE_DIR` (unlike
    `DOWNLOAD_DIR`) is resolved from `DATA_DIR` inside `Settings.__init__`
    at process-import time, so monkeypatching `settings.DATA_DIR` alone (as
    `api_client` does) does NOT retroactively move it — every trailer test
    that touches the cache directory MUST use this fixture."""
    from app.config import settings

    d = tmp_path / "trailers"
    d.mkdir()
    monkeypatch.setattr(settings, "TRAILER_CACHE_DIR", str(d))
    return d


@pytest.fixture(autouse=True)
def _stub_example_dns(monkeypatch):
    """Resolve synthetic RFC-2606 `.example` hosts to a public IP in offline
    tests so the SSRF guard (`app.utils.ssrf`) lets mocked `respx` calls
    through, while private IPs (`127.0.0.1`, `169.254.169.254`, ...) still
    hit real `socket.getaddrinfo` and are rejected. Tests that explicitly
    monkeypatch `socket.getaddrinfo` (e.g. `tests/test_ssrf.py`) override
    this cleanly."""
    import socket
    from app.utils import ssrf

    ssrf.clear_cache()
    real_getaddrinfo = socket.getaddrinfo

    def _getaddrinfo(host, port, *args, **kwargs):
        if isinstance(host, str) and host.lower().endswith(".example"):
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 0))]
        return real_getaddrinfo(host, port, *args, **kwargs)

    monkeypatch.setattr(socket, "getaddrinfo", _getaddrinfo)
    yield
    ssrf.clear_cache()
