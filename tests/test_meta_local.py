"""tests/test_meta_local.py — Local metadata dump importers & /api/meta/* routes (Backend v1)."""
from __future__ import annotations

import asyncio
import gzip
import json
import sqlite3
from pathlib import Path

import httpx
import pytest

from app.config import settings
from app.db import database as db_module
from app.models.database import Media
from app.services import meta_sync_service
from app.services.meta_local_db import get_meta_db_path, open_meta_connection
from app.utils.server_id import build_server_id

API_KEY = "test-meta-master-key"


@pytest.fixture(autouse=True)
def _meta_enabled(monkeypatch):
    """`META_LOCAL_ENABLED` defaults to false (opt-in): enable it for this
    module's tests unless a test explicitly flips it back, and make sure the
    process-local single-run guard never leaks between tests."""
    monkeypatch.setattr(settings, "META_LOCAL_ENABLED", True)
    meta_sync_service.release_sync()
    yield
    meta_sync_service.release_sync()


def _write_gz_lines(path: Path, lines: list[str]) -> Path:
    with gzip.open(path, "wt", encoding="utf-8") as fh:
        fh.write("\n".join(lines) + "\n")
    return path


def test_importers_and_atomic_swap(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "DATA_DIR", tmp_path)

    basics_gz = _write_gz_lines(
        tmp_path / "title.basics.tsv.gz",
        [
            "tconst\ttitleType\tprimaryTitle\toriginalTitle\tisAdult\tstartYear\tendYear\truntimeMinutes\tgenres",
            "tt0816692\tmovie\tInterstellar\tInterstellar\t0\t2014\t\\N\t169\tAdventure,Drama,Sci-Fi",
            "tt9990001\tmovie\tAdult Movie\tAdult Movie\t1\t2022\t\\N\t90\tAdult",
            "tt0000099\ttvEpisode\tEpisode One\tEpisode One\t0\t2020\t\\N\t24\tAction",
            "tt1234567\ttvSeries\tTojima Wants to Be a Kamen Rider\tTojima Wants to Be a Kamen Rider\t0\t2025\t\\N\t24\tAnimation",
        ],
    )
    ratings_gz = _write_gz_lines(
        tmp_path / "title.ratings.tsv.gz",
        [
            "tconst\taverageRating\tnumVotes",
            "tt0816692\t8.7\t2100000",
            "tt1234567\t7.8\t1200",
        ],
    )
    tmdb_movies_gz = _write_gz_lines(
        tmp_path / "movie_ids.json.gz",
        [
            json.dumps({"id": 157336, "original_title": "Interstellar", "popularity": 98.5, "adult": False}),
            json.dumps({"id": 888888, "original_title": "Explicit Film", "popularity": 12.1, "adult": True}),
        ],
    )
    tmdb_tv_gz = _write_gz_lines(
        tmp_path / "tv_ids.json.gz",
        [
            json.dumps({"id": 250001, "original_name": "Tojima Wants to Be a Kamen Rider", "popularity": 42.0, "adult": False}),
        ],
    )

    b_count = meta_sync_service.import_imdb_basics_file(basics_gz, include_episodes=False)
    assert b_count == 3  # tvEpisode skipped

    r_count = meta_sync_service.import_imdb_ratings_file(ratings_gz)
    assert r_count == 2

    m_count = meta_sync_service.import_tmdb_export_file(tmdb_movies_gz, media_type="movie")
    assert m_count == 2

    t_count = meta_sync_service.import_tmdb_export_file(tmdb_tv_gz, media_type="show")
    assert t_count == 1

    # Re-importing basics must preserve existing ratings
    b_count2 = meta_sync_service.import_imdb_basics_file(basics_gz, include_episodes=False)
    assert b_count2 == 3


async def test_api_meta_lookup_and_status(api_client, db_factory, tmp_path, monkeypatch):
    monkeypatch.setattr(db_module, "async_session_factory", db_factory)
    monkeypatch.setattr(settings, "AI_API_KEY", API_KEY)
    monkeypatch.setattr(settings, "DATA_DIR", tmp_path)

    # Seed meta_local.db
    basics_gz = _write_gz_lines(
        tmp_path / "title.basics.tsv.gz",
        [
            "tconst\ttitleType\tprimaryTitle\toriginalTitle\tisAdult\tstartYear\tendYear\truntimeMinutes\tgenres",
            "tt0816692\tmovie\tInterstellar\tInterstellar\t0\t2014\t\\N\t169\tSci-Fi",
            "tt9990001\tmovie\tAdult Movie\tAdult Movie\t1\t2022\t\\N\t90\tAdult",
        ],
    )
    ratings_gz = _write_gz_lines(
        tmp_path / "title.ratings.tsv.gz",
        [
            "tconst\taverageRating\tnumVotes",
            "tt0816692\t8.7\t2100000",
        ],
    )
    tmdb_movies_gz = _write_gz_lines(
        tmp_path / "movie_ids.json.gz",
        [
            json.dumps({"id": 157336, "original_title": "Interstellar", "popularity": 98.5, "adult": False}),
            json.dumps({"id": 888888, "original_title": "Explicit Film", "popularity": 12.1, "adult": True}),
        ],
    )
    meta_sync_service.import_imdb_basics_file(basics_gz)
    meta_sync_service.import_imdb_ratings_file(ratings_gz)
    meta_sync_service.import_tmdb_export_file(tmdb_movies_gz, media_type="movie")
    meta_sync_service._set_source_status("imdb_basics", state="idle", file_date="2026-12-06", row_count=2)

    # Seed local Media table with certification for Interstellar
    async with db_factory() as db:
        db.add(Media(
            rating_key="m-interstellar",
            server_id=build_server_id("acc1"),
            filter="all",
            sort_order="default",
            library_section_id="xtream",
            title="Interstellar",
            type="movie",
            tmdb_id="157336",
            imdb_id="tt0816692",
            content_rating="PG-13",
            is_in_allowed_categories=True,
            is_broken=False,
        ))
        await db.commit()

    # 1. Auth required
    r_unauth = await api_client.post("/api/meta/lookup", json={"items": [{"title": "Interstellar"}]})
    assert r_unauth.status_code == 401

    headers = {"X-API-Key": API_KEY}

    # 2. Batch lookup: by imdbId, by title+year, by tmdbId (adult=True), and unmatched
    r_lookup = await api_client.post(
        "/api/meta/lookup",
        headers=headers,
        json={
            "items": [
                {"imdbId": "tt0816692", "type": "movie"},
                {"title": "Adult Movie", "year": 2022, "type": "movie"},
                {"tmdbId": 888888, "type": "movie"},
                {"title": "Completely Unknown Title XYZ", "year": 2026, "type": "movie"},
            ]
        },
    )
    assert r_lookup.status_code == 200
    results = r_lookup.json()["results"]
    assert len(results) == 4

    # Item 0: Interstellar (IMDb + TMDb export; unreliable Media.content_rating never leaks)
    assert results[0]["matched"] is True
    assert results[0]["imdbId"] == "tt0816692"
    assert results[0]["tmdbId"] == 157336
    assert results[0]["rating"] == 8.7
    assert results[0]["votes"] == 2100000
    assert results[0]["isAdult"] is False
    assert results[0]["certification"] is None
    assert results[0]["sources"]["rating"] == "imdb_local"

    # Item 1: Adult Movie matched by title+year in IMDb
    assert results[1]["matched"] is True
    assert results[1]["imdbId"] == "tt9990001"
    assert results[1]["isAdult"] is True
    assert results[1]["sources"]["isAdult"] == "imdb_local"

    # Item 2: Explicit Film matched by tmdbId in TMDb export
    assert results[2]["matched"] is True
    assert results[2]["tmdbId"] == 888888
    assert results[2]["isAdult"] is True
    assert results[2]["sources"]["isAdult"] == "tmdb_export"

    # Item 3: Unmatched
    assert results[3]["matched"] is False
    assert results[3]["isAdult"] is None

    # 3. GET /api/meta/status
    r_status = await api_client.get("/api/meta/status", headers=headers)
    assert r_status.status_code == 200
    body = r_status.json()
    assert body["enabled"] is True
    by_src = {s["source"]: s for s in body["sources"]}
    assert by_src["imdb_basics"]["rowCount"] == 2
    assert by_src["imdb_basics"]["fileDate"] == "2026-12-06"


async def test_v2_tmdb_details_and_v3_anime_tvmaze_proxies(
    api_client, db_factory, tmp_path, monkeypatch, respx_mock,
):
    from app.services import meta_v2_v3_sync_service

    monkeypatch.setattr(db_module, "async_session_factory", db_factory)
    monkeypatch.setattr(settings, "AI_API_KEY", API_KEY)
    monkeypatch.setattr(settings, "DATA_DIR", tmp_path)
    monkeypatch.setattr(settings, "TMDB_API_KEY", "tmdb-key-test")
    monkeypatch.setattr(settings, "OMDB_API_KEY", "omdb-key-test")
    monkeypatch.setattr(settings, "THETVDB_API_KEY", "tvdb-key-test")
    monkeypatch.setattr(settings, "FANART_API_KEY", "fanart-key-test")

    # Seed library Media with tmdb_id=603 (The Matrix)
    async with db_factory() as db:
        db.add(Media(
            rating_key="m-matrix",
            server_id=build_server_id("acc1"),
            filter="all",
            sort_order="default",
            library_section_id="xtream",
            title="The Matrix",
            type="movie",
            tmdb_id="603",
            is_in_allowed_categories=True,
            is_broken=False,
        ))
        await db.commit()

    # v2: Mock TMDb movie detail with FR & US release_dates
    respx_mock.get("https://api.themoviedb.org/3/movie/603").respond(
        200,
        json={
            "id": 603,
            "title": "Matrix",
            "original_title": "The Matrix",
            "release_date": "1999-03-31",
            "adult": False,
            "vote_average": 8.2,
            "vote_count": 25000,
            "genres": [{"id": 28, "name": "Action"}],
            "external_ids": {"imdb_id": "tt0133093"},
            "release_dates": {
                "results": [
                    {"iso_3166_1": "US", "release_dates": [{"certification": "R"}]},
                    {"iso_3166_1": "FR", "release_dates": [{"certification": "12"}]},
                ]
            },
        },
    )
    v2_res = await meta_v2_v3_sync_service.sync_tmdb_library_details(db_factory)
    assert v2_res["status"] == "ok"
    assert v2_res["fetched"] == 1

    # v3: Import anime-offline-database + TVmaze
    anime_json = tmp_path / "anime.json"
    anime_json.write_text(
        json.dumps({
            "data": [
                {
                    "title": "Tojima Wants to Be a Kamen Rider",
                    "type": "TV",
                    "episodes": 24,
                    "animeSeason": {"year": 2025},
                    "sources": [
                        "https://myanimelist.net/anime/59999",
                        "https://anilist.co/anime/188888",
                        "https://kitsu.io/anime/49999",
                        "https://anidb.net/anime/19999",
                    ],
                }
            ]
        }),
        encoding="utf-8",
    )
    assert meta_v2_v3_sync_service.import_anime_offline_file(anime_json) == 1

    assert meta_v2_v3_sync_service.upsert_tvmaze_shows([
        {
            "id": 77777,
            "name": "Breaking Bad",
            "premiered": "2008-01-20",
            "externals": {"imdb": "tt0903747", "thetvdb": 81189},
            "rating": {"average": 9.2},
            "weight": 100,
            "genres": ["Drama", "Crime"],
        }
    ]) == 1

    headers = {"X-API-Key": API_KEY}
    r_lookup = await api_client.post(
        "/api/meta/lookup",
        headers=headers,
        json={
            "items": [
                {"tmdbId": 603, "type": "movie"},
                {"title": "Tojima Wants to Be a Kamen Rider", "year": 2025, "type": "show"},
                {"title": "Breaking Bad", "year": 2008, "type": "show"},
            ]
        },
    )
    assert r_lookup.status_code == 200
    res = r_lookup.json()["results"]

    # v2 TMDb detail assertions
    assert res[0]["imdbId"] == "tt0133093"
    assert res[0]["certFr"] == "12"
    assert res[0]["certUs"] == "R"
    assert res[0]["certification"] == "12"
    assert res[0]["tmdbRating"] == 8.2
    assert res[0]["tmdbVotes"] == 25000
    assert res[0]["rating"] == 8.2
    assert res[0]["votes"] == 25000
    assert res[0]["sources"]["certFr"] == "tmdb_detail"
    assert res[0]["sources"]["tmdbRating"] == "tmdb_detail"

    # v3 Anime assertions
    assert res[1]["malId"] == 59999
    assert res[1]["anilistId"] == 188888
    assert res[1]["kitsuId"] == 49999
    assert res[1]["anidbId"] == 19999
    assert res[1]["sources"]["malId"] == "anime_offline"

    # v3 TVmaze assertions
    assert res[2]["tvmazeId"] == 77777
    assert res[2]["tvdbId"] == 81189
    assert res[2]["imdbId"] == "tt0903747"
    assert res[2]["rating"] == 9.2
    assert res[2]["sources"]["tvmazeId"] == "tvmaze"

    # v3 Cached proxies: OMDb, TVDB, Fanart.tv (hit upstream once, then cached=True)
    omdb_route = respx_mock.get("https://www.omdbapi.com/").respond(
        200, json={"Title": "The Matrix", "imdbRating": "8.7", "Response": "True"}
    )
    r1 = await api_client.get("/api/meta/proxy/omdb?imdbId=tt0133093", headers=headers)
    r2 = await api_client.get("/api/meta/proxy/omdb?imdbId=tt0133093", headers=headers)
    assert r1.status_code == 200 and r1.json()["cached"] is False
    assert r2.status_code == 200 and r2.json()["cached"] is True
    assert omdb_route.call_count == 1

    respx_mock.post("https://api4.thetvdb.com/v4/login").respond(
        200, json={"status": "success", "data": {"token": "jwt-tvdb"}}
    )
    tvdb_route = respx_mock.get("https://api4.thetvdb.com/v4/series/81189/extended").respond(
        200, json={"status": "success", "data": {"id": 81189, "name": "Breaking Bad"}}
    )
    t1 = await api_client.get("/api/meta/proxy/tvdb/show/81189", headers=headers)
    t2 = await api_client.get("/api/meta/proxy/tvdb/show/81189", headers=headers)
    assert t1.status_code == 200 and t1.json()["cached"] is False
    assert t2.status_code == 200 and t2.json()["cached"] is True
    assert tvdb_route.call_count == 1

    fanart_route = respx_mock.get("https://webservice.fanart.tv/v3/movies/603").respond(
        200, json={"name": "The Matrix", "movieposter": []}
    )
    f1 = await api_client.get("/api/meta/proxy/fanart/movie/603", headers=headers)
    f2 = await api_client.get("/api/meta/proxy/fanart/movie/603", headers=headers)
    assert f1.status_code == 200 and f1.json()["cached"] is False
    assert f2.status_code == 200 and f2.json()["cached"] is True
    assert fanart_route.call_count == 1


