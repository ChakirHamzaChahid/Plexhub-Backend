import asyncio
import base64
import binascii
import json
import logging
import weakref
from typing import Literal, Optional

from sqlalchemy import case, delete, func, literal_column, or_, select, text, tuple_, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.database import (
    Media, EnrichmentQueue, MediaGroup, MediaGroupMember, XtreamAccount,
)
from app.services.aggregation_service import (
    MovieGroup, SeriesGroup, aggregate_movies, aggregate_series,
)
from app.services import account_outage_service
from app.utils.metrics import unified_path_total
from app.utils.server_id import build_server_id
from app.utils.time import now_ms
from app.utils.unification import (
    calculate_history_group_key,
    calculate_unification_id,
    unification_id_matches,
)
from app.utils.ttl_cache import TTLCache

logger = logging.getLogger("plexhub.media")


def _escape_fts5_phrase(term: str) -> str:
    """Wrap `term` as a literal FTS5 phrase so operators/wildcards aren't parsed."""
    return '"' + term.replace('"', '""') + '"'


_MEDIA_FTS_CACHE: weakref.WeakKeyDictionary = weakref.WeakKeyDictionary()


async def _has_media_fts(db: AsyncSession) -> bool:
    """Return True if `media_fts` exists (cached positive result per Engine)."""
    bind = db.get_bind()
    if bind is not None and _MEDIA_FTS_CACHE.get(bind):
        return True
    row = (
        await db.execute(
            text("SELECT 1 FROM sqlite_master WHERE type='table' AND name='media_fts'")
        )
    ).first()
    found = row is not None
    if found and bind is not None:
        _MEDIA_FTS_CACHE[bind] = True
    return found


def _media_text_filter(
    column, column_name: str, term: str, *, use_fts: bool
):
    """Use FTS5 trigram match for >=3-char terms when available, else ILIKE."""
    cleaned = term.strip()
    if use_fts and len(cleaned) >= 3:
        param_name = f"fts_{column_name}"
        fts_subq = (
            select(literal_column("rating_key"), literal_column("server_id"))
            .select_from(text("media_fts"))
            .where(
                text(f"{column_name} MATCH :{param_name}").bindparams(
                    **{param_name: _escape_fts5_phrase(cleaned)}
                )
            )
        )
        return tuple_(Media.rating_key, Media.server_id).in_(fts_subq)
    safe = term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return column.ilike(f"%{safe}%", escape="\\")


def _aggregate_and_sort_movies(rows: list[Media]) -> list[MovieGroup]:
    """CPU-bound grouping + sort, run off the event loop (see CR-P01).

    Pure function operating only on scalar columns of already-loaded `Media`
    rows (no relationships/lazy attributes on this model, no session/DB access)
    — safe to execute in a worker thread via ``asyncio.to_thread``.
    """
    groups = aggregate_movies(rows)  # generic: groups by key + picks best row
    # Deterministic order: added_at desc, then group_key asc as a stable
    # tie-break — identical to the media_group snapshot's
    # `ORDER BY sort_added_at DESC, group_key ASC`, so the live and snapshot
    # paths page groups in the exact same sequence (CR-P01 parity).
    groups.sort(key=lambda g: g.key)
    groups.sort(key=lambda g: (g.best.added_at or 0), reverse=True)
    return groups


# ─── CR-P01 residual mitigation (see docs/audit/cleanroom-2026-07-11/50-perf.md) ──
#
# get_unified_list still SELECTs + hydrates every category-allowed row and
# aggregates on EVERY call, with limit/offset applied only after the full
# load — O(catalog) DB read + memory per request regardless of page. A true
# fix is SQL-side windowed grouping (denormalized group table refreshed at
# sync/enrichment time) — out of scope for this contained fix.
#
# Mitigation: cache the expensive SORTED GROUPS LIST (never the sliced page)
# for a short TTL, keyed by:
#   - the filter tuple (media_type, search, genre, year) —
#     NOT offset/limit, so every page of the same filter reuses one entry;
#   - a cheap freshness "fingerprint" (COUNT + MAX(updated_at) computed with
#     the SAME filters, narrow/index-backed — no SELECT * subquery, cf.
#     CR-P03) so the cache busts as soon as the filtered set gains/loses rows
#     (COUNT moves) or any row bumps updated_at.
#     CAVEAT: some in-place writes do NOT bump updated_at (enrichment
#     `update_values`, `is_broken` flips — column has default=0, no onupdate),
#     so a freshly-broken/freshly-enriched row can be reflected up to one TTL
#     window late. Acceptable staleness for a browse endpoint; not a
#     correctness guarantee of instant invalidation.
#   - the bound Engine's identity, which is a no-op in production (one
#     long-lived Engine for the process) but makes the cache structurally
#     unable to leak results across independent databases (e.g. per-test
#     isolated in-memory SQLite engines).
# Bounded LRU (size-capped) so memory stays predictable. Each entry can pin an
# O(catalog) MovieGroup+Media snapshot, so the cap is deliberately small (a few
# common filter combos) to stay well under the 2 GB container limit even when
# fingerprint churn during sync produces several live snapshots.
_UNIFIED_GROUPS_CACHE_TTL_SECONDS = 45.0
_UNIFIED_GROUPS_CACHE_MAX_SIZE = 12

