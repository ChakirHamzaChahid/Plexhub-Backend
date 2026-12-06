"""tests/test_jellyfin_downloads.py — Jellyfin download source & /admin/unified-downloads."""
from __future__ import annotations

from app.config import settings
from app.db import database as db_module
from app.models.database import JellyfinMediaItem, JellyfinServer, Media
from app.services import (
    download_nfo,
    jellyfin_catalog_service,
    jellyfin_download_service,
    jellyfin_sync_service,
    unified_download_catalog_service as unified_catalog,
)
from app.services.jellyfin_api_service import JellyfinAuthResult
from app.utils.server_id import build_jellyfin_server_id, build_server_id, is_jellyfin_server_id
from app.utils.time import now_ms

ADMIN_USER = "admin"
ADMIN_PASS = "admin-pass-jf"


async def test_env_seed_and_secret_free_list_servers(db_factory, monkeypatch):
    monkeypatch.setattr(settings, "JELLYFIN_SERVEUR", "https://jellyfin.example.test/")
    monkeypatch.setattr(settings, "JELLYFIN_USER", "testuser#test")
    monkeypatch.setattr(settings, "JELLYFIN_PASSWORD", "fake-test-password")

    async with db_factory() as db:
        srv = await jellyfin_sync_service.ensure_env_server_seeded(db)
        assert srv is not None
        assert srv.base_url == "https://jellyfin.example.test"
        assert srv.username == "testuser#test"
        assert srv.password == "fake-test-password"
        assert srv.from_env is True

        servers = await jellyfin_catalog_service.list_servers(db)
        assert len(servers) == 1
        assert "password" not in servers[0]
        assert "access_token" not in servers[0]
        assert is_jellyfin_server_id(servers[0]["server_id"])


async def test_multi_source_mapping_and_url_resolution():
    raw_movie = {
        "Id": "jf-movie-1",
        "Name": "Interstellar",
        "ProductionYear": 2014,
        "ProviderIds": {"Imdb": "tt0816692", "Tmdb": "157336"},
        "Genres": ["Sci-Fi", "Drama"],
        "DateCreated": "2025-11-01T12:00:00.0000000Z",
        "RunTimeTicks": 10_000_000 * 6000,
        "MediaSources": [
            {
                "Id": "src-1080",
                "Container": "mkv",
                "Size": 4_000_000_000,
                "Bitrate": 5_000_000,
                "MediaStreams": [
                    {"Type": "Video", "Codec": "h264", "Height": 1080, "Width": 1920},
                    {"Type": "Audio", "Codec": "aac"},
                ],
            },
            {
                "Id": "src-4k",
                "Container": "mkv",
                "Size": 18_000_000_000,
                "Bitrate": 20_000_000,
                "MediaStreams": [
                    {"Type": "Video", "Codec": "hevc", "Height": 2160, "Width": 3840},
                    {"Type": "Audio", "Codec": "eac3"},
                ],
            },
        ],
    }

    rows = jellyfin_sync_service._map_item_to_rows(
        raw_movie,
        server_id=build_jellyfin_server_id("srv1"),
        item_type="movie",
        synced_at=now_ms(),
    )
    assert len(rows) == 2
    assert {r["rating_key"] for r in rows} == {"jf-movie-1::src-1080", "jf-movie-1::src-4k"}
    assert all(r["jellyfin_item_id"] == "jf-movie-1" for r in rows)
    assert all(r["unification_id"] == "imdb://tt0816692" for r in rows)


async def test_unified_catalog_merges_jellyfin_and_xtream(db_factory):
    ts = now_ms()
    jf_sid = build_jellyfin_server_id("srv-merge")
    async with db_factory() as db:
        db.add(JellyfinServer(
            id="srv-merge",
            name="JmiFlix",
            base_url="https://jellyfin.example.test",
            username="testuser",
            password="pw",
            access_token="tok-secret",
            user_id="uid-1",
            is_reachable=True,
            from_env=False,
            created_at=ts,
            updated_at=ts,
        ))
        db.add(JellyfinMediaItem(
            server_id=jf_sid,
            rating_key="jf-m1",
            jellyfin_item_id="jf-m1",
            type="movie",
            title="Interstellar",
            year=2014,
            imdb_id="tt0816692",
            unification_id="imdb://tt0816692",
            height=2160,
            container="mkv",
            media_source_id="src-4k",
            part_size=18_000_000_000,
            synced_at=ts,
        ))
        db.add(Media(
            rating_key="xt-m1",
            server_id=build_server_id("acc1"),
            filter="all",
            sort_order="default",
            library_section_id="xtream",
            title="Interstellar",
            type="movie",
            year=2014,
            unification_id="imdb://tt0816692",
            page_offset=0,
            is_in_allowed_categories=True,
            is_broken=False,
        ))
        await db.commit()

        cards, total, truncated = await unified_catalog.list_unified(
            db, media_type="movie", jellyfin_server_id=jf_sid,
        )
        assert total == 1
        assert truncated is False
        assert cards[0].origins == ["jellyfin", "xtream"]
        assert cards[0].source_count == 2