async def test_imdb_episodes_and_akas_localized_lookup(
    api_client, db_factory, tmp_path, monkeypatch,
):
    monkeypatch.setattr(db_module, "async_session_factory", db_factory)
    monkeypatch.setattr(settings, "AI_API_KEY", API_KEY)
    monkeypatch.setattr(settings, "DATA_DIR", tmp_path)

    basics_gz = _write_gz_lines(
        tmp_path / "title.basics.tsv.gz",
        [
            "tconst\ttitleType\tprimaryTitle\toriginalTitle\tisAdult\tstartYear\tendYear\truntimeMinutes\tgenres",
            "tt0111161\tmovie\tThe Shawshank Redemption\tThe Shawshank Redemption\t0\t1994\t\\N\t142\tDrama",
            "tt0903747\ttvSeries\tBreaking Bad\tBreaking Bad\t0\t2008\t2013\t49\tCrime,Drama",
        ],
    )
    akas_gz = _write_gz_lines(
        tmp_path / "title.akas.tsv.gz",
        [
            "titleId\tordering\ttitle\tregion\tlanguage\ttypes\tattributes\tisOriginalTitle",
            "tt0111161\t1\tLes Évadés\tFR\tfra\t\\N\t\\N\t0",
            "tt0111161\t2\tDie Verurteilten\tDE\tdeu\t\\N\t\\N\t0",
        ],
    )
    episodes_gz = _write_gz_lines(
        tmp_path / "title.episode.tsv.gz",
        [
            "tconst\tparentTconst\tseasonNumber\tepisodeNumber",
            "tt0959621\ttt0903747\t1\t1",
            "tt1054724\ttt0903747\t1\t2",
        ],
    )

    assert meta_sync_service.import_imdb_basics_file(basics_gz) == 2
    assert meta_sync_service.import_imdb_akas_file(akas_gz) == 1  # DE skipped by default FR/US/GB/... filter
    assert meta_sync_service.import_imdb_episodes_file(episodes_gz) == 2

    headers = {"X-API-Key": API_KEY}
    r_lookup = await api_client.post(
        "/api/meta/lookup",
        headers=headers,
        json={"items": [{"title": "Les Évadés", "year": 1994, "type": "movie"}]},
    )
    assert r_lookup.status_code == 200
    res = r_lookup.json()["results"][0]
    assert res["matched"] is True
    assert res["imdbId"] == "tt0111161"
    assert res["title"] == "The Shawshank Redemption"
    assert res["localizedTitle"] == "Les Évadés"
    assert res["sources"]["localizedTitle"] == "imdb_akas"

    r_eps = await api_client.get("/api/meta/episodes/tt0903747", headers=headers)
    assert r_eps.status_code == 200
    eps = r_eps.json()["episodes"]
    assert len(eps) == 2
    assert eps[0]["imdbId"] == "tt0959621"
    assert eps[0]["seasonNumber"] == 1
    assert eps[0]["episodeNumber"] == 1


async def test_consolidated_media_resolve_and_detail(
    api_client, db_factory, tmp_path, monkeypatch, respx_mock,
):
    monkeypatch.setattr(db_module, "async_session_factory", db_factory)
    monkeypatch.setattr(settings, "AI_API_KEY", API_KEY)
    monkeypatch.setattr(settings, "DATA_DIR", tmp_path)
    monkeypatch.setattr(settings, "TMDB_API_KEY", "tmdb-key-test")
    monkeypatch.setattr(settings, "OMDB_API_KEY", "omdb-key-test")
    monkeypatch.setattr(settings, "FANART_API_KEY", "fanart-key-test")

    basics_gz = _write_gz_lines(
        tmp_path / "title.basics.tsv.gz",
        [
            "tconst\ttitleType\tprimaryTitle\toriginalTitle\tisAdult\tstartYear\tendYear\truntimeMinutes\tgenres",
            "tt0133093\tmovie\tThe Matrix\tThe Matrix\t0\t1999\t\\N\t136\tAction,Sci-Fi",
        ],
    )
    ratings_gz = _write_gz_lines(
        tmp_path / "title.ratings.tsv.gz",
        [
            "tconst\taverageRating\tnumVotes",
            "tt0133093\t8.7\t2000000",
        ],
    )
    assert meta_sync_service.import_imdb_basics_file(basics_gz) == 1
    assert meta_sync_service.import_imdb_ratings_file(ratings_gz) == 1

    respx_mock.get("https://api.themoviedb.org/3/find/tt0133093").respond(
        200, json={"movie_results": [{"id": 603}], "tv_results": []}
    )
    respx_mock.get("https://api.themoviedb.org/3/movie/603").respond(
        200,
        json={
            "id": 603,
            "title": "Matrix",
            "original_title": "The Matrix",
            "release_date": "1999-03-31",
            "overview": "Synopsis TMDb en français.",
            "poster_path": "/matrix.jpg",
            "backdrop_path": "/matrix-bg.jpg",
            "adult": False,
            "vote_average": 8.2,
            "vote_count": 25000,
            "genres": [{"id": 28, "name": "Action"}],
            "external_ids": {"imdb_id": "tt0133093"},
            "release_dates": {
                "results": [
                    {"iso_3166_1": "FR", "release_dates": [{"certification": "12"}]},
                    {"iso_3166_1": "US", "release_dates": [{"certification": "R"}]},
                ]
            },
        },
    )
    respx_mock.get("https://www.omdbapi.com/").respond(
        200,
        json={
            "Response": "True",
            "Title": "The Matrix",
            "Plot": "English OMDb plot.",
            "Runtime": "136 min",
            "Director": "Lana Wachowski, Lilly Wachowski",
            "Actors": "Keanu Reeves, Laurence Fishburne",
            "imdbRating": "8.7",
            "imdbVotes": "2,000,000",
            "Metascore": "73",
            "Ratings": [
                {"Source": "Internet Movie Database", "Value": "8.7/10"},
                {"Source": "Rotten Tomatoes", "Value": "83%"},
                {"Source": "Metacritic", "Value": "73/100"},
            ],
        },
    )
    respx_mock.get("https://webservice.fanart.tv/v3/movies/603").respond(
        200,
        json={"hdmovielogo": [{"url": "https://assets.fanart.tv/matrix-logo.png"}]},
    )

    headers = {"X-API-Key": API_KEY}
    r = await api_client.post(
        "/api/meta/resolve",
        headers=headers,
        json={"imdbId": "tt0133093", "type": "movie"},
    )
    assert r.status_code == 200
    body = r.json()
    assert body["matched"] is True
    assert body["title"] == "Matrix"
    assert body["overview"] == "Synopsis TMDb en français."
    assert body["sources"]["overview"] == "tmdb_detail"
    assert body["posterUrl"] == "https://image.tmdb.org/t/p/w500/matrix.jpg"
    assert body["backdropUrl"] == "https://image.tmdb.org/t/p/w1280/matrix-bg.jpg"
    assert body["logoUrl"] == "https://assets.fanart.tv/matrix-logo.png"
    assert body["certFr"] == "12"
    assert body["certUs"] == "R"
    assert body["runtimeMinutes"] == 136
    assert body["director"] == "Lana Wachowski, Lilly Wachowski"
    assert body["ratings"]["imdb"]["score"] == 8.7
    assert body["ratings"]["tmdb"]["score"] == 8.2
    assert body["ratings"]["rottenTomatoes"]["score"] == 83
    assert body["ratings"]["metacritic"]["score"] == 73

    # GET /api/meta/detail hits cached TMDb/OMDb/Fanart with 0 new external calls
    r_get = await api_client.get("/api/meta/detail?imdbId=tt0133093&type=movie", headers=headers)
    assert r_get.status_code == 200
    assert r_get.json()["overview"] == "Synopsis TMDb en français."


