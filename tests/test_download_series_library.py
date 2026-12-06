"""Anime detection + ONE target library per series (review findings 1 & 2).

1. `is_anime_metadata` matches whole tokens only and ignores the generic
   "Animation" genre (Western animated shows stay in Series/).
2. Every episode job of one show lands in the same root, whatever the scope
   (`series_all` / `seasons` / `episodes`), the source (Xtream / Plex /
   Jellyfin) or the per-episode genres: the decision reads only SERIES-level
   metadata (all `show` rows sharing the `unification_id`).
"""
from __future__ import annotations

import pytest

from app.config import settings
from app.models.database import JellyfinMediaItem, Media, PlexMediaItem, XtreamAccount
from app.services import download_service, jellyfin_download_service, plex_download_service
from app.services.download_service import is_anime_metadata, resolve_series_target_library
from app.utils.server_id import build_server_id
from app.utils.time import now_ms

# --- 1. anime detection -----------------------------------------------------


@pytest.mark.parametrize("genres,category,expected", [
    ("Animation", None, False),                      # Western animation alone
    ("Animation, Comedy, Family", None, False),
    ("Anime", None, True),
    ("Action, Anime", None, True),
    ("ANIMÉ", None, True),                           # accent + case folded
    (None, "Séries Animés VOSTFR", True),
    (None, "FR | Animes", True),
    ("Japanimation", None, True),                    # explicit, intended token
    ("Animation japonaise", None, True),             # explicit bigram
    ("Animated, Animalier", None, False),            # substrings never match
    ("Animeland Documentary", None, False),          # "anime" only as a prefix
    (None, "Dessins animés", False),                 # French for Western cartoons
    (None, "Dessin animé", False),
])
def test_is_anime_metadata_whole_tokens(genres, category, expected):
    assert is_anime_metadata(genres=genres, category_name=category) is expected


def test_movie_never_auto_routes_to_anime():
    assert download_service.resolve_target_library("movie", genres="Anime") == "movies"


# --- 2. one library per series ----------------------------------------------

UID = "tmdb://anime-show"


@pytest.fixture
def dl_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "DOWNLOAD_DIR", str(tmp_path / "dl"))
    return tmp_path


def _root(dest_path: str) -> str:
    return dest_path.split("/", 1)[0]


async def test_resolver_uses_every_show_row_of_the_unification_group(db_session):
    # Show rows across the three catalogues; only the Plex one says "Anime".
    db_session.add(Media(
        rating_key="series_1", server_id=build_server_id("a"), filter="all",
        sort_order="default", library_section_id="xtream_series", title="Frieren",
        type="show", genres="Animation, Drama", unification_id=UID, page_offset=0,
    ))
    db_session.add(PlexMediaItem(
        server_id="plex_x", rating_key="77", type="show", title="Frieren",
        genres="Anime", unification_id=UID, synced_at=now_ms(),
    ))
    await db_session.commit()

    assert await resolve_series_target_library(
        db_session, target_library=None, unification_id=UID, show_genres=[],
    ) == "anime"
    # Explicit operator choice always wins.
    assert await resolve_series_target_library(
        db_session, target_library="series", unification_id=UID, show_genres=["Anime"],
    ) == "series"
    # No uid: only the caller-provided show genres count; "Animation" != anime.
    assert await resolve_series_target_library(
        db_session, target_library=None, unification_id="", show_genres=["Animation"],
    ) == "series"


_OFFSETS = iter(range(10_000))


def _xt_show(rk: str, server_id: str, genres: str) -> Media:
    return Media(
        rating_key=rk, server_id=server_id, filter="all", sort_order="default",
        library_section_id="xtream_series", title="Frieren", type="show", year=2023,
        genres=genres, unification_id=UID, page_offset=next(_OFFSETS),
        is_in_allowed_categories=True, is_broken=False,
    )


def _xt_ep(rk: str, show_rk: str, server_id: str, season: int, ep: int, genres: str | None) -> Media:
    return Media(
        rating_key=rk, server_id=server_id, filter="all", sort_order="default",
        library_section_id="xtream_series", title=f"Ep {ep}", type="episode",
        grandparent_rating_key=show_rk, grandparent_title="Frieren",
        parent_index=season, index=ep, genres=genres, unification_id=UID,
        page_offset=next(_OFFSETS),
        is_in_allowed_categories=True, is_broken=False,
    )