async def test_admin_unified_downloads_and_jellyfin_server_crud(api_client, db_factory, monkeypatch):
    monkeypatch.setattr(db_module, "async_session_factory", db_factory)
    monkeypatch.setattr(settings, "ADMIN_USERNAME", ADMIN_USER)
    monkeypatch.setattr(settings, "ADMIN_PASSWORD", ADMIN_PASS)
    monkeypatch.setattr(settings, "DOWNLOAD_DIR", "data/downloads_test")
    monkeypatch.setattr(settings, "JELLYFIN_SERVEUR", "")
    monkeypatch.setattr(settings, "JELLYFIN_SERVEUR", "")
    monkeypatch.setattr(settings, "JELLYFIN_USER", "")
    monkeypatch.setattr(settings, "JELLYFIN_PASSWORD", "")

    async def _fake_auth(base_url, username, password):
        return JellyfinAuthResult(
            access_token="tok-123",
            user_id="user-1",
            server_id="jf-srv-abc",
            server_name="JmiFlix Test",
        )

    monkeypatch.setattr(jellyfin_sync_service.jellyfin_api_service, "authenticate", _fake_auth)

    auth = (ADMIN_USER, ADMIN_PASS)
    resp = await api_client.get("/admin/unified-downloads", auth=auth)
    assert resp.status_code == 200
    assert "Serveurs Jellyfin" in resp.text
    assert "Synchroniser Jellyfin" in resp.text

    # Add server via POST /admin/jellyfin-downloads/servers
    add_resp = await api_client.post(
        "/admin/jellyfin-downloads/servers",
        auth=auth,
        data={
            "name": "Mon Jellyfin",
            "base_url": "https://jellyfin.example.test",
            "username": "testuser#test",
            "password": "fake-test-password",
        },
    )
    assert add_resp.status_code == 200
    assert "Mon Jellyfin" in add_resp.text
    assert "fake-test-password" not in add_resp.text
    assert "tok-123" not in add_resp.text

    # Seed a movie item and check versions + enqueue + URL resolution + NFO
    ts = now_ms()
    jf_sid = build_jellyfin_server_id("jf-srv-abc")
    async with db_factory() as db:
        db.add(JellyfinMediaItem(
            server_id=jf_sid,
            rating_key="item-42::src-1",
            jellyfin_item_id="item-42",
            type="movie",
            title="Inception",
            year=2010,
            imdb_id="tt1375666",
            unification_id="imdb://tt1375666",
            height=1080,
            video_codec="hevc",
            container="mkv",
            media_source_id="src-1",
            part_size=5_000_000_000,
            synced_at=ts,
        ))
        await db.commit()

    ver_resp = await api_client.get(
        "/admin/jellyfin-downloads/movie/imdb://tt1375666/versions", auth=auth,
    )
    assert ver_resp.status_code == 200
    assert "Mon Jellyfin" in ver_resp.text
    assert "1080p" in ver_resp.text

    enq_resp = await api_client.post(
        "/admin/jellyfin-downloads",
        auth=auth,
        data={
            "type": "movie",
            "unification_id": "imdb://tt1375666",
            "scope": "movie",
            "source": f"{jf_sid}|item-42::src-1",
        },
    )
    assert enq_resp.status_code == 200
    assert "Inception" in enq_resp.text

    async with db_factory() as db:
        res = await jellyfin_download_service.enqueue_jellyfin_selection(
            db,
            media_type="movie",
            unification_id="imdb://tt1375666",
            scope="movie",
            server_id=jf_sid,
            rating_key="item-42::src-1",
        )
        assert len(res.jobs) == 1
        urls = await jellyfin_download_service.resolve_job_urls(
            db_factory, res.jobs[0],
        )
        assert len(urls) == 2
        assert "/Items/item-42/Download?" in urls[0]
        assert "mediaSourceId=src-1" in urls[0]
        assert "/Videos/item-42/stream.mkv?" in urls[1]
        assert "MediaSourceId=src-1" in urls[1]

        item = await db.get(JellyfinMediaItem, (jf_sid, "item-42::src-1"))
        nfo_xml = download_nfo.render_jellyfin_media_nfo(item)
        assert nfo_xml is not None
        assert "<title>Inception</title>" in nfo_xml

    # Delete server
    del_resp = await api_client.post(
        "/admin/jellyfin-downloads/servers/jf-srv-abc/delete", auth=auth,
    )
    assert del_resp.status_code == 200
    assert "Serveur Jellyfin supprimé." in del_resp.text


