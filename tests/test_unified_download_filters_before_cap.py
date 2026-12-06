"""Unified download catalogue: filters act BEFORE the per-source cap.

Regression: `list_unified` fetched each source's first `cap` groups, then
filtered the merged cards — a match beyond the window vanished (and the page
reported zero results). Filters are now pushed into each source's query.
"""
from __future__ import annotations

from app.models.database import Media, PlexMediaItem, PlexServer
from app.services import unified_download_catalog_service as unified_catalog
from app.utils.server_id import build_plex_server_id, build_server_id
from app.utils.time import now_ms

XTREAM = build_server_id("accCap")
PLEX_CID = "cid-cap"
PLEX_SID = build_plex_server_id(PLEX_CID)
DAY_MS = 86_400_000


def _media(i: int, *, title: str, uid: str, year: int, added_at: int) -> Media:
    return Media(
        rating_key=f"x{i}", server_id=XTREAM, filter="all", sort_order="default",
        library_section_id="xtream", title=title, type="movie", year=year,
        unification_id=uid, page_offset=i, is_in_allowed_categories=True,
        is_broken=False, added_at=added_at,
    )


def _plex(i: int, *, title: str, uid: str, year: int, added_at: int) -> PlexMediaItem:
    return PlexMediaItem(
        server_id=PLEX_SID, rating_key=f"p{i}", type="movie", title=title, year=year,
        unification_id=uid, height=1080, part_size=1, container="mkv",
        added_at=added_at, synced_at=now_ms(),
    )


async def _seed(db_session):
    now = now_ms()
    db_session.add(PlexServer(
        client_identifier=PLEX_CID, name="PMS", owned=True, access_token="t",
        base_uri="https://10.0.0.9:32400", is_reachable=True,
        created_at=now, updated_at=now,
    ))
    # Five recent, id-less titles per source fill a cap of 3 on their own …
    for i in range(5):
        db_session.add(_media(i, title=f"Recent X{i}", uid=f"title_recent_x{i}_2020",
                              year=2020, added_at=now - i * 1000))
        db_session.add(_plex(i, title=f"Recent P{i}", uid=f"plexsrc://recent{i}",
                             year=2020, added_at=now - i * 1000))
    # … and the matches sit behind them (oldest added, sorted last).
    db_session.add(_media(10, title="Old Imdb X", uid="imdb://tt0000010",
                          year=1999, added_at=now - 400 * DAY_MS))
    db_session.add(_plex(10, title="Old Imdb P", uid="imdb://tt0000020",
                         year=1999, added_at=now - 400 * DAY_MS))
    await db_session.commit()


async def test_id_filter_finds_matches_beyond_the_cap(db_session):
    await _seed(db_session)
    cards, total, _ = await unified_catalog.list_unified(
        db_session, media_type="movie", id_filter="imdb", cap=3,
    )
    assert {c.unification_id for c in cards} == {"imdb://tt0000010", "imdb://tt0000020"}
    assert total == 2


async def test_year_filter_finds_matches_beyond_the_cap(db_session):
    await _seed(db_session)
    cards, total, _ = await unified_catalog.list_unified(
        db_session, media_type="movie", year=1999, cap=3,
    )
    assert total == 2
    assert {c.title for c in cards} == {"Old Imdb X", "Old Imdb P"}


async def test_recency_filter_applied_in_the_source_queries(db_session):
    await _seed(db_session)
    cards, total, truncated = await unified_catalog.list_unified(
        db_session, media_type="movie", days=30, cap=10,
    )
    assert total == 10  # the two 400-day-old titles are excluded
    assert not truncated
    assert all(not c.unification_id.startswith("imdb://") for c in cards)


async def test_plex_server_filter_truncation_ignores_xtream_window(db_session):
    await _seed(db_session)
    _, _, truncated = await unified_catalog.list_unified(
        db_session, media_type="movie", plex_server_id=PLEX_SID, cap=6,
    )
    # 6 Plex groups fit the cap; the 6 Xtream groups also fit, but even an
    # overflowing Xtream window could only drop an origin badge.
    assert truncated is False
