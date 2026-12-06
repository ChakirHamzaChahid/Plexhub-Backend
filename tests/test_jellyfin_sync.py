"""tests/test_jellyfin_sync.py — Jellyfin sync hardening (review findings).

Covers: atomic sync claim + reap, fresh-session write retry (pitfall 8),
serialized re-auth on concurrent 401s, no redirect following (SSRF / token
leak), migration 035 replayable and loud, `delete_server` cancelling the
server's pending jobs, read-only GET handlers (zero upstream calls) and the
bounded POST lazy-episode sync. Never touches the real network: every HTTP
call is answered by respx on a fake `jellyfin.example.test` host.
"""
from __future__ import annotations

import asyncio

import httpx
import pytest
import pytest_asyncio
import respx
from sqlalchemy import func, select, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.config import settings
from app.db import database as db_module
from app.db.migrations import _migration_035_create_jellyfin_tables
from app.models.database import (
    Base,
    DownloadJob,
    JellyfinMediaItem,
    JellyfinServer,
    JellyfinSyncStatus,
)
from app.services import jellyfin_download_service, jellyfin_sync_service
from app.services.jellyfin_api_service import (
    JellyfinApiError,
    JellyfinAuthResult,
    jellyfin_api_service,
)
from app.utils.server_id import build_jellyfin_server_id
from app.utils.time import now_ms

BASE = "https://jellyfin.example.test"
RAW_SID = "jf-srv-1"
FULL_SID = build_jellyfin_server_id(RAW_SID)
ADMIN_USER = "admin"
ADMIN_PASS = "admin-pass-jf-sync"


@pytest.fixture(autouse=True)
def _reset_jellyfin_state():
    """Module-level single-flight/cooldown/token caches and the shared httpx
    client must not leak across tests (each test has its own event loop)."""
    jellyfin_sync_service._REAUTH_LOCKS.clear()
    jellyfin_sync_service._TOKEN_VALIDATED_AT.clear()
    jellyfin_sync_service._EPISODE_SYNC_LOCKS.clear()
    jellyfin_sync_service._EPISODE_SYNC_LAST_ATTEMPT.clear()
    jellyfin_api_service._client = None
    yield
    jellyfin_api_service._client = None


@pytest_asyncio.fixture
async def sf(tmp_path):
    """File-backed engine (real separate connections, unlike `:memory:`)."""
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'jf.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    await engine.dispose()


async def _seed_server(sf, *, token="tok-old", user_id="u1", password="fake-test-password"):
    ts = now_ms()
    async with sf() as db:
        db.add(JellyfinServer(
            id=RAW_SID, name="JF Test", base_url=BASE, username="tester",
            password=password, access_token=token, user_id=user_id,
            is_reachable=True, from_env=False, created_at=ts, updated_at=ts,
        ))
        await db.commit()


def _counting_auth(monkeypatch, new_token="tok-new"):
    calls: list[str] = []

    async def _fake_auth(base_url, username, password):
        calls.append(base_url)
        await asyncio.sleep(0.01)  # widen the race window
        return JellyfinAuthResult(
            access_token=new_token, user_id="u1", server_id=RAW_SID, server_name="JF Test",
        )

    monkeypatch.setattr(jellyfin_api_service, "authenticate", _fake_auth)
    return calls


# ── 1. Atomic claim + reap ────────────────────────────────────────────────


async def test_claim_is_atomic_and_second_claim_is_already_running(sf, monkeypatch):
    assert await jellyfin_sync_service._claim_sync(sf) is True
    assert await jellyfin_sync_service._claim_sync(sf) is False

    monkeypatch.setattr(settings, "JELLYFIN_SERVEUR", "")
    assert await jellyfin_sync_service.run_full_sync(sf) == {"status": "already_running"}

    await jellyfin_sync_service._finish_sync(sf, error=None)
    assert await jellyfin_sync_service._claim_sync(sf) is True


async def test_concurrent_claims_have_exactly_one_winner(sf):
    results = await asyncio.gather(*(jellyfin_sync_service._claim_sync(sf) for _ in range(5)))
    assert results.count(True) == 1