_unified_groups_cache: TTLCache[tuple, list[MovieGroup]] = TTLCache(
    max_size=_UNIFIED_GROUPS_CACHE_MAX_SIZE,
    ttl_seconds=_UNIFIED_GROUPS_CACHE_TTL_SECONDS,
)


# ─── CR-P04: keyset (seek) pagination cursor for the raw list endpoints ──────
#
# `OFFSET n` walks and discards the first n matching rows (cost O(offset)); deep
# pages on a large catalog degrade linearly. A keyset cursor seeks directly to
# the page boundary via `WHERE (added_at, <pk>) </> :cursor`, cost O(limit).
#
# `Media` has NO single autoincrement id — its PK is the 4-tuple
# (rating_key, server_id, filter, sort_order) — and `added_at` is not unique, so
# a correct total order (and therefore a correct cursor) needs added_at PLUS the
# full composite PK as the deterministic tie-break. The cursor is opaque
# (base64) so its internal shape is not a public contract.
_MEDIA_KEYSET_SORTS = ("added_desc", "added_asc")


def _media_key_cols():
    """The total-order columns the keyset sorts by: recency + full composite PK."""
    return (
        Media.added_at, Media.rating_key, Media.server_id,
        Media.filter, Media.sort_order,
    )


def encode_media_cursor(row: Media) -> str:
    """Opaque keyset cursor pointing AT ``row`` (added_at + composite PK)."""
    payload = [
        int(row.added_at or 0), row.rating_key, row.server_id,
        row.filter, row.sort_order,
    ]
    raw = json.dumps(payload, separators=(",", ":"))
    return base64.urlsafe_b64encode(raw.encode("utf-8")).decode("ascii")


def decode_media_cursor(cursor: str) -> tuple[int, str, str, str, str]:
    """Parse a cursor produced by ``encode_media_cursor``.

    Raises ``ValueError`` on any malformed input so the endpoint can map it to a
    400 rather than a 500."""
    try:
        raw = base64.urlsafe_b64decode(cursor.encode("ascii")).decode("utf-8")
        added_at, rk, sv, fl, so = json.loads(raw)
        return int(added_at), str(rk), str(sv), str(fl), str(so)
    except (ValueError, TypeError, binascii.Error, UnicodeDecodeError) as e:
        raise ValueError(f"malformed cursor: {e}") from e


def _outage_clause(masked: frozenset[str]) -> list:
    """WHERE clause hiding the media of providers in confirmed outage.

    Empty list when nothing is masked, so the generated SQL of the (vast)
    normal case is byte-identical to before. See `account_outage_service`:
    only these read paths consume the outage state — generation, sync, DAV
    and downloads stay deliberately blind to it.
    """
    return [Media.server_id.notin_(masked)] if masked else []