async def test_xtream_all_scopes_land_in_the_same_root(db_session, dl_dir):
    sa, sb = build_server_id("acc_a"), build_server_id("acc_b")
    db_session.add_all([
        XtreamAccount(id="acc_a", label="A", base_url="http://p.example", port=80,
                      username="u", password="p", is_active=True, created_at=0),
        XtreamAccount(id="acc_b", label="B", base_url="http://p.example", port=80,
                      username="u", password="p", is_active=True, created_at=0),
        # Account A's show row says Anime, account B's only "Animation".
        _xt_show("series_1", sa, "Anime, Fantasy"),
        _xt_show("series_9", sb, "Animation"),
        # Per-episode genres disagree on purpose — they must be ignored.
        _xt_ep("ep_a1", "series_1", sa, 1, 1, "Drama"),
        _xt_ep("ep_a2", "series_1", sa, 1, 2, None),
        _xt_ep("ep_b1", "series_9", sb, 2, 1, "Animation"),
        _xt_ep("ep_b2", "series_9", sb, 2, 2, "Anime"),
    ])
    await db_session.commit()

    r_all = await download_service.enqueue_selection(
        db_session, media_type="show", unification_id=UID, scope="series_all",
        server_id=sb, rating_key="series_9",
    )
    r_seasons = await download_service.enqueue_selection(
        db_session, media_type="show", unification_id=UID, scope="seasons",
        season_picks=[(1, sa, "series_1")],
    )
    for job in r_all.jobs + r_seasons.jobs:
        assert _root(job.dest_path) == "Anime", job.dest_path
    assert len(r_all.jobs) == 2 and len(r_seasons.jobs) == 2


async def test_xtream_episodes_scope_ignores_episode_genres(db_session, dl_dir):
    sa = build_server_id("acc_a")
    db_session.add_all([
        _xt_show("series_1", sa, "Animation, Comedy"),   # Western cartoon
        _xt_ep("ep_1", "series_1", sa, 1, 1, "Anime"),   # stray per-episode tag
        _xt_ep("ep_2", "series_1", sa, 1, 2, None),
    ])
    await db_session.commit()

    r = await download_service.enqueue_selection(
        db_session, media_type="show", unification_id=UID, scope="episodes",
        episode_picks=[(sa, "ep_1"), (sa, "ep_2")],
    )
    assert r.error is None
    assert {_root(j.dest_path) for j in r.jobs} == {"Series"}


async def test_plex_scopes_resolve_once_per_series(db_session, dl_dir):
    sid = "plex_cid1"
    db_session.add(PlexMediaItem(
        server_id=sid, rating_key="2001", type="show", title="Frieren",
        genres="Anime", unification_id=UID, synced_at=now_ms(),
    ))
    for n, g in ((1, "Drama"), (2, None), (3, "Animation")):
        db_session.add(PlexMediaItem(
            server_id=sid, rating_key=f"30{n}", type="episode", title=f"E{n}",
            grandparent_rating_key="2001", parent_index=1, index=n, container="mkv",
            part_key=f"/library/parts/30{n}/f.mkv", genres=g, synced_at=now_ms(),
        ))
    await db_session.commit()

    r_ep = await plex_download_service.enqueue_plex_selection(
        db_session, media_type="show", unification_id=UID, scope="episodes",
        episode_picks=[(sid, "301")],
    )
    r_all = await plex_download_service.enqueue_plex_selection(
        db_session, media_type="show", unification_id=UID, scope="series_all",
        server_id=sid, rating_key="2001",
    )
    roots = {_root(j.dest_path) for j in r_ep.jobs + r_all.jobs}
    assert roots == {"Anime"}
    assert len(r_all.jobs) == 3


async def test_jellyfin_scopes_resolve_once_per_series(db_session, dl_dir):
    sid = "jellyfin_s1"
    ts = now_ms()
    db_session.add(JellyfinMediaItem(
        server_id=sid, rating_key="show-1", jellyfin_item_id="show-1", type="show",
        title="Arcane", genres="Animation, Action", unification_id=UID, synced_at=ts,
    ))
    for n, g in ((1, "Anime"), (2, None)):
        db_session.add(JellyfinMediaItem(
            server_id=sid, rating_key=f"ep-{n}", jellyfin_item_id=f"ep-{n}", type="episode",
            title=f"E{n}", grandparent_rating_key="show-1", parent_index=1, index=n,
            container="mkv", genres=g, synced_at=ts,
        ))
    await db_session.commit()

    r_ep = await jellyfin_download_service.enqueue_jellyfin_selection(
        db_session, media_type="show", unification_id=UID, scope="episodes",
        episode_picks=[(sid, "ep-1"), (sid, "ep-1"), (sid, "ep-2")],
    )
    assert r_ep.error is None
    # Repeated pick deduped; stray per-episode "Anime" ignored (Western show).
    assert len(r_ep.jobs) == 2
    assert {_root(j.dest_path) for j in r_ep.jobs} == {"Series"}

    r_seasons = await jellyfin_download_service.enqueue_jellyfin_selection(
        db_session, media_type="show", unification_id=UID, scope="seasons",
        season_picks=[(1, sid, "show-1")],
    )
    # Same episodes -> existing non-terminal jobs are reused, not duplicated.
    assert {j.id for j in r_seasons.jobs} == {j.id for j in r_ep.jobs}