async def test_consolidated_anime_and_tvmaze(
    api_client, db_factory, tmp_path, monkeypatch, respx_mock,
):
    from app.services import meta_v2_v3_sync_service

    monkeypatch.setattr(db_module, "async_session_factory", db_factory)
    monkeypatch.setattr(settings, "AI_API_KEY", API_KEY)
    monkeypatch.setattr(settings, "DATA_DIR", tmp_path)
    monkeypatch.setattr(settings, "TMDB_API_KEY", "")
    monkeypatch.setattr(settings, "META_JIKAN_ENABLED", True)

    anime_json = tmp_path / "anime.json"
    anime_json.write_text(
        json.dumps({
            "data": [{
                "title": "Frieren",
                "type": "TV",
                "episodes": 28,
                "animeSeason": {"year": 2023},
                "sources": [
                    "https://myanimelist.net/anime/52991",
                    "https://anilist.co/anime/154587",
                ],
            }]
        }),
        encoding="utf-8",
    )
    assert meta_v2_v3_sync_service.import_anime_offline_file(anime_json) == 1
    assert meta_v2_v3_sync_service.upsert_tvmaze_shows([{
        "id": 65432,
        "name": "Frieren",
        "premiered": "2023-09-29",
        "externals": {"imdb": "tt22248376", "thetvdb": 424536},
        "rating": {"average": 9.1},
        "weight": 99,
        "genres": ["Adventure", "Fantasy"],
    }]) == 1

    respx_mock.get("https://api.tvmaze.com/shows/65432").respond(
        200,
        json={
            "id": 65432,
            "name": "Frieren",
            "summary": "<p>TVmaze summary.</p>",
            "averageRuntime": 24,
            "genres": ["Adventure", "Fantasy"],
            "rating": {"average": 9.1},
            "image": {"original": "https://static.tvmaze.com/frieren.jpg"},
        },
    )
    respx_mock.get("https://api.jikan.moe/v4/anime/52991").respond(
        200,
        json={
            "data": {
                "mal_id": 52991,
                "title": "Sousou no Frieren",
                "score": 9.31,
                "scored_by": 500000,
                "synopsis": "MAL synopsis.",
                "images": {"jpg": {"large_image_url": "https://cdn.myanimelist.net/frieren.jpg"}},
            }
        },
    )
    respx_mock.post("https://graphql.anilist.co").respond(
        200,
        json={
            "data": {
                "Media": {
                    "id": 154587,
                    "idMal": 52991,
                    "averageScore": 91,
                    "description": "AniList description.",
                    "genres": ["Adventure", "Drama"],
                    "coverImage": {"extraLarge": "https://s4.anilist.co/frieren.jpg"},
                    "bannerImage": "https://s4.anilist.co/frieren-banner.jpg",
                }
            }
        },
    )

    headers = {"X-API-Key": API_KEY}
    r = await api_client.post(
        "/api/meta/resolve",
        headers=headers,
        json={"title": "Frieren", "year": 2023, "type": "show"},
    )
    assert r.status_code == 200
    body = r.json()
    assert body["matched"] is True
    assert body["ids"]["malId"] == 52991
    assert body["ids"]["anilistId"] == 154587
    assert body["ids"]["tvmazeId"] == 65432
    assert body["ratings"]["mal"]["score"] == 9.31
    assert body["ratings"]["anilist"]["score"] == 91
    assert body["ratings"]["tvmaze"]["score"] == 9.1
    assert body["overview"] == "TVmaze summary."
    assert body["sources"]["overview"] == "tvmaze_proxy"
    assert body["backdropUrl"] == "https://s4.anilist.co/frieren-banner.jpg"
    assert body["runtimeMinutes"] == 24


# ── Review fixes: opt-in, read-only reads, validation, guard, caps ───────────


async def test_meta_disabled_returns_503(api_client, tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "AI_API_KEY", API_KEY)
    monkeypatch.setattr(settings, "DATA_DIR", tmp_path)
    monkeypatch.setattr(settings, "META_LOCAL_ENABLED", False)
    headers = {"X-API-Key": API_KEY}

    # Auth still runs first: no key -> 401, valid key -> 503 fail-closed.
    assert (await api_client.get("/api/meta/status")).status_code == 401
    for method, url in (
        ("GET", "/api/meta/status"),
        ("POST", "/api/meta/lookup"),
        ("GET", "/api/meta/detail?imdbId=tt0133093"),
        ("GET", "/api/meta/proxy/tvmaze/1"),
        ("POST", "/api/meta/sync"),
    ):
        kwargs = {"json": {"items": [{"title": "x"}]}} if url.endswith("/lookup") else {}
        r = await api_client.request(method, url, headers=headers, **kwargs)
        assert r.status_code == 503, (method, url, r.status_code)
    assert not get_meta_db_path(create_dir=False).exists()


def test_meta_disabled_is_the_default():
    """Opt-in: the env default is "false" (checked on the source because
    `Settings` reads the env once at import and a local `.env` may override)."""
    import inspect

    from app import config

    assert 'os.getenv("META_LOCAL_ENABLED", "false")' in inspect.getsource(config)


async def test_meta_bad_ids_return_422_without_outbound_call(
    api_client, tmp_path, monkeypatch, respx_mock,
):
    monkeypatch.setattr(settings, "AI_API_KEY", API_KEY)
    monkeypatch.setattr(settings, "DATA_DIR", tmp_path)
    monkeypatch.setattr(settings, "TMDB_API_KEY", "tmdb-key-test")
    monkeypatch.setattr(settings, "OMDB_API_KEY", "omdb-key-test")
    monkeypatch.setattr(settings, "FANART_API_KEY", "fanart-key-test")
    headers = {"X-API-Key": API_KEY}

    bad = [
        ("GET", "/api/meta/detail?imdbId=tt12%2F..%2Fx", None),
        ("GET", "/api/meta/detail?imdbId=nm0000001", None),
        ("POST", "/api/meta/resolve", {"imdbId": "tt1?x=1"}),
        ("GET", "/api/meta/episodes/tt12", None),
        ("GET", "/api/meta/proxy/omdb?imdbId=abc", None),
        ("GET", "/api/meta/proxy/fanart/movie/603;evil", None),
        ("GET", "/api/meta/proxy/fanart/show/abc", None),
    ]
    for method, url, body in bad:
        r = await api_client.request(method, url, headers=headers, json=body)
        assert r.status_code == 422, (url, r.status_code, r.text)
    # respx_mock has no route: any outbound call would have raised.
    assert len(respx_mock.calls) == 0


async def test_meta_proxy_service_rejects_bad_ids_before_url():
    from app.services import meta_proxy_service
    from app.services.meta_proxy_service import MetaProxyError

    with pytest.raises(MetaProxyError) as exc:
        await meta_proxy_service.proxy_fanart(media_type="movie", media_id="../x")
    assert exc.value.status_code == 422
    with pytest.raises(MetaProxyError) as exc:
        await meta_proxy_service.proxy_omdb(imdb_id="tt1")
    assert exc.value.status_code == 422


async def test_consolidator_skips_find_on_malformed_imdb_id(monkeypatch, respx_mock):
    from app.services import meta_consolidator_service

    monkeypatch.setattr(settings, "TMDB_API_KEY", "tmdb-key-test")
    out = await meta_consolidator_service._fetch_and_cache_tmdb_detail(
        media_type="movie", tmdb_id=None, imdb_id="tt1/../../x", title=None, year=None,
    )
    assert out is None
    assert len(respx_mock.calls) == 0


async def test_meta_sync_concurrent_returns_409(api_client, tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "AI_API_KEY", API_KEY)
    monkeypatch.setattr(settings, "DATA_DIR", tmp_path)
    headers = {"X-API-Key": API_KEY}

    gate = asyncio.Event()
    started = asyncio.Event()

    async def _slow_sync():
        started.set()
        await gate.wait()
        return {"status": "ok"}

    monkeypatch.setattr(meta_sync_service, "run_full_meta_sync", _slow_sync)

    r1 = await api_client.post("/api/meta/sync?scope=v1", headers=headers)
    assert r1.status_code == 202
    await asyncio.wait_for(started.wait(), timeout=5)
    assert meta_sync_service.is_sync_running()

    r2 = await api_client.post("/api/meta/sync?scope=anime", headers=headers)
    assert r2.status_code == 409

    # A scheduled job is skipped (not run concurrently) while the guard is held.
    ran = []

    async def _job():
        ran.append(1)

    assert await meta_sync_service.run_exclusive(_job, name="test") is None
    assert ran == []

    gate.set()
    for _ in range(100):
        if not meta_sync_service.is_sync_running():
            break
        await asyncio.sleep(0.01)
    assert not meta_sync_service.is_sync_running()
    await meta_sync_service.run_exclusive(_job, name="test")
    assert ran == [1]


async def test_meta_sync_endpoint_requires_master_key(api_client, tmp_path, monkeypatch):
    """Route guard is `verify_master_key` (per-user keys are refused)."""
    from app.api import meta as meta_api
    from app.api.deps import verify_master_key

    assert not any(r.path.endswith("/sync") for r in meta_api.router.routes)
    route = next(r for r in meta_api.admin_router.routes if r.path.endswith("/sync"))
    assert any(d.call is verify_master_key for d in route.dependant.dependencies)
    monkeypatch.setattr(settings, "AI_API_KEY", API_KEY)
    monkeypatch.setattr(settings, "DATA_DIR", tmp_path)
    r = await api_client.post("/api/meta/sync", headers={"X-API-Key": "wrong"})
    assert r.status_code == 401


async def test_download_cap_aborts_and_removes_partial(tmp_path, respx_mock):
    dest = tmp_path / "dump.gz"
    url_declared = "https://example.invalid/declared.gz"
    url_chunked = "https://example.invalid/chunked.gz"
    respx_mock.get(url_declared).respond(200, content=b"x" * 4096)

    async def _agen():
        for _ in range(8):
            yield b"y" * 1024

    respx_mock.get(url_chunked).mock(return_value=httpx.Response(200, content=_agen()))

    async with httpx.AsyncClient() as client:
        with pytest.raises(meta_sync_service.DownloadTooLargeError):
            await meta_sync_service._download_to_file(client, url_declared, dest, max_bytes=1024)
        assert not dest.exists()
        assert not dest.with_suffix(".gz.part").exists()

        with pytest.raises(meta_sync_service.DownloadTooLargeError):
            await meta_sync_service._download_to_file(client, url_chunked, dest, max_bytes=3000)
        assert not dest.exists()
        assert not dest.with_suffix(".gz.part").exists()

        # Under the cap: written normally.
        await meta_sync_service._download_to_file(client, url_declared, dest, max_bytes=8192)
        assert dest.read_bytes() == b"x" * 4096


def test_anime_json_size_is_bounded(tmp_path, monkeypatch):
    from app.services import meta_v2_v3_sync_service

    monkeypatch.setattr(settings, "DATA_DIR", tmp_path)
    monkeypatch.setattr(settings, "META_ANIME_MAX_JSON_MB", 1)
    big = tmp_path / "anime.json"
    big.write_bytes(b'{"data": [' + b" " * (1024 * 1024 + 10) + b"]}")
    with pytest.raises(ValueError):
        meta_v2_v3_sync_service.import_anime_offline_file(big)


@pytest.mark.parametrize("include_episodes", [False, True])
async def test_full_sync_respects_include_episodes_flag(tmp_path, monkeypatch, include_episodes):
    monkeypatch.setattr(settings, "DATA_DIR", tmp_path)
    monkeypatch.setattr(settings, "META_IMDB_INCLUDE_EPISODES", include_episodes)
    requested: list[str] = []

    async def _fake_download(client, url, dest, **kwargs):
        requested.append(url)
        raise RuntimeError("offline test")

    monkeypatch.setattr(meta_sync_service, "_download_to_file", _fake_download)
    await meta_sync_service.run_full_meta_sync()

    assert (meta_sync_service.IMDB_EPISODE_URL in requested) is include_episodes
    statuses = {s["source"]: s for s in meta_sync_service.get_all_source_statuses()}
    expected_state = "error" if include_episodes else "disabled"
    assert statuses["imdb_episodes"]["state"] == expected_state