class MediaService:

    async def get_media_list(
        self,
        db: AsyncSession,
        media_type: str,
        limit: int = 500,
        offset: int = 0,
        sort: str = "added_desc",
        server_id: Optional[str] = None,
        parent_rating_key: Optional[str] = None,
        search: Optional[str] = None,
        genre: Optional[str] = None,
        year: Optional[int] = None,
        missing_imdb: bool = False,
        missing_tmdb: bool = False,
        cursor: Optional[str] = None,
    ) -> tuple[list[Media], int]:
        """Get paginated media list with total count.

        When both missing_imdb and missing_tmdb are True, the filter is OR (rows
        with imdb_id missing OR tmdb_id missing). When only one is True, only
        that condition applies.

        CR-P04: when *cursor* is provided AND *sort* is a recency sort
        (added_desc/added_asc), pagination seeks past the cursor with a keyset
        predicate instead of OFFSET (offset is ignored on that path). For any
        other sort, or when *cursor* is None, OFFSET pagination is used exactly
        as before. Invalid cursors raise ``ValueError``.
        """
        logger.debug(f"get_media_list: type={media_type}, limit={limit}, offset={offset}, "
                    f"sort={sort}, server_id={server_id}, parent={parent_rating_key}, "
                    f"search={search}, "
                    f"missing_imdb={missing_imdb}, missing_tmdb={missing_tmdb}")

        query = select(Media).where(Media.type == media_type)

        use_fts = bool(
            (search and len(search.strip()) >= 3)
            or (genre and len(genre.strip()) >= 3)
        ) and await _has_media_fts(db)

        if server_id:
            query = query.where(Media.server_id == server_id)
        if search:
            query = query.where(_media_text_filter(Media.title, "title", search, use_fts=use_fts))
        if genre:
            query = query.where(_media_text_filter(Media.genres, "genres", genre, use_fts=use_fts))
        if year:
            query = query.where(Media.year == year)
        imdb_missing = or_(Media.imdb_id.is_(None), Media.imdb_id == "")
        tmdb_missing = or_(Media.tmdb_id.is_(None), Media.tmdb_id == "")
        if missing_imdb and missing_tmdb:
            query = query.where(or_(imdb_missing, tmdb_missing))
        elif missing_imdb:
            query = query.where(imdb_missing)
        elif missing_tmdb:
            query = query.where(tmdb_missing)
        if parent_rating_key:
            # Auto-detect series queries: if parent_rating_key starts with "series_",
            # filter by grandparent_rating_key (episodes belong to series via grandparent)
            if parent_rating_key.startswith("series_"):
                query = query.where(Media.grandparent_rating_key == parent_rating_key)
            else:
                query = query.where(Media.parent_rating_key == parent_rating_key)
        query = query.where(Media.is_in_allowed_categories == True)
        # Hide the catalogue of a provider that has been down for several
        # consecutive validation runs.
        query = query.where(
            *_outage_clause(await account_outage_service.masked_server_ids(db))
        )

        # Count total.
        # CR-P03: count with a narrow `func.count()` over the base table using
        # the SAME filters, instead of wrapping a `SELECT *` subquery — avoids
        # materializing every matched row's ~60 columns just to count them.
        count_query = select(func.count()).select_from(Media)
        if query.whereclause is not None:
            count_query = count_query.where(query.whereclause)
        total_result = await db.execute(count_query)
        total = total_result.scalar() or 0

        # Apply sorting. The recency sorts order by added_at PLUS the full
        # composite PK (deterministic tie-break) so pagination is stable across
        # rows with equal added_at — also a prerequisite for the CR-P04 keyset
        # cursor to point at a single unambiguous boundary.
        key_cols = _media_key_cols()
        if sort == "added_asc":
            query = query.order_by(*(c.asc() for c in key_cols))
        elif sort == "title_asc":
            query = query.order_by(Media.title_sortable.asc())
        elif sort == "title_desc":
            query = query.order_by(Media.title_sortable.desc())
        elif sort == "rating_desc":
            query = query.order_by(Media.display_rating.desc())
        elif sort == "year_desc":
            query = query.order_by(Media.year.desc().nulls_last())
        else:  # added_desc (default) and any unknown sort
            query = query.order_by(*(c.desc() for c in key_cols))

        # Apply pagination — keyset seek when a cursor is supplied on a recency
        # sort (CR-P04), else OFFSET as before.
        if cursor is not None and sort in _MEDIA_KEYSET_SORTS:
            boundary = decode_media_cursor(cursor)
            if sort == "added_asc":
                query = query.where(tuple_(*key_cols) > boundary)
            else:
                query = query.where(tuple_(*key_cols) < boundary)
            query = query.limit(limit)
        else:
            query = query.offset(offset).limit(limit)

        result = await db.execute(query)
        items = list(result.scalars().all())

        logger.debug(f"get_media_list result: found {len(items)} items (total={total})")
        return items, total

    async def account_labels(self, db: AsyncSession) -> dict[str, str]:
        """Map server_id -> account label (falls back to the id)."""
        rows = await db.execute(select(XtreamAccount.id, XtreamAccount.label))
        return {build_server_id(i): (label or i) for i, label in rows}

    async def get_unified_list(
        self,
        db: AsyncSession,
        media_type: str,
        *,
        limit: int = 500,
        offset: int = 0,
        search: Optional[str] = None,
        genre: Optional[str] = None,
        year: Optional[int] = None,
        id_filter: Optional[str] = None,
        added_since_ms: Optional[int] = None,
    ) -> tuple[list[MovieGroup], int]:
        """Aggregate movie/show rows across ALL accounts by unification_id.

        ``id_filter`` / ``added_since_ms`` (unified download screen) are
        GROUP-level filters — the converged key and the representative row only
        exist after aggregation — applied to the full group list BEFORE the
        ``offset``/``limit`` slice, so a caller's cap never hides a match.

        Returns (page_of_groups, total_groups). Grouping is in-memory over the
        filtered, category-allowed rows (the same logic the Plex/Jellyfin
        generator uses), then groups are sorted by recency and paginated.

        CR-P01 (P0, residual — see module-level comment above
        ``_unified_groups_cache``): the full load + CPU-bound aggregation
        (offloaded via asyncio.to_thread, fixing the original event-loop
        stall) still happens on every call in the worst case. Mitigated with
        a short-TTL cache of the SORTED GROUPS list, keyed by the filter
        tuple + a cheap freshness fingerprint — repeated pages and concurrent
        callers for the same filters reuse one load+aggregate; only
        offset/limit slicing (cheap) happens per request on a cache hit.

        CR-P01 (true fix, unfiltered browse): when there are no filters, page
        over the precomputed ``media_group`` snapshot with a DB ``LIMIT``
        (``_unified_list_from_snapshot``) — O(page), no whole-catalog load. The
        snapshot is rebuilt at pipeline time; an empty snapshot (fresh DB before
        the first build) transparently falls back to the live path below.
        """
        # CR-P01: unfiltered browse pages over the precomputed snapshot. Filtered
        # / searched queries can't (filtering rows changes group membership +
        # best-row selection) — correctly falls through to the live aggregation below.
        #
        # S2.4 (AUDIT-P3-002, visibility only): every call increments exactly
        # one of the three `plexhub_unified_path_total{path}` series so the two
        # live-aggregation causes are distinguishable in production:
        #   - "snapshot"      — the fast, intended path (precomputed media_group).
        #   - "live_filtered" — EXPECTED live path: the request itself carries a
        #     filter the snapshot can't serve (search/genre/year).
        #   - "live_fallback" — ANOMALOUS live path: an unfiltered request that
        #     *should* have hit the snapshot fell through because
        #     `_unified_list_from_snapshot` returned None (snapshot empty/never
        #     built for this media_type) — this is the silent-degradation
        #     scenario the finding is about; it should page an on-call.
        group_filtered = (id_filter not in (None, "all")) or added_since_ms is not None
        if search is None and genre is None and year is None and not group_filtered:
            snapshot = await self._unified_list_from_snapshot(
                db, media_type, limit, offset,
            )
            if snapshot is not None:
                unified_path_total.labels(path="snapshot").inc()
                return snapshot
            unified_path_total.labels(path="live_fallback").inc()
        else:
            unified_path_total.labels(path="live_filtered").inc()

        masked = await account_outage_service.masked_server_ids(db)
        query = select(Media).where(
            Media.type == media_type,
            Media.is_in_allowed_categories == True,  # noqa: E712
            *_outage_clause(masked),
        )
        use_fts = bool(
            (search and len(search.strip()) >= 3)
            or (genre and len(genre.strip()) >= 3)
        ) and await _has_media_fts(db)

        if search:
            query = query.where(_media_text_filter(Media.title, "title", search, use_fts=use_fts))
        if genre:
            query = query.where(_media_text_filter(Media.genres, "genres", genre, use_fts=use_fts))
        if year:
            query = query.where(Media.year == year)

        # Cheap freshness fingerprint over the SAME filters — narrow COUNT +
        # MAX(updated_at), no SELECT * subquery (cf. CR-P03) — so a cache hit
        # still costs one small indexed-ish aggregate query, and the cache
        # busts when the filtered set gains/loses rows or any row bumps
        # updated_at. (In-place writes that don't touch updated_at — enrichment
        # / is_broken flips — surface within one TTL window; see module note.)
        fingerprint_query = select(func.count(), func.max(Media.updated_at)).select_from(Media)
        if query.whereclause is not None:
            fingerprint_query = fingerprint_query.where(query.whereclause)
        fp_count, fp_max_updated = (await db.execute(fingerprint_query)).one()

        # Engine identity scopes the cache to one running app/DB — a no-op in
        # production (single long-lived Engine) but makes the cache
        # structurally unable to leak a result across independent databases
        # (e.g. isolated per-test in-memory SQLite engines) even if their
        # filtered row sets coincidentally fingerprint the same.
        cache_key = (
            id(db.get_bind()), media_type, search, genre, year,
            fp_count or 0, fp_max_updated or 0,
            # The masked set is part of the identity of the result: without it
            # a cached page would keep serving a provider's media after it went
            # into outage (and keep hiding them after it recovered).
            tuple(sorted(masked)),
        )

        groups = _unified_groups_cache.get(cache_key, None)
        if groups is None:
            rows = list((await db.execute(query)).scalars().all())
            # CR-P01 (P0): the grouping + sort below is CPU-bound Python
            # running over every category-allowed row — offloaded via
            # asyncio.to_thread so a large catalog no longer stalls the event
            # loop (and every other in-flight request) for the duration of
            # the aggregation.
            groups = await asyncio.to_thread(_aggregate_and_sort_movies, rows)
            _unified_groups_cache.set(cache_key, groups)

        if group_filtered:
            # A NEW list: the cached `groups` stays the unfiltered snapshot.
            groups = [
                g for g in groups
                if unification_id_matches(g.key, id_filter)
                and (
                    added_since_ms is None
                    or (getattr(g.best, "added_at", None) or 0) >= added_since_ms
                )
            ]

        total = len(groups)
        # `groups` is the cached list itself — slicing returns a NEW list and
        # never mutates it, so the cached snapshot stays immutable.
        return groups[offset:offset + limit], total

    async def get_recent_unified(
        self,
        db: AsyncSession,
        *,
        media_type: Optional[str] = None,
        days: int = 7,
        limit: int = 50,
        include_adult: bool = False,
    ) -> tuple[list[MovieGroup], int]:
        """Return recently added unified groups within the last *days* days.

        Uses ``Media.added_at >= cutoff_ms`` (backed by ``ix_media_type_added``)
        while enforcing ``is_in_allowed_categories``, ``is_broken == False``,
        ``account_outage_service`` masking, and ``is_adult`` filtering.
        """
        cutoff_ms = now_ms() - days * 86_400_000
        masked = await account_outage_service.masked_server_ids(db)
        type_clause = (
            Media.type == media_type
            if media_type in ("movie", "show")
            else Media.type.in_(("movie", "show"))
        )
        conditions = [
            type_clause,
            Media.added_at >= cutoff_ms,
            Media.is_in_allowed_categories == True,  # noqa: E712
            Media.is_broken == False,  # noqa: E712
            *_outage_clause(masked),
        ]
        if not include_adult:
            conditions.append(Media.is_adult == False)  # noqa: E712

        rows = list(
            (
                await db.execute(
                    select(Media).where(*conditions).order_by(Media.added_at.desc())
                )
            )
            .scalars()
            .all()
        )
        if not rows:
            return [], 0

        def _group_and_sort(media_rows: list[Media]) -> list[MovieGroup]:
            by_type: dict[str, list[Media]] = {}
            for r in media_rows:
                by_type.setdefault(r.type, []).append(r)
            all_groups: list[MovieGroup] = []
            for bucket in by_type.values():
                all_groups.extend(aggregate_movies(bucket))
            all_groups.sort(
                key=lambda g: (
                    -max((int(m.added_at or 0) for m in g.members), default=0),
                    g.key,
                )
            )
            return all_groups

        groups = await asyncio.to_thread(_group_and_sort, rows)
        return groups[:limit], len(groups)

    async def _unified_list_from_snapshot(
        self,
        db: AsyncSession,
        media_type: str,
        limit: int,
        offset: int,
    ) -> Optional[tuple[list[MovieGroup], int]]:
        """CR-P01 fast path: page the unfiltered unified list over the
        precomputed ``media_group`` snapshot instead of loading + aggregating
        the whole catalog.

        Returns ``None`` when the snapshot is empty for *media_type* (never
        built, or genuinely no groups) so the caller falls back to the live
        aggregation — this keeps a fresh DB correct before the first pipeline
        build. On a hit:
          1. page the group keys at SQL (``ORDER BY sort_added_at DESC,
             group_key ASC`` — deterministic, matches the live sort) with
             ``LIMIT/OFFSET``; ``total`` = the snapshot group count;
          2. load ONLY that page's member rows (bounded IN-join), then
             re-run ``aggregate_movies`` over them — reproducing the exact same
             ``MovieGroup`` (key/best/members) the live path would build, so the
             card + ``versions[]`` are byte-identical. Re-aggregating COMPLETE
             groups is safe: convergence only ever merged rows sharing ids /
             title+year, so distinct snapshot groups stay distinct and each
             group's representative key is unchanged.
        """
        total = (await db.execute(
            select(func.count()).select_from(MediaGroup).where(
                MediaGroup.media_type == media_type,
            )
        )).scalar() or 0
        if total == 0:
            return None  # not built yet (or empty) → live fallback

        page_keys = list((await db.execute(
            select(MediaGroup.group_key)
            .where(MediaGroup.media_type == media_type)
            .order_by(MediaGroup.sort_added_at.desc(), MediaGroup.group_key.asc())
            .limit(limit).offset(offset)
        )).scalars().all())
        if not page_keys:
            return [], total  # valid empty page (offset past the end)

        member_pks = (await db.execute(
            select(MediaGroupMember.rating_key, MediaGroupMember.server_id)
            .where(
                MediaGroupMember.media_type == media_type,
                MediaGroupMember.group_key.in_(page_keys),
            )
        )).all()
        pk_pairs = [(rk, sv) for rk, sv in member_pks]
        if not pk_pairs:
            return [], total  # stale snapshot: members deleted since build

        # Re-apply the SAME row filter the live path uses (type + allowed
        # categories) so hydration can't pull an out-of-scope variant of the
        # same (server_id, rating_key): one physical item can have both an
        # allowed and a non-allowed category row (same server_id+rating_key,
        # different `filter`) — only the allowed one is a real version, and the
        # `(rating_key, server_id)` IN-join alone would otherwise re-inflate the
        # non-allowed twin and diverge from the live versions[].
        #
        # The snapshot itself carries no outage awareness (it is rebuilt at
        # pipeline time), so the mask is applied at hydration: a group whose
        # only members live on a masked provider simply doesn't reproduce and
        # is dropped below. `total` then slightly over-reports — exactly the
        # already-accepted stale-snapshot semantics a few lines down.
        media_rows = list((await db.execute(
            select(Media).where(
                Media.type == media_type,
                Media.is_in_allowed_categories == True,  # noqa: E712
                tuple_(Media.rating_key, Media.server_id).in_(pk_pairs),
                *_outage_clause(await account_outage_service.masked_server_ids(db)),
            )
        )).scalars().all())

        groups = await asyncio.to_thread(aggregate_movies, media_rows)
        by_key = {g.key: g for g in groups}
        # Emit in the snapshot's paged order; drop any key that didn't
        # reproduce (only possible on a stale snapshot where key-determining
        # rows were deleted) — total still reflects the snapshot.
        ordered = [by_key[k] for k in page_keys if k in by_key]
        return ordered, total

    async def get_unified_group(
        self,
        db: AsyncSession,
        media_type: str,
        unification_id: str,
    ) -> Optional[MovieGroup]:
        """Return the MovieGroup the list endpoint would produce for *unification_id*.

        CR-F05: an exact-`unification_id` match alone under-reports for a
        "split identity" title — `calculate_unification_id`'s imdb>tmdb>title
        priority means the SAME film can key `imdb://…` on one account's row
        and `tmdb://…` (or an unresolved `title_…`) on another's, and it's
        exactly ``aggregation_service._converge`` (Pass A: shared imdb/tmdb id;
        Pass B: same canonical title+year) that folds those rows into ONE
        group for the list endpoint. Filtering by ONE exact `unification_id`
        (the old behaviour) silently drops the twin(s).

        Fix: load the exact-match "seed" rows, ALSO load the bounded pool of
        candidate twins that `_converge` could fold them with (shared
        imdb_id/tmdb_id, or same year — see ``_load_convergence_candidates``),
        run the seeds+candidates through the SAME ``aggregate_movies``
        (hence `_converge`) pass the list endpoint uses, and return whichever
        resulting group still contains a seed row. This never scans the whole
        catalog (unlike ``get_unified_list``) — only rows plausibly linked to
        the requested title.
        """
        masked = await account_outage_service.masked_server_ids(db)
        seed_rows = list((await db.execute(
            select(Media).where(
                Media.type == media_type,
                Media.unification_id == unification_id,
                Media.is_in_allowed_categories == True,  # noqa: E712
                *_outage_clause(masked),
            )
        )).scalars().all())
        if not seed_rows:
            return None

        seed_pk = {(r.server_id, r.rating_key) for r in seed_rows}
        candidates = await self._load_convergence_candidates(db, media_type, seed_rows)
        all_rows = list(seed_rows) + [
            r for r in candidates if (r.server_id, r.rating_key) not in seed_pk
        ]

        groups = aggregate_movies(all_rows)
        for g in groups:
            if any((m.server_id, m.rating_key) in seed_pk for m in g.members):
                return g
        return groups[0]  # defensive: seed rows always land in some group

    async def _load_convergence_candidates(
        self,
        db: AsyncSession,
        media_type: str,
        seed_rows: list[Media],
    ) -> list[Media]:
        """CR-F05 helper: bounded candidate pool for ``get_unified_group``.

        Two narrow queries (both scoped to *media_type* + allowed categories,
        never the whole catalog):
          (a) rows sharing a physical imdb_id/tmdb_id with a seed row —
              repairs the imdb-vs-tmdb key split (Pass A /
              ``_merge_by_shared_ids``).
          (b) rows for the same year(s) as the seed rows — a coarse,
              cheap pre-filter; the EXACT title-normalization check that
              decides absorption (Pass B / ``_absorb_title_groups``) still
              runs unchanged inside ``aggregate_movies``/`_converge`, so
              widening the candidate pool here can never mis-absorb an
              unrelated same-year title — it just becomes its own separate
              group that ``get_unified_group`` ignores.
        Deduplicated by (server_id, rating_key).
        """
        imdb_ids = {
            str(r.imdb_id).strip() for r in seed_rows
            if r.imdb_id and str(r.imdb_id).strip()
        }
        tmdb_ids = {
            str(r.tmdb_id).strip() for r in seed_rows
            if r.tmdb_id is not None and str(r.tmdb_id).strip().isdigit()
            and str(r.tmdb_id).strip() != "0"
        }
        years = {r.year for r in seed_rows if r.year is not None}

        found: dict[tuple[str, str], Media] = {}
        # Masked here too: a twin row on a provider in outage must not be
        # folded back into the group the seed query just filtered it out of.
        outage = _outage_clause(await account_outage_service.masked_server_ids(db))

        if imdb_ids or tmdb_ids:
            id_filters = []
            if imdb_ids:
                id_filters.append(Media.imdb_id.in_(imdb_ids))
            if tmdb_ids:
                id_filters.append(Media.tmdb_id.in_(tmdb_ids))
            rows = (await db.execute(
                select(Media).where(
                    Media.type == media_type,
                    Media.is_in_allowed_categories == True,  # noqa: E712
                    or_(*id_filters),
                    *outage,
                )
            )).scalars().all()
            for row in rows:
                found[(row.server_id, row.rating_key)] = row

        if years:
            rows = (await db.execute(
                select(Media).where(
                    Media.type == media_type,
                    Media.is_in_allowed_categories == True,  # noqa: E712
                    Media.year.in_(years),
                    *outage,
                )
            )).scalars().all()
            for row in rows:
                found.setdefault((row.server_id, row.rating_key), row)

        return list(found.values())

    async def get_unified_episodes(
        self, db: AsyncSession, unification_id: str,
    ) -> Optional[tuple[list[Media], SeriesGroup]]:
        """Aggregate episodes of a unified show (all member accounts) into
        per-(season, episode) slots. Returns (member_shows, series_group) or
        None if no show carries that unification_id."""
        # Masking the member shows is enough: the episode query below is
        # scoped to `server_ids` derived from these rows.
        shows = list((await db.execute(
            select(Media).where(
                Media.type == "show",
                Media.unification_id == unification_id,
                Media.is_in_allowed_categories == True,  # noqa: E712
                *_outage_clause(await account_outage_service.masked_server_ids(db)),
            )
        )).scalars().all())
        if not shows:
            return None

        server_ids = {s.server_id for s in shows}
        show_keys = {s.rating_key for s in shows}
        episodes = list((await db.execute(
            select(Media).where(
                Media.type == "episode",
                Media.server_id.in_(server_ids),
                Media.grandparent_rating_key.in_(show_keys),
            )
        )).scalars().all())

        # Same CPU-bound-on-event-loop pattern as get_unified_list (CR-P01) —
        # offloaded identically. Scoped to one show's members/episodes here
        # (not the whole catalog), but the grouping itself is pure Python work
        # over already-loaded rows, so it's just as safe to run off-thread.
        groups = await asyncio.to_thread(aggregate_series, shows, episodes)
        # All member shows share unification_id => exactly one group.
        return shows, groups[0]

    async def get_media_by_key(
        self,
        db: AsyncSession,
        rating_key: str,
        server_id: str,
    ) -> Optional[Media]:
        """Get a single media item by its composite key."""
        result = await db.execute(
            select(Media).where(
                Media.rating_key == rating_key,
                Media.server_id == server_id,
            ).limit(1)
        )
        return result.scalars().first()

    async def count_movies_missing_external(
        self, db: AsyncSession,
    ) -> tuple[int, int, int]:
        """Return (total_movies, missing_imdb, missing_tmdb)."""
        row = (await db.execute(
            select(
                func.count().label("total"),
                func.sum(
                    case((or_(Media.imdb_id.is_(None), Media.imdb_id == ""), 1), else_=0)
                ).label("missing_imdb"),
                func.sum(
                    case((or_(Media.tmdb_id.is_(None), Media.tmdb_id == ""), 1), else_=0)
                ).label("missing_tmdb"),
            ).where(Media.type == "movie")
        )).one()
        return int(row.total or 0), int(row.missing_imdb or 0), int(row.missing_tmdb or 0)

    async def update_external_ids(
        self,
        db: AsyncSession,
        rating_key: str,
        server_id: str,
        *,
        fields: dict,
    ) -> Optional[Media]:
        """Patch a media item with the given fields (imdb_id and/or tmdb_id).

        `fields` only contains keys the caller wants to update — empty dict is a
        no-op that returns the current row. Update applies to every (filter,
        sort_order) variant under (rating_key, server_id). Caller commits via
        Depends(get_db).
        """
        if not fields:
            # ADR 0005 D7/L10: an empty patch is a true no-op — it must NOT
            # lock the row (a client probing with `{}` must not accidentally
            # freeze a media item out of future enrichment).
            return await self.get_media_by_key(db, rating_key, server_id)

        current = await self.get_media_by_key(db, rating_key, server_id)
        if not current:
            return None

        # ADR 0005 D7/L10 (bugfix, coordinator follow-up on W1 review): the
        # admin row form always re-posts BOTH ids on every "Save" — without
        # this guard, re-submitting an already-stored value (or a Save that
        # clears an id that was already blank) would still lock the row and
        # bump `unification_id`/`updated_at` for no actual change. Only a
        # patch that genuinely differs from what's already stored may lock.
        # `"" or None` on BOTH sides: a stored empty string and a cleared
        # field are the same "no id" state, and re-submitting one must not
        # count as a change (the ids are stored as TEXT, so both spellings
        # occur in the wild).
        if not any(
            (getattr(current, k, None) or None) != (v or None)
            for k, v in fields.items()
        ):
            return current

        # ADR 0005 D7/L10 (bugfix): a manual id edit previously left
        # `unification_id`/`history_group_key` stale (still title-based, or
        # pointing at the OLD id) — the row never regrouped with its twins
        # until the next enrichment pass touched it. Recompute from the
        # post-patch ids/year, same helper the sync/enrichment/NFO paths use.
        new_imdb = fields.get("imdb_id", current.imdb_id)
        new_tmdb = fields.get("tmdb_id", current.tmdb_id)
        new_unification_id = calculate_unification_id(
            current.title or "", current.year, new_imdb, new_tmdb,
        )
        new_history_group_key = calculate_history_group_key(
            new_unification_id, rating_key, server_id,
        )

        values = dict(fields)
        values["unification_id"] = new_unification_id
        values["history_group_key"] = new_history_group_key
        # A manual id edit is exactly what the verrou (ADR 0005 D7) exists to
        # protect: from this point on, sync/enrichment/NFO import/the
        # id-consistency scripts must never silently overwrite it again.
        values["match_locked"] = True
        values["match_source"] = "manual"
        values["updated_at"] = now_ms()
        result = await db.execute(
            update(Media)
            .where(Media.rating_key == rating_key, Media.server_id == server_id)
            .values(**values)
        )
        if result.rowcount == 0:
            return None
        await db.flush()
        # ADR 0005 D6/D9/L10: a manual id edit changes group membership
        # (new unification_id) — debounce-schedule a snapshot rebuild for
        # this type so `/api/media/*/unified` picks it up without waiting
        # for the next scheduled pipeline run. Lazy import: `db.database`
        # must not become a module-load-time dependency of this service.
        from app.db.database import async_session_factory
        from app.services import unified_group_service
        unified_group_service.schedule_rebuild(
            current.type, session_factory=async_session_factory,
        )
        return await self.get_media_by_key(db, rating_key, server_id)

    async def enqueue_rescrape(
        self,
        db: AsyncSession,
        rating_key: str,
        server_id: str,
    ) -> Literal["queued", "not_found", "locked"]:
        """Mark a movie for re-enrichment.

        If an EnrichmentQueue row already exists for (rating_key, server_id), reset it
        to pending. Otherwise insert a new pending entry. Returns "not_found" if the
        media item doesn't exist, "locked" (ADR 0005 D7/L8) if the row was manually
        locked via the manual scraper — nothing written, the operator must unlock it
        first — otherwise "queued".
        """
        media = await self.get_media_by_key(db, rating_key, server_id)
        if not media:
            return "not_found"
        if getattr(media, "match_locked", False):
            return "locked"

        existing = await db.execute(
            select(EnrichmentQueue).where(
                EnrichmentQueue.rating_key == rating_key,
                EnrichmentQueue.server_id == server_id,
            )
        )
        row = existing.scalars().first()
        ts = now_ms()
        if row:
            row.status = "pending"
            row.attempts = 0
            row.last_error = None
            row.processed_at = None
            row.created_at = ts
            row.existing_imdb_id = media.imdb_id
            row.existing_tmdb_id = media.tmdb_id
            row.existing_summary = media.summary
        else:
            db.add(EnrichmentQueue(
                rating_key=rating_key,
                server_id=server_id,
                media_type=media.type,
                title=media.title,
                year=media.year,
                status="pending",
                attempts=0,
                created_at=ts,
                existing_imdb_id=media.imdb_id,
                existing_tmdb_id=media.tmdb_id,
                existing_summary=media.summary,
            ))
        await db.flush()
        return "queued"

    async def get_stats(self, db: AsyncSession) -> dict:
        """Get media statistics for health endpoint."""
        total_result = await db.execute(select(func.count()).select_from(Media))
        total = total_result.scalar() or 0

        enriched_result = await db.execute(
            select(func.count()).select_from(Media).where(Media.tmdb_id.isnot(None))
        )
        enriched = enriched_result.scalar() or 0

        broken_result = await db.execute(
            select(func.count()).select_from(Media).where(Media.is_broken == True)
        )
        broken = broken_result.scalar() or 0

        return {
            "total_media": total,
            "enriched_media": enriched,
            "broken_streams": broken,
        }


media_service = MediaService()