async def test_reap_resets_stale_running_and_is_noop_on_idle(sf):
    assert await jellyfin_sync_service._claim_sync(sf) is True
    await jellyfin_sync_service.reap_sync_status(sf)
    async with sf() as db:
        row = await db.get(JellyfinSyncStatus, 1)
        assert row.state == "idle"
        assert row.error == "interrompu au redémarrage"

    await jellyfin_sync_service._finish_sync(sf, error=None)
    await jellyfin_sync_service.reap_sync_status(sf)
    async with sf() as db:
        row = await db.get(JellyfinSyncStatus, 1)
        assert row.state == "idle" and row.error is None


async def test_write_retry_opens_a_fresh_session_per_attempt(sf):
    sessions: list[AsyncSession] = []

    def _factory():
        session = sf()
        sessions.append(session)
        if len(sessions) == 1:
            async def _locked(*args, **kwargs):
                raise OperationalError("UPDATE", {}, Exception("database is locked"))

            session.execute = _locked  # first attempt hits a real-looking lock
        return session

    assert await jellyfin_sync_service._claim_sync(_factory) is True
    assert len(sessions) == 2
    assert sessions[0] is not sessions[1]
    async with sf() as db:
        assert (await db.get(JellyfinSyncStatus, 1)).state == "running"


# ── 2. Serialized re-auth on concurrent 401 ──────────────────────────────


async def test_concurrent_401_triggers_a_single_reauth(sf, monkeypatch):
    await _seed_server(sf, token="tok-old")
    auth_calls = _counting_auth(monkeypatch, new_token="tok-new")
    creds = await jellyfin_sync_service._load_creds(sf, RAW_SID)

    def _items(request: httpx.Request) -> httpx.Response:
        if request.headers.get("X-Emby-Token") != "tok-new":
            return httpx.Response(401)
        return httpx.Response(200, json={"Items": [], "TotalRecordCount": 0})

    async def _page(start: int):
        # Each page holds its OWN stale view of the token (like concurrent
        # `_fetch_page` waves of one sync run).
        mine = jellyfin_sync_service._ServerCreds(**vars(creds))
        return await jellyfin_sync_service._call_with_reauth(
            sf, mine,
            lambda: jellyfin_api_service.list_items(
                mine.base_url, mine.access_token, mine.user_id, "Movie", start_index=start,
            ),
        )

    with respx.mock(assert_all_called=False) as router:
        route = router.get(f"{BASE}/Users/u1/Items").mock(side_effect=_items)
        results = await asyncio.gather(*(_page(i * 500) for i in range(5)))
        assert route.call_count == 10  # 5 rejected + 5 replayed with the new token

    assert results == [([], 0)] * 5
    assert len(auth_calls) == 1
    async with sf() as db:
        assert (await db.get(JellyfinServer, RAW_SID)).access_token == "tok-new"


async def test_resolve_job_urls_reauths_once_on_expired_token(sf, monkeypatch):
    await _seed_server(sf, token="tok-old")
    auth_calls = _counting_auth(monkeypatch, new_token="tok-new")
    ts = now_ms()
    async with sf() as db:
        db.add(JellyfinMediaItem(
            server_id=FULL_SID, rating_key="item-1", jellyfin_item_id="item-1",
            type="movie", title="Film", container="mkv", synced_at=ts,
        ))
        db.add(DownloadJob(
            id="job-1", server_id=FULL_SID, rating_key="item-1", media_type="movie",
            title="Film", dest_path="Films/Film.mkv", state="queued",
            created_at=ts, updated_at=ts,
        ))
        await db.commit()
        job = await db.get(DownloadJob, "job-1")

    with respx.mock(assert_all_called=False) as router:
        router.get(f"{BASE}/System/Info").mock(return_value=httpx.Response(401))
        urls = await jellyfin_download_service.resolve_job_urls(sf, job)

    assert len(auth_calls) == 1
    assert urls and "api_key=tok-new" in urls[0] and "tok-old" not in urls[0]


# ── 3. Redirects are never followed ──────────────────────────────────────


async def test_redirect_is_refused_not_followed():
    assert jellyfin_api_service._get_client().follow_redirects is False
    with respx.mock(assert_all_called=False) as router:
        router.get(f"{BASE}/System/Info/Public").mock(
            return_value=httpx.Response(302, headers={"Location": "http://169.254.169.254/latest/meta-data"}),
        )
        target = router.get(url__regex=r"http://169\.254\.169\.254/.*").mock(
            return_value=httpx.Response(200, json={}),
        )
        with pytest.raises(JellyfinApiError) as excinfo:
            await jellyfin_api_service.get_public_info(BASE)
        assert excinfo.value.status_code == 302
        assert target.call_count == 0


