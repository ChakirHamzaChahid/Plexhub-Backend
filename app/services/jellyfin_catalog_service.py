"""Read-only access to the deduplicated Jellyfin servers catalogue.

Mirrors `app.services.plex_catalog_service`:
  - Pure reads (never exposes `password` or `access_token`).
  - `list_unified`: SQL `GROUP BY unification_id` for O(page) browse.
  - `get_group`: per-source/per-MediaSource versions sorted by height/size desc.
  - `list_seasons_with_sources` & `list_episodes_with_sources`: show season &
    episode pickers.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import hashlib

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.database import JellyfinMediaItem, JellyfinServer, JellyfinSyncStatus
from app.utils.server_id import parse_jellyfin_server_id
from app.utils.unification import unification_id_filter_clause


@dataclass
class JellyfinSource:
    server_id: str
    rating_key: str
    server_name: str
    resolution: str            # "1080p" or ""
    height: int | None
    size_bytes: int | None
    video_codec: str | None
    audio_codec: str | None
    container: str | None
    source_name: str | None = None
    audio_langs: str | None = None
    sub_langs: str | None = None


@dataclass
class JellyfinUnifiedItem:
    unification_id: str
    type: str                  # 'movie' | 'show'
    title: str
    year: int | None
    source_count: int
    sources: list[JellyfinSource] = field(default_factory=list)
    added_at: int | None = None


@dataclass
class JellyfinSeasonSources:
    season: int
    sources: list[dict] = field(default_factory=list)


@dataclass
class JellyfinEpisodeSources:
    season: int
    episode: int
    title: str
    sources: list[dict] = field(default_factory=list)


def _resolution_label(height: int | None) -> str:
    return f"{height}p" if height else ""


def _escape_like(term: str) -> str:
    return term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


async def _load_servers_by_id(db: AsyncSession) -> dict[str, JellyfinServer]:
    rows = (await db.execute(select(JellyfinServer))).scalars().all()
    return {s.id: s for s in rows}


def _server_name(servers: dict[str, JellyfinServer], server_id: str) -> str:
    raw_id = parse_jellyfin_server_id(server_id)
    if raw_id and raw_id in servers:
        return servers[raw_id].name
    return server_id


def _row_to_source(row: JellyfinMediaItem, servers: dict[str, JellyfinServer]) -> JellyfinSource:
    return JellyfinSource(
        server_id=row.server_id,
        rating_key=row.rating_key,
        server_name=_server_name(servers, row.server_id),
        resolution=_resolution_label(row.height),
        height=row.height,
        size_bytes=row.part_size,
        video_codec=row.video_codec,
        audio_codec=row.audio_codec,
        container=row.container,
        source_name=row.source_name,
        audio_langs=row.audio_langs,
        sub_langs=row.sub_langs,
    )


def episode_size_tier(size_bytes: int | None) -> str:
    if not size_bytes or size_bytes <= 0:
        return "unknown"
    if size_bytes >= 800 * 1024 * 1024:
        return "large"
    if size_bytes >= 350 * 1024 * 1024:
        return "medium"
    return "compact"


def episode_profile_id(ep: JellyfinMediaItem) -> str:
    raw = "|".join([
        str(ep.height or 0),
        (ep.audio_langs or "").lower(),
        (ep.sub_langs or "").lower(),
        episode_size_tier(ep.part_size),
    ])
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:10]


def _has_french(langs: str | None) -> bool:
    if not langs:
        return False
    low = langs.lower()
    return any(tok in low for tok in ("fre", "fra", "fr", "french", "français", "vf", "vostfr"))


def _sort_key_representative(row: JellyfinMediaItem) -> tuple[int, str]:
    return (row.added_at or 0, row.rating_key)


def _sort_key_source_quality(source: JellyfinSource) -> tuple[int, int]:
    return (
        source.height if source.height is not None else -1,
        source.size_bytes if source.size_bytes is not None else -1,
    )


async def list_unified(
    db: AsyncSession,
    media_type: str,
    search: str | None,
    limit: int,
    offset: int,
    genre: str | None = None,
    server_id: str | None = None,
    *,
    id_filter: str | None = None,
    year: int | None = None,
    added_since_ms: int | None = None,
) -> tuple[list[JellyfinUnifiedItem], int]:
    """Paginated, deduplicated browse list for *media_type* ('movie'|'show')."""
    base_filters = [
        JellyfinMediaItem.type == media_type,
        JellyfinMediaItem.unification_id.isnot(None),
        JellyfinMediaItem.unification_id != "",
    ]
    if search:
        base_filters.append(
            JellyfinMediaItem.title.ilike(f"%{_escape_like(search)}%", escape="\\")
        )
    if genre:
        base_filters.append(
            JellyfinMediaItem.genres.ilike(f"%{_escape_like(genre)}%", escape="\\")
        )
    if server_id:
        base_filters.append(JellyfinMediaItem.server_id == server_id)
    # Unified-screen filters, applied HERE (SQL) so they act before the
    # caller's per-source cap rather than on an already-truncated window.
    id_clause = unification_id_filter_clause(JellyfinMediaItem.unification_id, id_filter)
    if id_clause is not None:
        base_filters.append(id_clause)
    if year is not None:
        base_filters.append(JellyfinMediaItem.year == year)

    max_added = func.max(JellyfinMediaItem.added_at)
    group_query = (
        select(
            JellyfinMediaItem.unification_id.label("unification_id"),
            func.count().label("source_count"),
            max_added.label("max_added"),
        )
        .where(*base_filters)
        .group_by(JellyfinMediaItem.unification_id)
    )
    if added_since_ms is not None:
        # Group-level: a title counts as recent when ANY member is.
        group_query = group_query.having(max_added >= added_since_ms)

    total = (await db.execute(
        select(func.count()).select_from(group_query.subquery())
    )).scalar() or 0

    page = (await db.execute(
        group_query
        .order_by(max_added.desc(), JellyfinMediaItem.unification_id.asc())
        .limit(limit).offset(offset)
    )).all()

    if not page:
        return [], total

    group_ids = [row.unification_id for row in page]
    source_counts = {row.unification_id: row.source_count for row in page}
    max_added_map = {row.unification_id: row.max_added for row in page}
    order = {uid: i for i, uid in enumerate(group_ids)}

    member_rows = (await db.execute(
        select(JellyfinMediaItem).where(
            *base_filters,
            JellyfinMediaItem.unification_id.in_(group_ids),
        )
    )).scalars().all()

    representatives: dict[str, JellyfinMediaItem] = {}
    for row in member_rows:
        current = representatives.get(row.unification_id)
        if current is None or _sort_key_representative(row) > _sort_key_representative(current):
            representatives[row.unification_id] = row

    items = [
        JellyfinUnifiedItem(
            unification_id=uid,
            type=media_type,
            title=representatives[uid].title if uid in representatives else "",
            year=representatives[uid].year if uid in representatives else None,
            source_count=source_counts.get(uid, 0),
            sources=[],
            added_at=max_added_map.get(uid),
        )
        for uid in group_ids
        if uid in representatives
    ]
    items.sort(key=lambda it: order[it.unification_id])
    return items, total


async def get_group(
    db: AsyncSession,
    media_type: str,
    unification_id: str,
) -> JellyfinUnifiedItem | None:
    rows = (await db.execute(
        select(JellyfinMediaItem).where(
            JellyfinMediaItem.type == media_type,
            JellyfinMediaItem.unification_id == unification_id,
        )
    )).scalars().all()
    if not rows:
        return None

    servers = await _load_servers_by_id(db)
    sources = [_row_to_source(row, servers) for row in rows]
    sources.sort(key=_sort_key_source_quality, reverse=True)
    representative = max(rows, key=_sort_key_representative)

    return JellyfinUnifiedItem(
        unification_id=unification_id,
        type=media_type,
        title=representative.title,
        year=representative.year,
        source_count=len(rows),
        sources=sources,
    )


async def show_episodes_missing(db: AsyncSession, unification_id: str) -> bool:
    """Read-only: True if at least one Jellyfin show row of this group has no
    locally synced episode yet (the UI then offers/auto-fires the POST lazy
    episode sync)."""
    show_rows = (await db.execute(
        select(JellyfinMediaItem.server_id, JellyfinMediaItem.rating_key).where(
            JellyfinMediaItem.type == "show",
            JellyfinMediaItem.unification_id == unification_id,
        )
    )).all()
    for srv_id, show_rk in show_rows:
        hit = (await db.execute(
            select(JellyfinMediaItem.rating_key).where(
                JellyfinMediaItem.type == "episode",
                JellyfinMediaItem.server_id == srv_id,
                JellyfinMediaItem.grandparent_rating_key == show_rk,
            ).limit(1)
        )).scalar()
        if hit is None:
            return True
    return False


async def list_seasons_with_sources(
    db: AsyncSession,
    unification_id: str,
) -> list[JellyfinSeasonSources]:
    # Read-only: episodes are fetched lazily by the explicit POST
    # `/admin/jellyfin-downloads/{uid}/sync-episodes` (never from a GET).
    show_rows = (await db.execute(
        select(JellyfinMediaItem.server_id, JellyfinMediaItem.rating_key).where(
            JellyfinMediaItem.type == "show",
            JellyfinMediaItem.unification_id == unification_id,
        )
    )).all()
    if not show_rows:
        return []

    servers = await _load_servers_by_id(db)
    by_season: dict[int, list[dict]] = {}

    for srv_id, show_rk in show_rows:
        ep_rows = (await db.execute(
            select(JellyfinMediaItem).where(
                JellyfinMediaItem.server_id == srv_id,
                JellyfinMediaItem.type == "episode",
                JellyfinMediaItem.grandparent_rating_key == show_rk,
            )
        )).scalars().all()

        # Group episodes by (season, profile_id) so distinct quality/language/size
        # profiles (e.g. 270 Mo compact vs 1.4 Go, FR audio vs VOSTFR) are each
        # selectable for season downloads instead of collapsing to the largest file.
        buckets: dict[tuple[int, str], dict[tuple[int, int | str], JellyfinMediaItem]] = {}
        for ep in ep_rows:
            if ep.parent_index is None:
                continue
            pid = episode_profile_id(ep)
            ep_key = (ep.parent_index, ep.index if ep.index is not None else ep.rating_key)
            ep_map = buckets.setdefault((ep.parent_index, pid), {})
            cur = ep_map.get(ep_key)
            if cur is None or (ep.height or -1, ep.part_size or -1) > (cur.height or -1, cur.part_size or -1):
                ep_map[ep_key] = ep

        srv_name = _server_name(servers, srv_id)
        for (season_num, pid), ep_map in buckets.items():
            eps = list(ep_map.values())
            rep = eps[0]
            heights = [e.height for e in eps if e.height]
            max_h = max(heights) if heights else None
            sizes = [e.part_size for e in eps if e.part_size is not None]
            total_size = sum(sizes) if sizes else None
            by_season.setdefault(season_num, []).append({
                "server_id": srv_id,
                "show_rating_key": show_rk,
                "server_name": srv_name,
                "profile_id": pid,
                "episode_count": len(eps),
                "resolution": _resolution_label(max_h),
                "audio_langs": rep.audio_langs,
                "sub_langs": rep.sub_langs,
                "size_bytes": total_size,
            })

    for season_sources in by_season.values():
        season_sources.sort(
            key=lambda s: (
                s["episode_count"],
                1 if (_has_french(s.get("audio_langs")) or _has_french(s.get("sub_langs"))) else 0,
                -(s["size_bytes"] or 0),
            ),
            reverse=True,
        )

    return [
        JellyfinSeasonSources(season=s, sources=by_season[s])
        for s in sorted(by_season)
    ]


async def list_episodes_with_sources(
    db: AsyncSession,
    unification_id: str,
    season: int,
) -> list[JellyfinEpisodeSources]:
    # Read-only: episodes are fetched lazily by the explicit POST
    # `/admin/jellyfin-downloads/{uid}/sync-episodes` (never from a GET).
    show_rows = (await db.execute(
        select(JellyfinMediaItem.server_id, JellyfinMediaItem.rating_key).where(
            JellyfinMediaItem.type == "show",
            JellyfinMediaItem.unification_id == unification_id,
        )
    )).all()
    if not show_rows:
        return []

    servers = await _load_servers_by_id(db)
    by_ep: dict[int, list[JellyfinMediaItem]] = {}

    for srv_id, show_rk in show_rows:
        ep_rows = (await db.execute(
            select(JellyfinMediaItem).where(
                JellyfinMediaItem.server_id == srv_id,
                JellyfinMediaItem.type == "episode",
                JellyfinMediaItem.grandparent_rating_key == show_rk,
                JellyfinMediaItem.parent_index == season,
            )
        )).scalars().all()
        for ep in ep_rows:
            if ep.index is None:
                continue
            by_ep.setdefault(ep.index, []).append(ep)

    result: list[JellyfinEpisodeSources] = []
    for ep_num in sorted(by_ep):
        rows = by_ep[ep_num]
        rows_sorted = sorted(
            rows,
            key=lambda r: (r.height if r.height is not None else -1, r.part_size if r.part_size is not None else -1),
            reverse=True,
        )
        rep = max(rows, key=_sort_key_representative)
        sources = [
            {
                "server_id": r.server_id,
                "episode_rating_key": r.rating_key,
                "server_name": _server_name(servers, r.server_id),
                "resolution": _resolution_label(r.height),
                "height": r.height,
                "size_bytes": r.part_size,
                "video_codec": r.video_codec,
                "audio_codec": r.audio_codec,
                "container": r.container,
                "source_name": r.source_name,
                "audio_langs": r.audio_langs,
                "sub_langs": r.sub_langs,
            }
            for r in rows_sorted
        ]
        result.append(
            JellyfinEpisodeSources(
                season=season,
                episode=ep_num,
                title=rep.title,
                sources=sources,
            )
        )
    return result


async def list_servers(db: AsyncSession) -> list[dict]:
    """Secret-free list of configured Jellyfin servers."""
    rows = (await db.execute(
        select(JellyfinServer).order_by(JellyfinServer.name.asc(), JellyfinServer.id.asc())
    )).scalars().all()
    from app.utils.server_id import build_jellyfin_server_id

    return [
        {
            "id": s.id,
            "server_id": build_jellyfin_server_id(s.id),
            "name": s.name,
            "base_url": s.base_url,
            "username": s.username,
            "is_reachable": bool(s.is_reachable),
            "from_env": bool(s.from_env),
            "last_synced_at": s.last_synced_at,
            "last_sync_error": s.last_sync_error,
        }
        for s in rows
    ]


async def get_sync_status(db: AsyncSession) -> dict:
    row = await db.get(JellyfinSyncStatus, 1)
    if row is None:
        return {"state": "idle", "started_at": None, "finished_at": None, "error": None}
    return {
        "state": row.state,
        "started_at": row.started_at,
        "finished_at": row.finished_at,
        "error": row.error,
    }