async def test_stream_langs_and_season_profiles(db_factory, monkeypatch):
    monkeypatch.setattr(settings, "DOWNLOAD_DIR", "data/downloads_test")
    raw_ep = {
        "Id": "ep-1",
        "Name": "Episode 1",
        "SeriesId": "show-1",
        "SeriesName": "Tojima",
        "ParentIndexNumber": 1,
        "IndexNumber": 1,
        "MediaSources": [
            {
                "Id": "src-large",
                "Name": "Tojima.S01E01.VOSTFR.1080p",
                "Container": "mkv",
                "Size": 1_400_000_000,
                "MediaStreams": [
                    {"Type": "Video", "Height": 1080, "Codec": "h264"},
                    {"Type": "Audio", "Language": "jpn", "Codec": "aac"},
                    {"Type": "Subtitle", "Language": "fre", "Codec": "ass"},
                ],
            },
            {
                "Id": "src-compact-fr",
                "Name": "Tojima.S01E01.FRENCH.1080p",
                "Container": "mkv",
                "Size": 250_000_000,
                "MediaStreams": [
                    {"Type": "Video", "Height": 1080, "Codec": "hevc"},
                    {"Type": "Audio", "Language": "fre", "Codec": "aac"},
                ],
            },
        ],
    }
    rows = jellyfin_sync_service._map_item_to_rows(
        raw_ep, server_id="jellyfin_s1", item_type="episode", synced_at=1000,
    )
    assert len(rows) == 2
    by_src = {r["media_source_id"]: r for r in rows}
    assert by_src["src-large"]["audio_langs"] == "jpn"
    assert by_src["src-large"]["sub_langs"] == "fre"
    assert by_src["src-large"]["source_name"] == "Tojima.S01E01.VOSTFR.1080p"
    assert by_src["src-compact-fr"]["audio_langs"] == "fre"
    assert by_src["src-compact-fr"]["sub_langs"] is None

    ts = now_ms()
    async with db_factory() as db:
        db.add(JellyfinServer(
            id="s1", name="JmiFlix", base_url="https://jf.test",
            username="u", password="p", is_reachable=True, created_at=ts, updated_at=ts,
        ))
        db.add(JellyfinMediaItem(
            server_id="jellyfin_s1", rating_key="show-1", jellyfin_item_id="show-1",
            type="show", title="Tojima", year=2025, unification_id="tmdb://999",
            synced_at=ts,
        ))
        for r in rows:
            db.add(JellyfinMediaItem(**r))
        await db.commit()

        seasons = await jellyfin_catalog_service.list_seasons_with_sources(db, "tmdb://999")
        assert len(seasons) == 1
        assert len(seasons[0].sources) == 2
        compact_prof = next(s for s in seasons[0].sources if s["audio_langs"] == "fre")
        assert compact_prof["size_bytes"] == 250_000_000

        ep_sources = await jellyfin_catalog_service.list_episodes_with_sources(db, "tmdb://999", 1)
        assert len(ep_sources) == 1
        assert len(ep_sources[0].sources) == 2
        assert {s["audio_langs"] for s in ep_sources[0].sources} == {"fre", "jpn"}

        res = await jellyfin_download_service.enqueue_jellyfin_selection(
            db,
            media_type="show",
            unification_id="tmdb://999",
            scope="seasons",
            season_picks=[(1, "jellyfin_s1", "show-1", compact_prof["profile_id"])],
        )
        assert len(res.jobs) == 1
        assert res.jobs[0].rating_key == "ep-1::src-compact-fr"


def test_ext_for_matroska_and_compound_containers():
    assert jellyfin_download_service._ext_for(JellyfinMediaItem(container="matroska")) == "mkv"
    assert jellyfin_download_service._ext_for(JellyfinMediaItem(container="matroska,webm")) == "mkv"
    assert jellyfin_download_service._ext_for(JellyfinMediaItem(container="mov,mp4,m4a,3gp,3g2,mj2")) == "mp4"
    assert jellyfin_download_service._ext_for(JellyfinMediaItem(container="mpegts")) == "ts"
    assert jellyfin_download_service._ext_for(JellyfinMediaItem(container=None)) == "mkv"