def test_read_connections_are_truly_read_only(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "DATA_DIR", tmp_path / "data")
    db_path = get_meta_db_path(create_dir=False)

    # Missing DB: reads see an empty schema and nothing is created on disk.
    conn = open_meta_connection(readonly=True)
    try:
        assert conn.execute("SELECT COUNT(*) FROM imdb_titles").fetchone()[0] == 0
    finally:
        conn.close()
    assert not db_path.exists()
    assert meta_sync_service.get_all_source_statuses()  # seeded idle rows, in memory
    assert not db_path.exists()

    # Existing DB: the read connection cannot write.
    open_meta_connection().close()  # write path creates the schema
    assert db_path.exists()
    conn = open_meta_connection(readonly=True)
    try:
        with pytest.raises(sqlite3.OperationalError):
            conn.execute(
                "INSERT INTO meta_source_status (source, state, row_count) VALUES ('x', 'idle', 0)"
            )
    finally:
        conn.close()


async def test_omdb_proxy_uses_shared_omdb_budget(api_client, tmp_path, monkeypatch, respx_mock):
    from app.services.omdb_service import omdb_service

    monkeypatch.setattr(settings, "AI_API_KEY", API_KEY)
    monkeypatch.setattr(settings, "DATA_DIR", tmp_path)
    monkeypatch.setattr(settings, "OMDB_API_KEY", "omdb-key-test")
    monkeypatch.setattr(settings, "OMDB_DAILY_LIMIT", 10)
    monkeypatch.setattr(omdb_service, "real_request_count", 9)
    headers = {"X-API-Key": API_KEY}
    route = respx_mock.get("https://www.omdbapi.com/").respond(
        200, json={"Title": "X", "Response": "True"}
    )

    r1 = await api_client.get("/api/meta/proxy/omdb?imdbId=tt0000001", headers=headers)
    assert r1.status_code == 200
    assert omdb_service.real_request_count == 10  # charged to the shared budget

    r2 = await api_client.get("/api/meta/proxy/omdb?imdbId=tt0000002", headers=headers)
    assert r2.status_code == 429
    assert route.call_count == 1
    # Cache hits never consume the budget.
    r3 = await api_client.get("/api/meta/proxy/omdb?imdbId=tt0000001", headers=headers)
    assert r3.status_code == 200 and r3.json()["cached"] is True


async def test_meta_rate_limit_per_key(api_client, tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "AI_API_KEY", API_KEY)
    monkeypatch.setattr(settings, "DATA_DIR", tmp_path)
    monkeypatch.setattr(settings, "META_RATE_LIMIT_PER_MINUTE", 2)
    headers = {"X-API-Key": API_KEY}
    assert (await api_client.get("/api/meta/status", headers=headers)).status_code == 200
    assert (await api_client.get("/api/meta/status", headers=headers)).status_code == 200
    r = await api_client.get("/api/meta/status", headers=headers)
    assert r.status_code == 429
    assert int(r.headers["Retry-After"]) >= 1


async def test_kids_cert_safety_matrix_disambiguation_tmdbid_and_anime_synonyms(
    api_client, db_factory, tmp_path, monkeypatch,
):
    from app.services import meta_v2_v3_sync_service

    monkeypatch.setattr(db_module, "async_session_factory", db_factory)
    monkeypatch.setattr(settings, "AI_API_KEY", API_KEY)
    monkeypatch.setattr(settings, "DATA_DIR", tmp_path)

    basics_gz = _write_gz_lines(
        tmp_path / "title.basics.tsv.gz",
        [
            "tconst\ttitleType\tprimaryTitle\toriginalTitle\tisAdult\tstartYear\tendYear\truntimeMinutes\tgenres",
            "tt0133093\tmovie\tThe Matrix\tThe Matrix\t0\t1999\t\\N\t136\tAction,Sci-Fi",
            "tt0070379\tmovie\tMatrix\tMatrix\t0\t1973\t\\N\t90\tDrama",
        ],
    )
    ratings_gz = _write_gz_lines(
        tmp_path / "title.ratings.tsv.gz",
        [
            "tconst\taverageRating\tnumVotes",
            "tt0133093\t8.7\t2000000",
        ],
    )
    tmdb_movies_gz = _write_gz_lines(
        tmp_path / "movie_ids.json.gz",
        [
            json.dumps({"id": 373223, "original_title": "Matrix", "popularity": 5.0, "adult": False}),
            json.dumps({"id": 603, "original_title": "The Matrix", "popularity": 95.0, "adult": False}),
        ],
    )
    akas_gz = _write_gz_lines(
        tmp_path / "title.akas.tsv.gz",
        [
            "titleId\tordering\ttitle\tregion\tlanguage\ttypes\tattributes\tisOriginalTitle",
            "tt0133093\t1\tMatrix\tFR\tfra\t\\N\t\\N\t0",
        ],
    )
    meta_sync_service.import_imdb_basics_file(basics_gz)
    meta_sync_service.import_imdb_ratings_file(ratings_gz)
    meta_sync_service.import_imdb_akas_file(akas_gz)
    meta_sync_service.import_tmdb_export_file(tmdb_movies_gz, media_type="movie")

    # Seed unreliable Media.content_rating="TP" for Breaking Bad (must NEVER override/leak!)
    async with db_factory() as db:
        db.add(Media(
            rating_key="m-matrix-polluted",
            server_id=build_server_id("acc1"),
            filter="all",
            sort_order="default",
            library_section_id="xtream",
            title="The Matrix",
            type="movie",
            tmdb_id="603",
            imdb_id="tt0133093",
            content_rating="TP",
            is_in_allowed_categories=True,
            is_broken=False,
        ))
        await db.commit()

    # Anime synonyms: title="Sousou no Frieren", synonym="Frieren"
    anime_json = tmp_path / "anime.json"
    anime_json.write_text(
        json.dumps({
            "data": [{
                "title": "Sousou no Frieren",
                "synonyms": ["Frieren", "Frieren: Beyond Journey's End"],
                "type": "TV",
                "episodes": 28,
                "animeSeason": {"year": 2023},
                "sources": [
                    "https://myanimelist.net/anime/52991",
                    "https://anilist.co/anime/154587",
                ],
            }]
        }),
        encoding="utf-8",
    )
    assert meta_v2_v3_sync_service.import_anime_offline_file(anime_json) == 1

    headers = {"X-API-Key": API_KEY}
    r = await api_client.post(
        "/api/meta/lookup",
        headers=headers,
        json={
            "items": [
                # 1. "Matrix" 1999 must get tmdbId=603 (NOT 373223 from 1973!) and NOT "TP"
                {"title": "Matrix", "year": 1999, "type": "movie"},
                # 2. tmdbId=603 alone must resolve IMDb rating=8.7 and year=1999
                {"tmdbId": 603, "type": "movie"},
                # 3. "Frieren" must match "Sousou no Frieren" via anime_synonyms
                {"title": "Frieren", "year": 2023, "type": "show"},
            ]
        },
    )
    assert r.status_code == 200
    res = r.json()["results"]

    assert res[0]["imdbId"] == "tt0133093"
    assert res[0]["tmdbId"] == 603
    assert res[0]["certification"] is None  # never polluted "TP"

    assert res[1]["matched"] is True
    assert res[1]["imdbId"] == "tt0133093"
    assert res[1]["rating"] == 8.7
    assert res[1]["year"] == 1999

    assert res[2]["malId"] == 52991
    assert res[2]["anilistId"] == 154587
    assert res[2]["sources"]["malId"] == "anime_offline"


# ── Review 2eaa7f4: anime false positives, Jikan latency, matchMethod ───────


def _seed_tmdb_detail(media_type: str, tmdb_id: int, title: str, year: int, genres: str) -> None:
    conn = open_meta_connection()
    try:
        conn.execute(
            "INSERT OR REPLACE INTO tmdb_details (media_type, tmdb_id, imdb_id, title, "
            "original_title, release_year, genres, adult, fetched_at) "
            "VALUES (?, ?, NULL, ?, ?, ?, ?, 0, 1)",
            (media_type, tmdb_id, title, title, year, genres),
        )
        conn.commit()
    finally:
        conn.close()


def _seed_dune_anime(tmp_path: Path, year: int = 2021) -> None:
    from app.services import meta_v2_v3_sync_service

    anime_json = tmp_path / "anime-dune.json"
    anime_json.write_text(
        json.dumps({"data": [{
            "title": "Suna no Wakusei",
            "synonyms": ["Dune"],
            "type": "TV",
            "animeSeason": {"year": year},
            "sources": ["https://myanimelist.net/anime/36173", "https://anilist.co/anime/102452"],
        }]}),
        encoding="utf-8",
    )
    assert meta_v2_v3_sync_service.import_anime_offline_file(anime_json) == 1


async def test_live_action_title_never_gets_anime_ids_from_synonyms(
    api_client, db_factory, tmp_path, monkeypatch,
):
    monkeypatch.setattr(db_module, "async_session_factory", db_factory)
    monkeypatch.setattr(settings, "AI_API_KEY", API_KEY)
    monkeypatch.setattr(settings, "DATA_DIR", tmp_path)
    _seed_dune_anime(tmp_path)
    tmdb_gz = _write_gz_lines(
        tmp_path / "movie_ids.json.gz",
        [json.dumps({"id": 438631, "original_title": "Dune", "popularity": 90.0, "adult": False})],
    )
    meta_sync_service.import_tmdb_export_file(tmdb_gz, media_type="movie")
    _seed_tmdb_detail("movie", 438631, "Dune", 2021, "Science-Fiction, Aventure")

    r = await api_client.post(
        "/api/meta/lookup",
        headers={"X-API-Key": API_KEY},
        json={"items": [
            {"title": "Dune", "year": 2021, "type": "movie"},   # TMDb genres: live action
            {"title": "Dune", "type": "show"},                    # no year: synonym never counts
            {"tmdbId": 438631, "type": "movie"},
        ]},
    )
    assert r.status_code == 200
    res = r.json()["results"]
    for item in res:
        assert item["malId"] is None and item["anilistId"] is None
        assert "malId" not in item["sources"]
    assert res[0]["matchMethod"] == "title_year"
    assert res[2]["matchMethod"] == "id"


async def test_detail_drops_anime_ids_when_fetched_tmdb_genres_are_live_action(
    db_factory, tmp_path, monkeypatch,
):
    from app.services import meta_consolidator_service, meta_proxy_service

    monkeypatch.setattr(settings, "DATA_DIR", tmp_path)
    monkeypatch.setattr(settings, "TMDB_API_KEY", "k")
    monkeypatch.setattr(settings, "OMDB_API_KEY", "")
    _seed_dune_anime(tmp_path)

    async def fake_fetch(**kwargs):
        return {"tmdb_id": 438631, "imdb_id": "tt1160419", "genres": "Science-Fiction, Aventure",
                "release_year": 2021, "title": "Dune"}

    async def must_not_call(**kwargs):
        raise AssertionError("anime proxy must not be called for a live-action title")

    monkeypatch.setattr(meta_consolidator_service, "_fetch_and_cache_tmdb_detail", fake_fetch)
    monkeypatch.setattr(meta_proxy_service, "proxy_jikan", must_not_call)
    monkeypatch.setattr(meta_proxy_service, "proxy_anilist", must_not_call)

    async with db_factory() as db:
        body = await meta_consolidator_service.resolve_consolidated_media(
            db, title="Dune", year=2021, media_type="movie",
        )
    assert body["ids"]["malId"] is None
    assert body["ids"]["anilistId"] is None
    assert body["ids"]["kitsuId"] is None
    assert "mal" not in body["ratings"] and "anilist" not in body["ratings"]