# ── 4. Migration 035: replayable on a fresh DB, and loud on failure ──────


async def test_migration_035_runs_twice_on_fresh_db(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'm035.db'}")
    try:
        await _migration_035_create_jellyfin_tables(engine)
        await _migration_035_create_jellyfin_tables(engine)
        async with engine.connect() as conn:
            names = {r[0] for r in (await conn.execute(text(
                "SELECT name FROM sqlite_master WHERE name LIKE '%jellyfin%'"
            ))).fetchall()}
            cols = {r[1] for r in (await conn.execute(text(
                'PRAGMA table_info("jellyfin_media_item")'
            ))).fetchall()}
        assert {"jellyfin_server", "jellyfin_media_item", "jellyfin_sync_status",
                "ix_jellyfin_item_show"} <= names
        # DDL stays aligned with the ORM model (no ALTER loop needed).
        assert {c.name for c in JellyfinMediaItem.__table__.columns} <= cols
    finally:
        await engine.dispose()


async def test_migration_035_failure_is_not_swallowed(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'm035b.db'}")
    try:
        async with engine.begin() as conn:
            # A TABLE squatting an index name makes CREATE INDEX IF NOT EXISTS fail.
            await conn.execute(text("CREATE TABLE ix_jellyfin_item_show (x INTEGER)"))
        with pytest.raises(OperationalError):
            await _migration_035_create_jellyfin_tables(engine)
    finally:
        await engine.dispose()


# ── 5. delete_server cancels the server's pending jobs in the same write ─


async def test_delete_server_cancels_pending_jobs_and_purges_items(sf):
    await _seed_server(sf)
    ts = now_ms()
    async with sf() as db:
        db.add(JellyfinMediaItem(
            server_id=FULL_SID, rating_key="item-1", type="movie", title="Film", synced_at=ts,
        ))
        for jid, state in (("q", "queued"), ("r", "running"), ("c", "completed")):
            db.add(DownloadJob(
                id=jid, server_id=FULL_SID, rating_key="item-1", media_type="movie",
                title="Film", dest_path=f"Films/{jid}.mkv", state=state,
                created_at=ts, updated_at=ts,
            ))
        db.add(DownloadJob(
            id="other", server_id="xtream_1", rating_key="vod_1.mkv", media_type="movie",
            title="Autre", dest_path="Films/autre.mkv", state="queued",
            created_at=ts, updated_at=ts,
        ))
        await db.commit()

    async with sf() as db:
        assert await jellyfin_sync_service.delete_server(db, RAW_SID) is True
        assert await jellyfin_sync_service.delete_server(db, RAW_SID) is False

    async with sf() as db:
        states = {j.id: j.state for j in (await db.execute(select(DownloadJob))).scalars()}
        assert states == {"q": "canceled", "r": "canceled", "c": "completed", "other": "queued"}
        assert (await db.get(DownloadJob, "q")).error == "serveur Jellyfin supprimé"
        assert (await db.execute(select(func.count()).select_from(JellyfinMediaItem))).scalar() == 0
        assert await db.get(JellyfinServer, RAW_SID) is None


# ── 6. GET handlers are read-only; lazy episode sync is a bounded POST ───


async def _seed_show(factory, *, with_episode: bool = False):
    await _seed_server(factory)
    ts = now_ms()
    async with factory() as db:
        db.add(JellyfinMediaItem(
            server_id=FULL_SID, rating_key="show-1", jellyfin_item_id="show-1",
            type="show", title="Ma Série", year=2020, unification_id="tmdb://999",
            synced_at=ts,
        ))
        if with_episode:
            db.add(JellyfinMediaItem(
                server_id=FULL_SID, rating_key="ep-1", jellyfin_item_id="ep-1",
                type="episode", title="Pilote", grandparent_rating_key="show-1",
                parent_index=1, index=1, synced_at=ts,
            ))
        await db.commit()