async def test_detail_does_not_wait_for_a_hanging_jikan(db_factory, tmp_path, monkeypatch):
    from app.services import meta_consolidator_service, meta_proxy_service, meta_v2_v3_sync_service

    monkeypatch.setattr(settings, "DATA_DIR", tmp_path)
    monkeypatch.setattr(settings, "TMDB_API_KEY", "")
    monkeypatch.setattr(settings, "META_JIKAN_ENABLED", True)
    monkeypatch.setattr(settings, "META_DETAIL_PROVIDER_TIMEOUT_S", 0.5)
    anime_json = tmp_path / "anime.json"
    anime_json.write_text(json.dumps({"data": [{
        "title": "Sousou no Frieren", "type": "TV", "animeSeason": {"year": 2023},
        "sources": ["https://myanimelist.net/anime/52991"],
    }]}), encoding="utf-8")
    assert meta_v2_v3_sync_service.import_anime_offline_file(anime_json) == 1

    async def hanging_jikan(**kwargs):
        await asyncio.sleep(30)

    monkeypatch.setattr(meta_proxy_service, "proxy_jikan", hanging_jikan)
    loop = asyncio.get_running_loop()
    t0 = loop.time()
    async with db_factory() as db:
        body = await meta_consolidator_service.resolve_consolidated_media(
            db, title="Sousou no Frieren", year=2023, media_type="show",
        )
    assert loop.time() - t0 < 3.0
    assert body["ids"]["malId"] == 52991
    assert "mal" not in body["ratings"]


async def test_jikan_timeout_is_short_and_not_retried(tmp_path, monkeypatch, respx_mock):
    from app.services import meta_proxy_service
    from app.services.meta_proxy_service import MetaProxyError

    monkeypatch.setattr(settings, "DATA_DIR", tmp_path)
    monkeypatch.setattr(settings, "META_JIKAN_ENABLED", True)
    monkeypatch.setattr(meta_proxy_service, "_jikan_down_until", 0.0)
    route = respx_mock.get("https://api.jikan.moe/v4/anime/1").mock(
        side_effect=httpx.ReadTimeout("slow")
    )
    with pytest.raises(MetaProxyError):
        await meta_proxy_service.proxy_jikan(mal_id=1)
    assert route.call_count == 1
    # Cooldown: the next call fails fast without touching the network.
    with pytest.raises(MetaProxyError):
        await meta_proxy_service.proxy_jikan(mal_id=1)
    assert route.call_count == 1
    monkeypatch.setattr(meta_proxy_service, "_jikan_down_until", 0.0)


async def test_live_action_remakes_do_not_inherit_anime_ids_and_anime_resolve_tmdb_id(
    api_client, db_factory, tmp_path, monkeypatch,
):
    """Live-action remakes (One Piece 2023, Death Note 2017 movie) must NOT inherit
    anime IDs from the 1999/2006 anime; and Japanese anime series must resolve their
    tmdbId even when tmdb_exports stores a CJK original_title or primary_title."""
    from app.services import meta_v2_v3_sync_service

    monkeypatch.setattr(db_module, "async_session_factory", db_factory)
    monkeypatch.setattr(settings, "AI_API_KEY", API_KEY)
    monkeypatch.setattr(settings, "DATA_DIR", tmp_path)

    basics_gz = _write_gz_lines(
        tmp_path / "title.basics.tsv.gz",
        [
            "tconst\ttitleType\tprimaryTitle\toriginalTitle\tisAdult\tstartYear\tendYear\truntimeMinutes\tgenres",
            "tt0388629\ttvSeries\tOne Piece\tOne Piece\t0\t1999\t\\N\t24\tAnimation,Action,Adventure",
            "tt11737520\ttvSeries\tOne Piece\tOne Piece\t0\t2023\t\\N\t60\tAction,Adventure,Comedy",
            "tt0877057\ttvSeries\tDeath Note\tDesu nôto\t0\t2006\t2007\t24\tAnimation,Crime,Drama",
            "tt1241317\tmovie\tDeath Note\tDeath Note\t0\t2017\t\\N\t101\tAction,Crime,Drama",
        ],
    )
    tmdb_tv_gz = _write_gz_lines(
        tmp_path / "tv_series_ids.json.gz",
        [
            json.dumps({"id": 37854, "original_name": "ワンピース", "popularity": 200.0}),
            json.dumps({"id": 13916, "original_name": "DEATH NOTE", "popularity": 150.0}),
        ],
    )
    anime_json = tmp_path / "anime-offline.json"
    anime_json.write_text(
        json.dumps({
            "data": [
                {
                    "title": "One Piece",
                    "type": "TV",
                    "animeSeason": {"year": 1999},
                    "synonyms": ["ONE PIECE", "ワンピース"],
                    "sources": [
                        "https://myanimelist.net/anime/21",
                        "https://anilist.co/anime/21",
                    ],
                },
                {
                    "title": "Death Note",
                    "type": "TV",
                    "animeSeason": {"year": 2006},
                    "synonyms": ["Desu nôto", "デスノート"],
                    "sources": [
                        "https://myanimelist.net/anime/1535",
                        "https://anilist.co/anime/1535",
                    ],
                },
            ]
        }),
        encoding="utf-8",
    )

    assert meta_sync_service.import_imdb_basics_file(basics_gz) == 4
    assert meta_sync_service.import_tmdb_export_file(tmdb_tv_gz, media_type="show") == 2
    assert meta_v2_v3_sync_service.import_anime_offline_file(anime_json) == 2

    r = await api_client.post(
        "/api/meta/lookup",
        headers={"X-API-Key": API_KEY},
        json={
            "items": [
                {"title": "One Piece", "year": 2023, "type": "show"},
                {"title": "Death Note", "year": 2017, "type": "movie"},
                {"title": "One Piece", "year": 1999, "type": "show"},
                {"title": "Death Note", "year": 2006, "type": "show"},
            ]
        },
    )
    assert r.status_code == 200
    res = r.json()["results"]

    # Live-action remakes: NO anime IDs
    assert res[0]["imdbId"] == "tt11737520"
    assert res[0]["malId"] is None and res[0]["anilistId"] is None

    assert res[1]["imdbId"] == "tt1241317"
    assert res[1]["malId"] is None and res[1]["anilistId"] is None

    # Original anime: anime IDs AND tmdbId resolved via JP aka / primary_title
    assert res[2]["imdbId"] == "tt0388629"
    assert res[2]["malId"] == 21 and res[2]["anilistId"] == 21
    assert res[2]["tmdbId"] == 37854

    assert res[3]["imdbId"] == "tt0877057"
    assert res[3]["malId"] == 1535 and res[3]["anilistId"] == 1535
    assert res[3]["tmdbId"] == 13916


async def test_match_method_distinguishes_aka_fallback(
    api_client, db_factory, tmp_path, monkeypatch,
):
    """Localized/alternative title matches via imdb_akas must report aka_year / aka."""
    monkeypatch.setattr(db_module, "async_session_factory", db_factory)
    monkeypatch.setattr(settings, "AI_API_KEY", API_KEY)
    monkeypatch.setattr(settings, "DATA_DIR", tmp_path)

    basics_gz = _write_gz_lines(
        tmp_path / "title.basics.tsv.gz",
        [
            "tconst\ttitleType\tprimaryTitle\toriginalTitle\tisAdult\tstartYear\tendYear\truntimeMinutes\tgenres",
            "tt1675434\tmovie\tThe Intouchables\tIntouchables\t0\t2011\t\\N\t112\tBiography,Comedy,Drama",
            "tt0111161\tmovie\tThe Shawshank Redemption\tThe Shawshank Redemption\t0\t1994\t\\N\t142\tDrama",
        ],
    )
    akas_gz = _write_gz_lines(
        tmp_path / "title.akas.tsv.gz",
        [
            "titleId\tordering\ttitle\tregion\tlanguage\ttypes\tattributes\tisOriginalTitle",
            "tt0111161\t1\tLes Évadés\tFR\tfra\t\\N\t\\N\t0",
        ],
    )
    assert meta_sync_service.import_imdb_basics_file(basics_gz) == 2
    assert meta_sync_service.import_imdb_akas_file(akas_gz) == 1

    r = await api_client.post(
        "/api/meta/lookup",
        headers={"X-API-Key": API_KEY},
        json={
            "items": [
                {"title": "Les Évadés", "year": 1994, "type": "movie"},
                {"title": "Les Évadés", "type": "movie"},
                {"title": "The Shawshank Redemption", "year": 1994, "type": "movie"},
            ]
        },
    )
    assert r.status_code == 200
    res = r.json()["results"]
    assert res[0]["imdbId"] == "tt0111161" and res[0]["matchMethod"] == "aka_year"
    assert res[1]["imdbId"] == "tt0111161" and res[1]["matchMethod"] == "aka"
    assert res[2]["imdbId"] == "tt0111161" and res[2]["matchMethod"] == "title_year"


async def test_jikan_disabled_by_default_returns_503(
    api_client, db_factory, tmp_path, monkeypatch, respx_mock,
):
    """Jikan proxy is disabled by default (META_JIKAN_ENABLED=false) and fails fast with 503."""
    monkeypatch.setattr(db_module, "async_session_factory", db_factory)
    monkeypatch.setattr(settings, "AI_API_KEY", API_KEY)
    monkeypatch.setattr(settings, "DATA_DIR", tmp_path)
    monkeypatch.setattr(settings, "META_JIKAN_ENABLED", False)

    route = respx_mock.get("https://api.jikan.moe/v4/anime/52991").respond(200, json={"data": {}})
    r = await api_client.get(
        "/api/meta/proxy/jikan/52991",
        headers={"X-API-Key": API_KEY},
    )
    assert r.status_code == 503
    assert route.call_count == 0



# ── Plan B1–B12 (docs/36-meta-api-evolutions-client.md) ──────────────────────


async def test_b1_confidence_scoring_and_diagnostics(
    api_client, db_factory, tmp_path, monkeypatch,
):
    """B1: deterministic confidence score, yearDelta, titleSimilarity, typeMatched, candidatesCount."""
    monkeypatch.setattr(db_module, "async_session_factory", db_factory)
    monkeypatch.setattr(settings, "AI_API_KEY", API_KEY)
    monkeypatch.setattr(settings, "DATA_DIR", tmp_path)
    monkeypatch.setattr(settings, "TMDB_API_KEY", "")

    basics_gz = _write_gz_lines(
        tmp_path / "title.basics.tsv.gz",
        [
            "tconst\ttitleType\tprimaryTitle\toriginalTitle\tisAdult\tstartYear\tendYear\truntimeMinutes\tgenres",
            "tt0816692\tmovie\tInterstellar\tInterstellar\t0\t2014\t\\N\t169\tSci-Fi",
            "tt1000001\tmovie\tCrash\tCrash\t0\t2004\t\\N\t112\tDrama",
            "tt1000002\tmovie\tCrash\tCrash\t0\t2004\t\\N\t95\tThriller",
            "tt2000001\tmovie\tDune\tDune\t0\t2021\t\\N\t155\tSci-Fi",
        ],
    )
    ratings_gz = _write_gz_lines(
        tmp_path / "title.ratings.tsv.gz",
        [
            "tconst\taverageRating\tnumVotes",
            "tt0816692\t8.7\t2100000",
            "tt1000001\t7.8\t450000",
            "tt1000002\t5.1\t200",
            "tt2000001\t8.0\t800000",
        ],
    )
    akas_gz = _write_gz_lines(
        tmp_path / "title.akas.tsv.gz",
        [
            "titleId\tordering\ttitle\tregion\tlanguage\ttypes\tattributes\tisOriginalTitle",
            "tt2000001\t1\tDune Première Partie\tFR\tfra\t\\N\t\\N\t0",
        ],
    )
    meta_sync_service.import_imdb_basics_file(basics_gz)
    meta_sync_service.import_imdb_ratings_file(ratings_gz)
    meta_sync_service.import_imdb_akas_file(akas_gz)

    headers = {"X-API-Key": API_KEY}
    r = await api_client.post(
        "/api/meta/lookup",
        headers=headers,
        json={
            "items": [
                # 0: Match by ID -> 1.0
                {"imdbId": "tt0816692", "type": "movie"},
                # 1: Exact title + year -> >= 0.9
                {"title": "Interstellar", "year": 2014, "type": "movie"},
                # 2: Homonym with 1-year delta -> lower score (-0.15)
                {"title": "Interstellar", "year": 2015, "type": "movie"},
                # 3: Inverted type (movie queried as show by imdbId) -> capped at 0.4
                {"imdbId": "tt0816692", "type": "show"},
                # 4: Two tied candidates ("Crash" 2004) -> capped at 0.6
                {"title": "Crash", "year": 2004, "type": "movie"},
                # 5: aka_year -> -0.05 vs title_year
                {"title": "Dune Première Partie", "year": 2021, "type": "movie"},
            ]
        },
    )
    assert r.status_code == 200
    res = r.json()["results"]

    # 0: ID match
    assert res[0]["matchMethod"] == "id"
    assert res[0]["confidence"] == 1.0
    assert res[0]["typeMatched"] is True
    assert res[0]["candidatesCount"] == 1

    # 1: Exact title+year
    assert res[1]["matchMethod"] == "title_year"
    assert res[1]["yearDelta"] == 0
    assert res[1]["titleSimilarity"] == 1.0
    assert res[1]["typeMatched"] is True
    assert res[1]["candidatesCount"] == 1
    assert res[1]["confidence"] >= 0.9

    # 2: 1-year delta reduces score
    assert res[2]["yearDelta"] == 1
    assert res[2]["confidence"] < res[1]["confidence"]
    assert res[2]["confidence"] == pytest.approx(res[1]["confidence"] - 0.15, abs=0.002)

    # 3: Inverted type caps score at 0.4
    assert res[3]["typeMatched"] is False
    assert res[3]["confidence"] <= 0.4

    # 4: Two tied candidates cap score at 0.6
    assert res[4]["candidatesCount"] == 2
    assert res[4]["confidence"] <= 0.6

    # 5: aka_year costs -0.05 vs exact title_year
    assert res[5]["matchMethod"] == "aka_year"
    assert res[5]["confidence"] == pytest.approx(res[1]["confidence"] - 0.05, abs=0.002)

    # /resolve also exposes B1 confidence fields
    r_res = await api_client.post(
        "/api/meta/resolve",
        headers=headers,
        json={"imdbId": "tt0816692", "type": "movie"},
    )
    assert r_res.status_code == 200
    body = r_res.json()
    assert body["confidence"] == 1.0
    assert body["typeMatched"] is True
    assert body["candidatesCount"] == 1


async def test_b2_lookup_extended_ids_and_titles(
    api_client, db_factory, tmp_path, monkeypatch,
):
    """B2: tvdbId, malId, anilistId, originalTitle, altTitles, unknown ID fallback, empty item."""
    from app.services import meta_v2_v3_sync_service

    monkeypatch.setattr(db_module, "async_session_factory", db_factory)
    monkeypatch.setattr(settings, "AI_API_KEY", API_KEY)
    monkeypatch.setattr(settings, "DATA_DIR", tmp_path)
    monkeypatch.setattr(settings, "TMDB_API_KEY", "")

    basics_gz = _write_gz_lines(
        tmp_path / "title.basics.tsv.gz",
        [
            "tconst\ttitleType\tprimaryTitle\toriginalTitle\tisAdult\tstartYear\tendYear\truntimeMinutes\tgenres",
            "tt0903747\ttvSeries\tBreaking Bad\tBreaking Bad\t0\t2008\t2013\t49\tCrime,Drama",
            "tt0111161\tmovie\tThe Shawshank Redemption\tThe Shawshank Redemption\t0\t1994\t\\N\t142\tDrama",
        ],
    )
    meta_sync_service.import_imdb_basics_file(basics_gz)

    meta_v2_v3_sync_service.upsert_tvmaze_shows([
        {
            "id": 169,
            "name": "Breaking Bad",
            "premiered": "2008-01-20",
            "externals": {"imdb": "tt0903747", "thetvdb": 81189},
            "rating": {"average": 9.3},
            "weight": 100,
            "genres": ["Drama", "Crime"],
        }
    ])

    anime_json = tmp_path / "anime_b2.json"
    anime_json.write_text(
        json.dumps({
            "data": [
                {
                    "title": "Sousou no Frieren",
                    "type": "TV",
                    "episodes": 28,
                    "animeSeason": {"year": 2023},
                    "sources": [
                        "https://myanimelist.net/anime/52991",
                        "https://anilist.co/anime/154587",
                    ],
                }
            ]
        }),
        encoding="utf-8",
    )
    meta_v2_v3_sync_service.import_anime_offline_file(anime_json)

    r = await api_client.post(
        "/api/meta/lookup",
        headers={"X-API-Key": API_KEY},
        json={
            "items": [
                # 0: tvdbId alone
                {"tvdbId": 81189, "type": "show"},
                # 1: malId alone
                {"malId": 52991, "type": "show"},
                # 2: anilistId alone
                {"anilistId": 154587, "type": "show"},
                # 3: originalTitle used when localized title does not match
                {"title": "Les Évadés Inconnus", "originalTitle": "The Shawshank Redemption", "year": 1994, "type": "movie"},
                # 4: altTitles used -> aka_year
                {"title": "Titre Local Inconnu", "altTitles": ["The Shawshank Redemption"], "year": 1994, "type": "movie"},
                # 5: Unknown ID falls back to title
                {"imdbId": "tt9999999", "title": "The Shawshank Redemption", "year": 1994, "type": "movie"},
                # 6: Empty item -> matched=False without 422 for the batch
                {},
            ]
        },
    )
    assert r.status_code == 200
    res = r.json()["results"]
    assert len(res) == 7

    assert res[0]["matched"] is True and res[0]["matchMethod"] == "id"
    assert res[0]["tvdbId"] == 81189 and res[0]["imdbId"] == "tt0903747"

    assert res[1]["matched"] is True and res[1]["matchMethod"] == "id"
    assert res[1]["malId"] == 52991 and res[1]["anilistId"] == 154587

    assert res[2]["matched"] is True and res[2]["matchMethod"] == "id"
    assert res[2]["anilistId"] == 154587 and res[2]["malId"] == 52991

    assert res[3]["matched"] is True and res[3]["imdbId"] == "tt0111161"
    assert res[3]["matchMethod"] == "title_year"

    assert res[4]["matched"] is True and res[4]["imdbId"] == "tt0111161"
    assert res[4]["matchMethod"] == "aka_year"

    assert res[5]["matched"] is True and res[5]["imdbId"] == "tt0111161"
    assert res[5]["matchMethod"] == "title_year"

    assert res[6]["matched"] is False and res[6]["matchMethod"] is None


@pytest.mark.parametrize(
    "raw_fr,expected_fr,expected_fr_raw,expected_age",
    [
        ("TP", "TP", None, 0),
        ("U", "TP", None, 0),
        ("Tous publics", "TP", None, 0),
        ("0", "TP", None, 0),
        ("10", "10", None, 10),
        ("-10", "10", None, 10),
        ("12", "12", None, 12),
        ("-12", "12", None, 12),
        ("16", "16", None, 16),
        ("18", "18", None, 18),
        ("WeirdRating", None, "WeirdRating", None),
    ],
)
def test_b5_certification_fr_mapping(raw_fr, expected_fr, expected_fr_raw, expected_age):
    """B5: closed FR certification mapping table + certFrRaw fallback."""
    from app.services.meta_certification import normalize_certifications

    res = normalize_certifications(raw_cert_fr=raw_fr)
    assert res["certFr"] == expected_fr
    assert res["certFrRaw"] == expected_fr_raw
    assert res["minAge"] == expected_age


@pytest.mark.parametrize(
    "raw_us,expected_us,expected_us_raw,expected_age",
    [
        ("G", "G", None, 0),
        ("PG", "PG", None, 10),
        ("PG-13", "PG-13", None, 13),
        ("R", "R", None, 17),
        ("NC-17", "NC-17", None, 18),
        ("TV-Y", "TV-Y", None, 0),
        ("TV-Y7", "TV-Y7", None, 7),
        ("TV-G", "TV-G", None, 0),
        ("TV-PG", "TV-PG", None, 10),
        ("TV-14", "TV-14", None, 14),
        ("TV-MA", "TV-MA", None, 17),
        ("UnknownUS", None, "UnknownUS", None),
    ],
)
def test_b5_certification_us_mapping(raw_us, expected_us, expected_us_raw, expected_age):
    """B5: closed US certification mapping table + certUsRaw fallback."""
    from app.services.meta_certification import normalize_certifications

    res = normalize_certifications(raw_cert_us=raw_us)
    assert res["certUs"] == expected_us
    assert res["certUsRaw"] == expected_us_raw
    assert res["minAge"] == expected_age


def test_b5_min_age_priority_and_is_adult():
    """B5: priority isAdult=18 > certFr > certUs > certification."""
    from app.services.meta_certification import normalize_certifications

    # isAdult forces 18 even if certFr is TP
    r_adult = normalize_certifications(raw_cert_fr="TP", raw_cert_us="G", is_adult=True)
    assert r_adult["minAge"] == 18

    # certFr takes priority over certUs
    r_fr = normalize_certifications(raw_cert_fr="12", raw_cert_us="R")
    assert r_fr["minAge"] == 12

    # certUs used when certFr missing/unmappable
    r_us = normalize_certifications(raw_cert_fr="CustomFR", raw_cert_us="PG-13")
    assert r_us["certFr"] is None and r_us["certFrRaw"] == "CustomFR"
    assert r_us["minAge"] == 13


async def test_b6_lookup_enqueues_missing_tmdb_details_and_enriches_next_call(
    api_client, db_factory, tmp_path, monkeypatch, respx_mock,
):
    """B6: lookup enqueues missing tmdb_details in background without slowing response; next lookup has certFr."""
    from app.services import meta_prefetch_service

    meta_prefetch_service.reset_prefetch_state()
    monkeypatch.setattr(db_module, "async_session_factory", db_factory)
    monkeypatch.setattr(settings, "AI_API_KEY", API_KEY)
    monkeypatch.setattr(settings, "DATA_DIR", tmp_path)
    monkeypatch.setattr(settings, "TMDB_API_KEY", "tmdb-key-b6")
    monkeypatch.setattr(settings, "META_DETAILS_PREFETCH_ENABLED", True)
    monkeypatch.setattr(settings, "META_DETAILS_PREFETCH_INTERVAL_S", 0.0)

    tmdb_movies_gz = _write_gz_lines(
        tmp_path / "movie_ids.json.gz",
        [json.dumps({"id": 27205, "original_title": "Inception", "popularity": 95.0, "adult": False})],
    )
    meta_sync_service.import_tmdb_export_file(tmdb_movies_gz, media_type="movie")

    tmdb_route = respx_mock.get("https://api.themoviedb.org/3/movie/27205").respond(
        200,
        json={
            "id": 27205,
            "title": "Inception",
            "original_title": "Inception",
            "release_date": "2010-07-16",
            "adult": False,
            "vote_average": 8.4,
            "vote_count": 35000,
            "genres": [{"id": 28, "name": "Action"}, {"id": 878, "name": "Science-Fiction"}],
            "external_ids": {"imdb_id": "tt1375666"},
            "release_dates": {
                "results": [
                    {"iso_3166_1": "FR", "release_dates": [{"certification": "U"}]},
                    {"iso_3166_1": "US", "release_dates": [{"certification": "PG-13"}]},
                ]
            },
        },
    )

    headers = {"X-API-Key": API_KEY}
    r1 = await api_client.post(
        "/api/meta/lookup",
        headers=headers,
        json={"items": [{"tmdbId": 27205, "type": "movie"}]},
    )
    assert r1.status_code == 200
    item1 = r1.json()["results"][0]
    assert item1["matched"] is True
    assert item1["detailsPending"] is True
    assert item1["certFr"] is None

    # Wait for background prefetch task to finish
    await meta_prefetch_service.wait_prefetch_idle(timeout=5.0)
    assert tmdb_route.call_count == 1

    # Second lookup returns enriched certFr (normalized U -> TP), minAge, genreList, detailsPending=None
    r2 = await api_client.post(
        "/api/meta/lookup",
        headers=headers,
        json={"items": [{"tmdbId": 27205, "type": "movie"}]},
    )
    assert r2.status_code == 200
    item2 = r2.json()["results"][0]
    assert item2["detailsPending"] is None
    assert item2["certFr"] == "TP"
    assert item2["certUs"] == "PG-13"
    assert item2["minAge"] == 0
    assert item2["genreList"] == ["Action", "Science-Fiction"]
    meta_prefetch_service.reset_prefetch_state()