def _admin_setup(monkeypatch, db_factory):
    monkeypatch.setattr(db_module, "async_session_factory", db_factory)
    monkeypatch.setattr(settings, "ADMIN_USERNAME", ADMIN_USER)
    monkeypatch.setattr(settings, "ADMIN_PASSWORD", ADMIN_PASS)
    # A configured `.env` server must NOT be seeded by a GET.
    monkeypatch.setattr(settings, "JELLYFIN_SERVEUR", "https://jellyfin-env.example.test")
    monkeypatch.setattr(settings, "JELLYFIN_USER", "envuser")
    monkeypatch.setattr(settings, "JELLYFIN_PASSWORD", "fake-env-password")


async def test_get_routes_have_no_side_effects(api_client, db_factory, monkeypatch):
    _admin_setup(monkeypatch, db_factory)
    await _seed_show(db_factory)
    auth = (ADMIN_USER, ADMIN_PASS)

    with respx.mock(assert_all_called=False) as router:
        upstream = router.route(host__regex=r".*\.example\.test").mock(
            return_value=httpx.Response(200, json={"Items": []}),
        )
        idx = await api_client.get("/admin/unified-downloads?type=show", auth=auth)
        ver = await api_client.get(
            "/admin/jellyfin-downloads/show/tmdb://999/versions", auth=auth,
        )
        eps = await api_client.get(
            "/admin/jellyfin-downloads/tmdb://999/episodes?season=1", auth=auth,
        )
        assert upstream.call_count == 0

    assert idx.status_code == 200 and ver.status_code == 200 and eps.status_code == 200
    # Episodes missing -> the fragment auto-fires the POST, the GET does not fetch.
    assert 'hx-post="/admin/jellyfin-downloads/tmdb://999/sync-episodes"' in ver.text
    async with db_factory() as db:
        servers = (await db.execute(select(func.count()).select_from(JellyfinServer))).scalar()
        episodes = (await db.execute(
            select(func.count()).select_from(JellyfinMediaItem).where(JellyfinMediaItem.type == "episode")
        )).scalar()
        status_rows = (await db.execute(select(func.count()).select_from(JellyfinSyncStatus))).scalar()
    assert servers == 1  # the `.env` server was not seeded by the GET
    assert episodes == 0
    assert status_rows == 0


async def test_post_sync_episodes_fetches_once_then_cooldown(api_client, db_factory, monkeypatch):
    _admin_setup(monkeypatch, db_factory)
    await _seed_show(db_factory)
    auth = (ADMIN_USER, ADMIN_PASS)

    with respx.mock(assert_all_called=False) as router:
        upstream = router.get(f"{BASE}/Shows/show-1/Episodes").mock(
            return_value=httpx.Response(200, json={"Items": []}),  # empty upstream
        )
        first = await api_client.post("/admin/jellyfin-downloads/tmdb://999/sync-episodes", auth=auth)
        second = await api_client.post("/admin/jellyfin-downloads/tmdb://999/sync-episodes", auth=auth)
        assert upstream.call_count == 1  # second POST is inside the per-show cooldown

    assert first.status_code == 200 and second.status_code == 200
    # Still missing after an attempt -> manual retry button, no auto-fire loop.
    assert "Réessayer" in first.text
    assert 'hx-trigger="load"' not in first.text


async def test_post_sync_episodes_stores_episodes(api_client, db_factory, monkeypatch):
    _admin_setup(monkeypatch, db_factory)
    await _seed_show(db_factory)
    auth = (ADMIN_USER, ADMIN_PASS)
    payload = {"Items": [{
        "Id": "ep-9", "Name": "Pilote", "SeriesId": "show-1", "SeasonId": "season-1",
        "SeriesName": "Ma Série", "ParentIndexNumber": 1, "IndexNumber": 1,
        "MediaSources": [{"Id": "src", "Container": "mkv", "Size": 1000}],
    }]}

    with respx.mock(assert_all_called=False) as router:
        router.get(f"{BASE}/Shows/show-1/Episodes").mock(return_value=httpx.Response(200, json=payload))
        resp = await api_client.post("/admin/jellyfin-downloads/tmdb://999/sync-episodes", auth=auth)

    assert resp.status_code == 200
    assert "Par saison" in resp.text
    async with db_factory() as db:
        ep = await db.get(JellyfinMediaItem, (FULL_SID, "ep-9"))
        assert ep is not None and ep.grandparent_rating_key == "show-1"