async def test_b4_resolve_batch_order_isolation_and_limits(
    api_client, db_factory, tmp_path, monkeypatch,
):
    """B4: /resolve/batch preserves order, isolates invalid items, rejects >50 with 422, counts 1 per item in rate limit."""
    from app.utils import rate_limit

    monkeypatch.setattr(db_module, "async_session_factory", db_factory)
    monkeypatch.setattr(settings, "AI_API_KEY", API_KEY)
    monkeypatch.setattr(settings, "DATA_DIR", tmp_path)
    monkeypatch.setattr(settings, "TMDB_API_KEY", "")
    monkeypatch.setattr(settings, "OMDB_API_KEY", "")
    monkeypatch.setattr(settings, "META_RATE_LIMIT_PER_MINUTE", 5)
    rate_limit.meta_rate_limiter.reset()

    basics_gz = _write_gz_lines(
        tmp_path / "title.basics.tsv.gz",
        [
            "tconst\ttitleType\tprimaryTitle\toriginalTitle\tisAdult\tstartYear\tendYear\truntimeMinutes\tgenres",
            "tt0816692\tmovie\tInterstellar\tInterstellar\t0\t2014\t\\N\t169\tSci-Fi",
            "tt0133093\tmovie\tThe Matrix\tThe Matrix\t0\t1999\t\\N\t136\tAction",
        ],
    )
    meta_sync_service.import_imdb_basics_file(basics_gz)

    headers = {"X-API-Key": API_KEY}
    r = await api_client.post(
        "/api/meta/resolve/batch",
        headers=headers,
        json={
            "items": [
                {"imdbId": "tt0816692", "type": "movie"},
                {"imdbId": "not-valid-imdb", "type": "movie"},  # invalid item -> ok=False
                {"imdbId": "tt0133093", "type": "movie"},
            ],
            "refresh": False,
        },
    )
    assert r.status_code == 200
    results = r.json()["results"]
    assert [x["index"] for x in results] == [0, 1, 2]
    assert results[0]["ok"] is True and results[0]["data"]["ids"]["imdbId"] == "tt0816692"
    assert results[1]["ok"] is False and results[1]["error"] and results[1]["data"] is None
    assert results[2]["ok"] is True and results[2]["data"]["ids"]["imdbId"] == "tt0133093"

    # Rate limit counted 3 hits (1 per item); a 3-item batch now exceeds limit=5 -> 429
    r_429 = await api_client.post(
        "/api/meta/resolve/batch",
        headers=headers,
        json={"items": [{"title": "A"}, {"title": "B"}, {"title": "C"}]},
    )
    assert r_429.status_code == 429

    # > 50 items -> 422
    monkeypatch.setattr(settings, "META_RATE_LIMIT_PER_MINUTE", 0)
    r_51 = await api_client.post(
        "/api/meta/resolve/batch",
        headers=headers,
        json={"items": [{"title": f"Movie {i}"} for i in range(51)]},
    )
    assert r_51.status_code == 422
    rate_limit.meta_rate_limiter.reset()


async def test_b3_seasons_and_episodes_sorted_cached_and_errors(
    api_client, db_factory, tmp_path, monkeypatch, respx_mock,
):
    """B3: GET /seasons/{imdbId} & /{seasonNumber} sorted, cached, 404 on unknown, 503 when disabled."""
    monkeypatch.setattr(db_module, "async_session_factory", db_factory)
    monkeypatch.setattr(settings, "AI_API_KEY", API_KEY)
    monkeypatch.setattr(settings, "DATA_DIR", tmp_path)
    monkeypatch.setattr(settings, "TMDB_API_KEY", "tmdb-key-b3")
    monkeypatch.setattr(settings, "META_SEASONS_ENABLED", True)

    find_route = respx_mock.get("https://api.themoviedb.org/3/find/tt0903747").respond(
        200, json={"tv_results": [{"id": 1396}], "movie_results": []},
    )
    tv_route = respx_mock.get("https://api.themoviedb.org/3/tv/1396").respond(
        200,
        json={
            "id": 1396,
            "seasons": [
                {"season_number": 2, "name": "Saison 2", "overview": "S2", "poster_path": "/s2.jpg", "air_date": "2009-03-08", "episode_count": 13},
                {"season_number": 1, "name": "Saison 1", "overview": "S1", "poster_path": "/s1.jpg", "air_date": "2008-01-20", "episode_count": 7},
            ],
        },
    )
    s1_route = respx_mock.get("https://api.themoviedb.org/3/tv/1396/season/1").respond(
        200,
        json={
            "episodes": [
                {"episode_number": 2, "name": "Cat's in the Bag...", "overview": "Ep2", "still_path": "/e2.jpg", "air_date": "2008-01-27", "runtime": 48, "vote_average": 8.4},
                {"episode_number": 1, "name": "Pilot", "overview": "Ep1", "still_path": "/e1.jpg", "air_date": "2008-01-20", "runtime": 58, "vote_average": 8.9},
            ]
        },
    )
    respx_mock.get("https://api.themoviedb.org/3/tv/1396/season/99").respond(404, json={})

    headers = {"X-API-Key": API_KEY}
    r1 = await api_client.get("/api/meta/seasons/tt0903747?lang=fr", headers=headers)
    assert r1.status_code == 200
    seasons = r1.json()["seasons"]
    assert [s["seasonNumber"] for s in seasons] == [1, 2]
    assert seasons[0]["posterUrl"] == "https://image.tmdb.org/t/p/w500/s1.jpg"
    assert "etag" in r1.headers and "max-age=" in r1.headers.get("cache-control", "")

    # Second call served from cache (0 extra upstream calls) + ETag 304 check (B9)
    r2 = await api_client.get("/api/meta/seasons/tt0903747?lang=fr", headers=headers)
    assert r2.status_code == 200
    assert tv_route.call_count == 1 and find_route.call_count == 1

    r_304 = await api_client.get(
        "/api/meta/seasons/tt0903747?lang=fr",
        headers={**headers, "If-None-Match": r1.headers["etag"]},
    )
    assert r_304.status_code == 304

    # Season episodes sorted + cached
    re1 = await api_client.get("/api/meta/seasons/tt0903747/1?lang=fr", headers=headers)
    assert re1.status_code == 200
    eps = re1.json()["episodes"]
    assert [e["episodeNumber"] for e in eps] == [1, 2]
    assert eps[0]["stillUrl"] == "https://image.tmdb.org/t/p/w500/e1.jpg"
    assert eps[0]["rating"] == 8.9
    re2 = await api_client.get("/api/meta/seasons/tt0903747/1?lang=fr", headers=headers)
    assert re2.status_code == 200 and s1_route.call_count == 1

    # Missing season -> 404
    r404 = await api_client.get("/api/meta/seasons/tt0903747/99?lang=fr", headers=headers)
    assert r404.status_code == 404

    # Disabled -> 503
    monkeypatch.setattr(settings, "META_SEASONS_ENABLED", False)
    r503 = await api_client.get("/api/meta/seasons/tt0903747?lang=fr", headers=headers)
    assert r503.status_code == 503


async def test_b7_b8_b11_cast_crew_genres_trailers_collection(
    api_client, db_factory, tmp_path, monkeypatch, respx_mock,
):
    """B7/B8/B11: structured cast (sorted by order), crew, genreList, trailers, collection; legacy fields preserved."""
    monkeypatch.setattr(db_module, "async_session_factory", db_factory)
    monkeypatch.setattr(settings, "AI_API_KEY", API_KEY)
    monkeypatch.setattr(settings, "DATA_DIR", tmp_path)
    monkeypatch.setattr(settings, "TMDB_API_KEY", "tmdb-key-b7")
    monkeypatch.setattr(settings, "OMDB_API_KEY", "omdb-key-b7")
    monkeypatch.setattr(settings, "THETVDB_API_KEY", "")
    monkeypatch.setattr(settings, "FANART_API_KEY", "")

    respx_mock.get("https://api.themoviedb.org/3/movie/603").respond(
        200,
        json={
            "id": 603,
            "title": "Matrix",
            "original_title": "The Matrix",
            "release_date": "1999-03-31",
            "adult": False,
            "vote_average": 8.2,
            "vote_count": 25000,
            "genres": [{"id": 28, "name": "Action"}, {"id": 878, "name": "Science-Fiction"}],
            "external_ids": {"imdb_id": "tt0133093"},
            "release_dates": {"results": [{"iso_3166_1": "FR", "release_dates": [{"certification": "12"}]}]},
            "belongs_to_collection": {
                "id": 2344,
                "name": "The Matrix Collection",
                "poster_path": "/matrix_col.jpg",
            },
            "credits": {
                "cast": [
                    {"id": 2975, "name": "Laurence Fishburne", "character": "Morpheus", "profile_path": "/lf.jpg", "order": 1},
                    {"id": 6384, "name": "Keanu Reeves", "character": "Neo", "profile_path": "/kr.jpg", "order": 0},
                ],
                "crew": [
                    {"id": 9340, "name": "Lana Wachowski", "job": "Director", "department": "Directing", "profile_path": "/lw.jpg"},
                    {"id": 9339, "name": "Lilly Wachowski", "job": "Writer", "department": "Writing", "profile_path": None},
                    {"id": 9999, "name": "Ignored Gaffer", "job": "Gaffer", "department": "Lighting", "profile_path": None},
                ],
            },
            "videos": {
                "results": [
                    {"site": "YouTube", "key": "vKQi3bBA1y8", "name": "Official Trailer", "type": "Trailer", "iso_639_1": "en"},
                    {"site": "YouTube", "key": "clip123", "name": "Behind the Scenes", "type": "Featurette", "iso_639_1": "en"},
                ]
            },
        },
    )
    respx_mock.get("https://www.omdbapi.com/").respond(
        200,
        json={
            "Response": "True",
            "Title": "The Matrix",
            "Director": "Lana Wachowski, Lilly Wachowski",
            "Actors": "Keanu Reeves, Laurence Fishburne",
            "Rated": "R",
        },
    )

    headers = {"X-API-Key": API_KEY}
    r = await api_client.get("/api/meta/detail?tmdbId=603&type=movie", headers=headers)
    assert r.status_code == 200
    body = r.json()

    # Historical strings preserved
    assert body["genres"] == "Action, Science-Fiction"
    assert body["director"] == "Lana Wachowski, Lilly Wachowski"
    assert body["actors"] == "Keanu Reeves, Laurence Fishburne"

    # B8 genreList
    assert body["genreList"] == ["Action", "Science-Fiction"]

    # B7 cast sorted by order + crew filtered
    assert [c["name"] for c in body["cast"]] == ["Keanu Reeves", "Laurence Fishburne"]
    assert body["cast"][0]["tmdbPersonId"] == 6384
    assert body["cast"][0]["profileUrl"] == "https://image.tmdb.org/t/p/w185/kr.jpg"
    assert [c["job"] for c in body["crew"]] == ["Director", "Writer"]

    # B11 trailers & collection
    assert len(body["trailers"]) == 1
    assert body["trailers"][0]["key"] == "vKQi3bBA1y8"
    assert body["collection"] == {
        "tmdbId": 2344,
        "name": "The Matrix Collection",
        "posterUrl": "https://image.tmdb.org/t/p/w500/matrix_col.jpg",
    }

    # B9 ETag + 304 on /detail
    assert "etag" in r.headers and "private, max-age=3600" in r.headers.get("cache-control", "")
    r304 = await api_client.get(
        "/api/meta/detail?tmdbId=603&type=movie",
        headers={**headers, "If-None-Match": r.headers["etag"]},
    )
    assert r304.status_code == 304


async def test_b9_b10_status_features_api_version_and_etag(
    api_client, db_factory, tmp_path, monkeypatch,
):
    """B9/B10: /status returns features dict, apiVersion=2, ETag and 304 on If-None-Match."""
    monkeypatch.setattr(db_module, "async_session_factory", db_factory)
    monkeypatch.setattr(settings, "AI_API_KEY", API_KEY)
    monkeypatch.setattr(settings, "DATA_DIR", tmp_path)
    monkeypatch.setattr(settings, "TMDB_API_KEY", "tmdb-key")
    monkeypatch.setattr(settings, "OMDB_API_KEY", "")
    monkeypatch.setattr(settings, "META_IMDB_INCLUDE_EPISODES", False)
    monkeypatch.setattr(settings, "META_JIKAN_ENABLED", False)
    monkeypatch.setattr(settings, "META_SEASONS_ENABLED", True)
    monkeypatch.setattr(settings, "META_DETAILS_PREFETCH_ENABLED", True)

    headers = {"X-API-Key": API_KEY}
    r = await api_client.get("/api/meta/status", headers=headers)
    assert r.status_code == 200
    body = r.json()
    assert body["apiVersion"] == 2
    assert body["features"] == {
        "episodes": False,
        "seasons": True,
        "jikan": False,
        "omdbProxy": False,
        "resolveBatch": True,
        "detailsPrefetch": True,
    }
    assert "etag" in r.headers and "private, max-age=60" in r.headers.get("cache-control", "")

    r304 = await api_client.get(
        "/api/meta/status",
        headers={**headers, "If-None-Match": r.headers["etag"]},
    )
    assert r304.status_code == 304


async def test_b12_resolve_wait_short_returns_partial_and_warms_cache(
    api_client, db_factory, tmp_path, monkeypatch, respx_mock,
):
    """B12: /resolve?wait=short returns immediately with partial=True and fills cache in background."""
    monkeypatch.setattr(db_module, "async_session_factory", db_factory)
    monkeypatch.setattr(settings, "AI_API_KEY", API_KEY)
    monkeypatch.setattr(settings, "DATA_DIR", tmp_path)
    monkeypatch.setattr(settings, "TMDB_API_KEY", "tmdb-key-b12")
    monkeypatch.setattr(settings, "OMDB_API_KEY", "")
    monkeypatch.setattr(settings, "THETVDB_API_KEY", "")
    monkeypatch.setattr(settings, "FANART_API_KEY", "")

    tmdb_route = respx_mock.get("https://api.themoviedb.org/3/movie/603").respond(
        200,
        json={
            "id": 603,
            "title": "Matrix",
            "original_title": "The Matrix",
            "release_date": "1999-03-31",
            "overview": "Un programmeur découvre la Matrice.",
            "adult": False,
            "vote_average": 8.2,
            "vote_count": 25000,
            "genres": [{"id": 28, "name": "Action"}],
            "external_ids": {"imdb_id": "tt0133093"},
            "release_dates": {"results": [{"iso_3166_1": "FR", "release_dates": [{"certification": "12"}]}]},
        },
    )

    headers = {"X-API-Key": API_KEY}
    r1 = await api_client.post(
        "/api/meta/resolve?wait=short",
        headers=headers,
        json={"tmdbId": 603, "type": "movie"},
    )
    assert r1.status_code == 200
    body1 = r1.json()
    assert body1["partial"] is True
    assert body1["overview"] is None

    # Allow background warm task to complete
    await asyncio.sleep(0.2)
    assert tmdb_route.call_count == 1

    # Second call with wait=short now hits warm cache -> partial=False + overview populated
    r2 = await api_client.post(
        "/api/meta/resolve?wait=short",
        headers=headers,
        json={"tmdbId": 603, "type": "movie"},
    )
    assert r2.status_code == 200
    body2 = r2.json()
    assert body2["partial"] is False
    assert body2["overview"] == "Un programmeur découvre la Matrice."
    assert body2["certFr"] == "12"


# ── Review of the PLAN B implementation (doc 36) ────────────────────────────


async def test_seasons_ignores_movie_tmdb_id_for_a_movie_imdb_id(tmp_path, monkeypatch, respx_mock):
    """B3: an imdbId resolving locally to a *movie* must not feed /tv/{movieId}: go through /find."""
    from app.services import meta_lookup_service, meta_seasons_service

    monkeypatch.setattr(settings, "DATA_DIR", tmp_path)
    monkeypatch.setattr(settings, "TMDB_API_KEY", "tmdb-key-guard")

    async def fake_lookup(_db, items):
        return [{"tmdbId": 603, "type": "movie", "typeMatched": False}]

    monkeypatch.setattr(meta_lookup_service, "batch_lookup", fake_lookup)
    find_route = respx_mock.get("https://api.themoviedb.org/3/find/tt0133093").respond(
        200, json={"tv_results": [{"id": 77777}], "movie_results": [{"id": 603}]},
    )
    assert await meta_seasons_service._resolve_tv_tmdb_id("tt0133093", None) == 77777
    assert find_route.call_count == 1

    async def show_lookup(_db, items):
        return [{"tmdbId": 1396, "type": "show", "typeMatched": True}]

    monkeypatch.setattr(meta_lookup_service, "batch_lookup", show_lookup)
    assert await meta_seasons_service._resolve_tv_tmdb_id("tt0903747", None) == 1396


async def test_seasons_lang_is_validated(api_client, tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "AI_API_KEY", API_KEY)
    monkeypatch.setattr(settings, "DATA_DIR", tmp_path)
    monkeypatch.setattr(settings, "META_SEASONS_ENABLED", True)
    headers = {"X-API-Key": API_KEY}
    for bad in ("francais", "fr_FR", "x" * 40):
        r = await api_client.get(f"/api/meta/seasons/tt0903747?lang={bad}", headers=headers)
        assert r.status_code == 422, bad
        r = await api_client.get(f"/api/meta/seasons/tt0903747/1?lang={bad}", headers=headers)
        assert r.status_code == 422, bad


_MATRIX_EXTRAS_PAYLOAD = {
    "id": 603,
    "title": "Matrix",
    "original_title": "The Matrix",
    "release_date": "1999-03-31",
    "adult": False,
    "genres": [{"id": 28, "name": "Action"}],
    "external_ids": {"imdb_id": "tt0133093"},
    "credits": {
        "cast": [{"id": 6384, "name": "Keanu Reeves", "character": "Neo", "profile_path": "/kr.jpg", "order": 0}],
        "crew": [{"id": 9340, "name": "Lana Wachowski", "job": "Director", "department": "Directing"}],
    },
    "videos": {"results": [{"site": "YouTube", "key": "vKQi3bBA1y8", "name": "Trailer", "type": "Trailer"}]},
    "belongs_to_collection": {"id": 2344, "name": "The Matrix Collection", "poster_path": "/c.jpg"},
}


async def test_detail_fetches_extras_when_tmdb_detail_row_is_local(
    api_client, db_factory, tmp_path, monkeypatch, respx_mock,
):
    """B7/B11: a title already in tmdb_details (sync/prefetch) must still get cast/crew/trailers."""
    monkeypatch.setattr(db_module, "async_session_factory", db_factory)
    monkeypatch.setattr(settings, "AI_API_KEY", API_KEY)
    monkeypatch.setattr(settings, "DATA_DIR", tmp_path)
    monkeypatch.setattr(settings, "TMDB_API_KEY", "tmdb-key-extras")
    monkeypatch.setattr(settings, "OMDB_API_KEY", "")
    monkeypatch.setattr(settings, "THETVDB_API_KEY", "")
    monkeypatch.setattr(settings, "FANART_API_KEY", "")
    _seed_tmdb_detail("movie", 603, "Matrix", 1999, "Action")

    route = respx_mock.get("https://api.themoviedb.org/3/movie/603").respond(200, json=_MATRIX_EXTRAS_PAYLOAD)
    headers = {"X-API-Key": API_KEY}

    # wait=short never blocks on the extras fetch: partial, filled in background.
    r_short = await api_client.post(
        "/api/meta/resolve?wait=short", headers=headers, json={"tmdbId": 603, "type": "movie"},
    )
    assert r_short.status_code == 200
    assert r_short.json()["partial"] is True
    from app.services import meta_proxy_service

    for _ in range(100):  # wait for the background warm task to cache the extras
        if await asyncio.to_thread(meta_proxy_service._cache_get, "tmdb_extras", "movie:603"):
            break
        await asyncio.sleep(0.05)

    r = await api_client.get("/api/meta/detail?tmdbId=603&type=movie", headers=headers)
    assert r.status_code == 200
    body = r.json()
    assert [c["name"] for c in body["cast"]] == ["Keanu Reeves"]
    assert [c["job"] for c in body["crew"]] == ["Director"]
    assert body["trailers"][0]["key"] == "vKQi3bBA1y8"
    assert body["collection"]["tmdbId"] == 2344
    assert route.call_count == 1  # background warm cached the extras; /detail did not refetch


async def test_prefetch_also_caches_extras(tmp_path, monkeypatch, respx_mock):
    from app.services import meta_prefetch_service, meta_proxy_service

    monkeypatch.setattr(settings, "DATA_DIR", tmp_path)
    monkeypatch.setattr(settings, "TMDB_API_KEY", "tmdb-key-prefetch")
    open_meta_connection().close()  # create schema
    route = respx_mock.get("https://api.themoviedb.org/3/movie/603").respond(200, json=_MATRIX_EXTRAS_PAYLOAD)

    async with httpx.AsyncClient() as client:
        await meta_prefetch_service._fetch_one(client, "movie", 603)

    assert route.call_count == 1
    assert "credits" in route.calls[0].request.url.params["append_to_response"]
    extras = meta_proxy_service._cache_get("tmdb_extras", "movie:603")
    assert isinstance(extras, dict)
    assert extras["cast"][0]["name"] == "Keanu Reeves"


async def test_wait_short_schedules_a_single_warm_task_per_key(db_factory, tmp_path, monkeypatch):
    from app.services import meta_consolidator_service

    monkeypatch.setattr(settings, "DATA_DIR", tmp_path)
    monkeypatch.setattr(settings, "TMDB_API_KEY", "tmdb-key-dedupe")
    monkeypatch.setattr(settings, "OMDB_API_KEY", "")
    monkeypatch.setattr(settings, "THETVDB_API_KEY", "")
    monkeypatch.setattr(settings, "FANART_API_KEY", "")
    open_meta_connection().close()
    scheduled: list = []

    def fake_create_background_task(coro, name=None):
        scheduled.append(name)
        coro.close()  # never run: the key stays in flight

    monkeypatch.setattr(meta_consolidator_service, "create_background_task", fake_create_background_task)
    meta_consolidator_service._SHORT_WARM_INFLIGHT.clear()
    try:
        for _ in range(3):
            body = await meta_consolidator_service.resolve_consolidated_media(
                None, tmdb_id=603, media_type="movie", wait="short",
            )
            assert body["partial"] is True
        assert scheduled == ["meta_resolve_short_warm"]
    finally:
        meta_consolidator_service._SHORT_WARM_INFLIGHT.clear()
