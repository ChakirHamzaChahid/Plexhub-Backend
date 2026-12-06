"""PH-DL-03: physical media download service (docs/20-impl-media-download.md §5).

Pure service layer — no FastAPI/`HTTPException` here (routes map exceptions to
HTTP codes). Reads/writes go through an `AsyncSession` passed in by the
caller: request-path routes pass their own dependency-injected session,
`app.workers.download_worker` opens fresh sessions per attempt via
`async_session_factory` (same pattern as `unified_group_service`).

Security invariant (F-007): the destination path is NEVER client-supplied.
`compute_dest_path` derives + sanitizes a relative path from server-known
metadata; `resolve_confined` is the actual proof (realpath containment) run
again at write time by the worker. See the two functions' docstrings.

Secrets invariant: the upstream Xtream stream URL (contains `user`/`password`
in its query string) is never accepted, stored, or returned by this module —
`download_to_disk` takes an already-built `url` and never logs it or embeds
it in any exception message.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shutil
import unicodedata
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Awaitable, Callable, Optional

import httpx
from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.models.database import (
    DownloadBatch,
    DownloadJob,
    JellyfinMediaItem,
    Media,
    PlexMediaItem,
    XtreamAccount,
)
from app.models.schemas import DownloadJobResponse
from app.services.aggregation_service import canonical_title_year
from app.services.media_service import media_service
from app.services.stream_service import parse_rating_key
from app.utils import metrics
from app.utils.db_retry import run_with_retry
from app.utils.server_id import parse_server_id
from app.utils.ssrf import SsrfBlockedError
from app.utils.ssrf import assert_public_host as _assert_public_host
from app.utils.time import now_ms

logger = logging.getLogger("plexhub.download")

# DownloadJob.state values that are NOT terminal — a job in one of these
# states can still be claimed/canceled/progressed.
NON_TERMINAL_STATES = ("queued", "running")
# DownloadJob.state values that are terminal — eligible for clear_finished /
# retry (failed, canceled only).
TERMINAL_STATES = ("completed", "failed", "canceled")


# --- Exceptions (spec §5.1) --------------------------------------------------

class DownloadDisabledError(RuntimeError):
    """`DOWNLOAD_DIR` is not configured — the download feature is disabled."""


class PathConfinementError(ValueError):
    """A computed destination resolved outside `DOWNLOAD_DIR` (F-007)."""


class DownloadCanceled(Exception):
    """Cooperative cancel — caller must leave the `.part` file intact."""


class DownloadPermanentError(Exception):
    """Non-retryable upstream failure (404/403/bad content-type) -> failed."""


class DownloadTransientError(Exception):
    """Retryable upstream/disk failure (timeout/connect/5xx) -> auto-retry."""


class InsufficientDiskSpaceError(DownloadPermanentError):
    """`DOWNLOAD_DIR`'s filesystem has less free space than
    `DOWNLOAD_MIN_FREE_DISK_MB` (préflight, DL-02). A subclass of
    `DownloadPermanentError` (not `DownloadTransientError`): a full disk
    won't fix itself within the job's auto-retry budget, so this must not
    consume one of `DOWNLOAD_MAX_RETRIES` — it fails the job immediately,
    same as an upstream 404/403."""


# --- Failure-reason classification (S5.2, AUDIT-P8-002/F-103) ---------------

def classify_failure_reason(message: str) -> Optional[str]:
    """Map a download failure's exception message to one of the CLOSED
    ``plexhub_download_failures_total{reason}`` values declared in
    ``app/utils/metrics.py`` (S1.4) — ``http_403 | disk_full | timeout |
    confinement``. Colocated here rather than in the worker because the
    exact wording of every message it matches is owned by THIS module:
    `download_to_disk` and `check_free_disk_space` are the only two call
    sites that ever raise them.

    NEVER returns `None`: every failure maps to exactly one series, so
    `sum(plexhub_download_failures_total)` equals the real failure count.

    S5.2 originally mapped only 4 reasons and returned `None` for every
    other real mode (`upstream 404`, `upstream {5xx}`, `unsafe redirect`,
    `invalid content-type ...`, generic `network error`) and for caller-side
    failures that never reach `download_to_disk` (missing Xtream account /
    Plex source / media row, unresolved stream URL). That was the right call
    at the time — mislabelling a 404 as `http_403` is worse than silence —
    but it left the most common failure mode invisible in a subsystem the
    audit called "totally blind" (AUDIT-P8-002). The enum was therefore
    widened in `app/utils/metrics.py`, and this function now covers it.

    `other` is the honest catch-all, not a dumping ground: a rising `other`
    means a new failure mode appeared and the enum needs a value for it.

    `confinement` (`PathConfinementError`/`DownloadDisabledError`, raised by
    `resolve_confined`) is classified by the WORKER at its own call site
    instead of here — those two exception *types* are already unambiguous
    there, so no message string-match is needed for them.
    """
    if message.startswith("upstream "):
        status = message[9:].split()[0] if len(message) > 9 else ""
        if status == "403":
            return "http_403"
        if status == "404":
            return "http_404"
        if status.isdigit() and 500 <= int(status) <= 599:
            return "http_5xx"
        return "http_other"
    if message.startswith("insufficient free disk space") or message.startswith("disk error"):
        return "disk_full"
    if message == "network timeout":
        return "timeout"
    if message == "network error":
        return "network"
    if message == "unsafe redirect":
        return "unsafe_redirect"
    if message.startswith("invalid content-type"):
        return "invalid_content"
    if "introuvable" in message:
        # Pre-transfer caller-side failures raised by the worker before
        # `download_to_disk` is ever reached: missing/inactive Xtream account,
        # unresolvable stream URL, missing or unsynced Plex source row.
        return "source_missing"
    return "other"


# --- Path confinement (F-007, security-critical) -----------------------------

from app.utils.path_naming import (  # noqa: E402
    MAX_SEGMENT_LEN as _MAX_SEGMENT_LEN,
    remap_ntfs_illegal_chars,  # noqa: F401
    sanitize_path_segment,
)

_DEFAULT_EXT = "ts"


def _sanitize_segment(name: str, *, fallback: str) -> str:
    """Sanitize ONE path segment via shared `app.utils.path_naming` helper."""
    return sanitize_path_segment(
        name,
        fallback=fallback,
        ntfs_remap=True,
        max_len=_MAX_SEGMENT_LEN,
    )


# Whole-token anime markers, compared AFTER casefold + accent stripping
# ("Animé"/"Animés" -> "anime"/"animes"). Deliberately NOT "animation": a
# Western animated film/series (Pixar, Arcane, Les Simpson…) carries the
# TMDB/Plex genre "Animation" and must stay in Movies/ or Series/.
# "japanimation" is an explicit, intended marker (it only ever means anime).
_ANIME_TOKENS = frozenset({"anime", "animes", "japanimation"})
# Two-token phrases that unambiguously mean anime even though each token alone
# does not ("Animation japonaise", "Japanese animation").
_ANIME_BIGRAMS = frozenset({("animation", "japonaise"), ("japanese", "animation")})
_CARTOON_PREFIXES = frozenset({"dessin", "dessins"})
_TOKEN_RE = re.compile(r"\w+", re.UNICODE)


def _anime_tokens(text: str) -> list[str]:
    folded = unicodedata.normalize("NFKD", text.casefold())
    stripped = "".join(ch for ch in folded if not unicodedata.combining(ch))
    return _TOKEN_RE.findall(stripped)


def is_anime_metadata(
    genres: Optional[str] = None,
    category_name: Optional[str] = None,
) -> bool:
    """True when genres or category_name carry an anime marker AS A WHOLE TOKEN.

    Substrings never match ("Animated", "Animalier", "Animation" are not
    anime); the generic "Animation" genre alone is NOT anime.
    """
    for field in (genres, category_name):
        if not field:
            continue
        tokens = _anime_tokens(field)
        for i, tok in enumerate(tokens):
            # "Dessin(s) animé(s)" is French for (Western) cartoons, not anime.
            if tok in _ANIME_TOKENS and (i == 0 or tokens[i - 1] not in _CARTOON_PREFIXES):
                return True
        if any(pair in _ANIME_BIGRAMS for pair in zip(tokens, tokens[1:])):
            return True
    return False


def resolve_target_library(
    media_type: str,
    *,
    target_library: Optional[str] = None,
    genres: Optional[str] = None,
    category_name: Optional[str] = None,
) -> str:
    """Resolve effective target library ('movies' | 'series' | 'anime')."""
    explicit = (target_library or "").strip().lower()
    if explicit in ("movies", "series", "anime"):
        return explicit
    if media_type == "movie":
        return "movies"
    if is_anime_metadata(genres=genres, category_name=category_name):
        return "anime"
    return "series"


async def resolve_series_target_library(
    db: AsyncSession,
    *,
    target_library: Optional[str],
    unification_id: Optional[str],
    show_genres: Optional[list[Optional[str]]] = None,
) -> str:
    """Resolve the target library ONCE for a whole series (all its episodes).

    An explicit operator choice wins. Otherwise the decision reads only
    SERIES-level metadata — never per-episode genres — so every episode job of
    one show lands in the same root whatever the scope (`series_all` /
    `seasons` / `episodes`) or the source (Xtream / Plex / Jellyfin):

      * the genres of EVERY `show` row sharing `unification_id`, across the
        three catalogue tables (`media`, `plex_media_item`,
        `jellyfin_media_item`) — independent of which source was picked;
      * plus `show_genres` (the show rows the caller already loaded — the
        only signal left when `unification_id` is empty).

    Anime if ANY of those show-level rows carries an anime marker; else series.
    """
    explicit = (target_library or "").strip().lower()
    if explicit in ("movies", "series", "anime"):
        return explicit

    genres: list[str] = [g for g in (show_genres or []) if g]
    uid = (unification_id or "").strip()
    if uid:
        for model in (Media, PlexMediaItem, JellyfinMediaItem):
            rows = (await db.execute(
                select(model.genres).where(
                    model.type == "show",
                    model.unification_id == uid,
                    model.genres.is_not(None),
                )
            )).scalars().all()
            genres.extend(g for g in rows if g)

    if any(is_anime_metadata(genres=g) for g in genres):
        return "anime"
    return "series"


def compute_dest_path(
    *,
    media_type: str,
    title: str,
    year: Optional[int],
    season: Optional[int],
    episode: Optional[int],
    ext: str,
    target_library: Optional[str] = None,
) -> str:
    """Relative destination path under `DOWNLOAD_DIR` (or per-library root
    `DOWNLOAD_MOVIES_DIR` / `DOWNLOAD_SERIES_DIR` / `DOWNLOAD_ANIME_DIR`).

    Movies:  ``Movies/<Title (Year)>/<Title (Year)>.<ext>`` (or ``Anime/...``)
    Episode: ``Series/<Show Title>/Season NN/<Show Title> - SxxEyy.<ext>``
             (or ``Anime/<Show Title>/Season NN/...``)
    """
    safe_ext = _sanitize_segment((ext or _DEFAULT_EXT).lstrip("."), fallback=_DEFAULT_EXT)
    display_title = title or "Unknown"
    lib = (target_library or "").strip().lower()

    if media_type == "movie":
        display = f"{display_title} ({year})" if year else display_title
        folder = _sanitize_segment(display, fallback="Unknown")
        root_dir = "Anime" if lib == "anime" else "Movies"
        return f"{root_dir}/{folder}/{folder}.{safe_ext}"

    if media_type == "episode":
        show_folder = _sanitize_segment(display_title, fallback="Unknown")
        season_n = season if season is not None else 0
        episode_n = episode if episode is not None else 0
        season_dir = f"Season {season_n:02d}"
        base_name = f"{show_folder} - S{season_n:02d}E{episode_n:02d}"
        file_name = _sanitize_segment(base_name, fallback=f"S{season_n:02d}E{episode_n:02d}")
        root_dir = "Anime" if lib == "anime" else "Series"
        return f"{root_dir}/{show_folder}/{season_dir}/{file_name}.{safe_ext}"

    raise ValueError(f"unsupported media_type for download: {media_type!r}")


async def check_free_disk_space(target_path: Optional[Path] = None) -> None:
    """Préflight disk-space guard (DL-02, `DOWNLOAD_MIN_FREE_DISK_MB`)."""
    threshold_mb = settings.DOWNLOAD_MIN_FREE_DISK_MB
    if threshold_mb <= 0:
        return

    probe_dir: Optional[Path] = None
    if target_path is not None:
        cur = target_path
        while not cur.exists() and cur != cur.parent:
            cur = cur.parent
        if cur.exists():
            probe_dir = cur
    if probe_dir is None:
        if not settings.DOWNLOAD_DIR:
            return
        probe_dir = Path(settings.DOWNLOAD_DIR)

    def _stat_free_mb() -> float:
        return shutil.disk_usage(probe_dir).free / (1024 * 1024)

    free_mb = await asyncio.to_thread(_stat_free_mb)
    if free_mb < threshold_mb:
        raise InsufficientDiskSpaceError(
            f"insufficient free disk space ({free_mb:.0f} MiB free, {threshold_mb} MiB required)"
        )


def _configured_download_roots() -> list[Path]:
    roots: list[Path] = []
    for raw in (
        settings.DOWNLOAD_DIR,
        settings.DOWNLOAD_MOVIES_DIR,
        settings.DOWNLOAD_SERIES_DIR,
        settings.DOWNLOAD_ANIME_DIR,
    ):
        if raw:
            roots.append(Path(raw).resolve(strict=False))
    return roots


def resolve_confined(rel_path: str) -> Path:
    """Resolve *rel_path* (as stored on `DownloadJob.dest_path`) to an
    ABSOLUTE path proven to sit under the target library root (if configured)
    or `DOWNLOAD_DIR`, or raise `PathConfinementError` (F-007).
    """
    if not rel_path or rel_path.startswith(("/", "\\")) or os.path.isabs(rel_path):
        raise PathConfinementError(f"destination must be relative: {rel_path!r}")
    norm = rel_path.replace("\\", "/")
    base_override: Optional[str] = None
    sub_rel = norm
    if norm.startswith("Movies/") and settings.DOWNLOAD_MOVIES_DIR:
        base_override = settings.DOWNLOAD_MOVIES_DIR
        sub_rel = norm[len("Movies/"):]
    elif norm.startswith("Series/") and settings.DOWNLOAD_SERIES_DIR:
        base_override = settings.DOWNLOAD_SERIES_DIR
        sub_rel = norm[len("Series/"):]
    elif norm.startswith("Anime/") and settings.DOWNLOAD_ANIME_DIR:
        base_override = settings.DOWNLOAD_ANIME_DIR
        sub_rel = norm[len("Anime/"):]

    raw_base = base_override or settings.DOWNLOAD_DIR
    if not raw_base:
        raise DownloadDisabledError("DOWNLOAD_DIR is not configured")
    base = Path(raw_base).resolve(strict=False)
    resolved = Path(os.path.realpath(base / sub_rel))
    if resolved != base and base not in resolved.parents:
        raise PathConfinementError(f"destination escapes DOWNLOAD_DIR: {rel_path!r}")
    return resolved


# --- Transfer primitive (spec §5.3) ------------------------------------------

@dataclass
class DownloadResult:
    bytes_downloaded: int
    bytes_total: Optional[int]
    already_present: bool   # dest final déjà là (skip-if-exists)
    resumed: bool            # repris via Range depuis un .part


_ERROR_CONTENT_TYPES = ("text/html", "application/json", "text/plain", "text/xml")


def _is_error_content_type(content_type: str) -> bool:
    if not content_type:
        return False
    return content_type.split(";")[0].strip().lower() in _ERROR_CONTENT_TYPES


def _parse_bytes_total(headers: httpx.Headers, resume_from: int) -> Optional[int]:
    content_range = headers.get("content-range")
    if content_range and "/" in content_range:
        total_str = content_range.rsplit("/", 1)[-1].strip()
        if total_str.isdigit():
            return int(total_str)
    content_length = headers.get("content-length")
    if content_length and content_length.isdigit():
        return resume_from + int(content_length)
    return None


def _parse_content_range_start(headers: httpx.Headers) -> Optional[int]:
    """Extract the starting offset from a `Content-Range: bytes <start>-<end>/<total>`
    response header, or `None` if absent/unparseable (CR-MIN-2 — used to prove a
    206 response actually resumes from the offset we asked for)."""
    content_range = (headers.get("content-range") or "").strip()
    if not content_range.lower().startswith("bytes"):
        return None
    spec = content_range[len("bytes"):].strip()
    start_str = spec.split("-", 1)[0].strip()
    return int(start_str) if start_str.isdigit() else None


async def _assert_public_redirect_host(host: Optional[str]) -> None:
    """DL-01 SSRF guard for a followed redirect target.

    Raise ``DownloadPermanentError`` unless *every* address ``host`` resolves to
    is a public, routable IP. Rejects loopback / RFC1918 / link-local
    (incl. 169.254.169.254 cloud metadata) / reserved / multicast, so following
    a provider's 302 can never make us fetch an internal address. The raised
    message never contains the host or the URL (they can embed Xtream creds).

    Thin delegation to the shared `app.utils.ssrf` predicate (CR-S08) — the
    resolution/validation logic itself, the DNS-verdict cache, and the
    allow-list live there now so the DAV relay, library image downloads, and
    stream health-check probes can all share the exact same guard instead of
    four independent copies. This function only maps `SsrfBlockedError` to
    the `DownloadPermanentError` this module's callers already expect.

    Residual caveat (documented in full in `app.utils.ssrf`): this validates
    the hostname's *current* resolution; a determined attacker could
    DNS-rebind between this check and httpx's own connect. That is a far more
    involved attack than the plain "302 to 127.0.0.1" this guards against,
    and out of scope for a self-hosted puller against an operator-chosen
    provider.
    """
    try:
        await _assert_public_host(host)
    except SsrfBlockedError:
        raise DownloadPermanentError("unsafe redirect") from None


# Public alias (house convention for cross-module reuse of a private
# helper), kept for backward compatibility. `app/dav/relay.py` now imports
# `app.utils.ssrf.assert_public_host` directly instead (breaks the
# `services -> dav` edge of the `services <-> dav` import cycle,
# AUDIT-P4-007 — see app/dav/relay.py's module docstring).
assert_public_redirect_host = _assert_public_redirect_host


async def download_to_disk(
    url: str,
    dest: Path,
    *,
    on_progress: Optional[Callable[[int, Optional[int]], Awaitable[None]]] = None,
    cancel_check: Optional[Callable[[], Awaitable[bool]]] = None,
    chunk_bytes: int = settings.DOWNLOAD_CHUNK_BYTES,
    fallback_urls: Optional[list[str]] = None,
    hls_fallback_url: Optional[str] = None,
) -> DownloadResult:
    """GET streaming httpx into `<dest>.part`, atomic promotion on success.

    - Skip-if-exists: `dest` present (size>0) and no `.part` -> `already_present`.
    - Resume: existing `.part` (size n>0) -> `Range: bytes=n-`; 206 with a
      `Content-Range` start matching the requested offset appends; a 206
      whose `Content-Range` start does NOT match (non-compliant provider) is
      treated like Range-ignored and truncates/restarts (CR-MIN-2 — avoids a
      gap/overlap in `.part`); 200 (Range ignored) truncates/restarts; 416
      promotes the `.part` as-is.
    - UA = `settings.XTREAM_USER_AGENT`. `follow_redirects=False` on the client
      so we vet redirects ourselves (DL-01, SSRF hardening): real Xtream
      providers 302 a stream URL to their CDN, so up to
      `settings.DOWNLOAD_MAX_REDIRECTS` hops ARE followed inline, but only after
      each hop's target is confirmed to resolve to a public IP — a 302 to an
      internal address (loopback/RFC1918/`169.254.169.254`) is still rejected,
      never fetched. Set `DOWNLOAD_MAX_REDIRECTS=0` to restore the old strict
      behaviour (any 3xx is a permanent failure).
    - `mkdir`/`stat`/`os.replace` are offloaded via `asyncio.to_thread`;
      buffered chunk writes stay inline (accepted I/O, same as elsewhere).
    - `fallback_urls` (optional, ordered): additional candidate URLs tried, in
      order, ONLY when the current source answers **403** before any byte is
      transferred. This is the Plex "download disabled" case — a shared server
      with `?download=1` gated off still serves the byte-identical original
      file via the direct-play part URL (no `download=1`), so switching to it
      recovers the transfer without consuming the retry budget. Empty/None (the
      Xtream default) leaves the 403 behaviour unchanged: a permanent failure.
    - On cancel/failure the `.part` is left on disk — never promoted.
    - No message raised here ever contains `url` (it may carry Xtream creds).
    """
    part = dest.with_name(dest.name + ".part")
    # Ordered direct-stream fallbacks (Plex download-disabled recovery). A 403
    # on the current source pops the next one instead of failing permanently.
    pending_fallbacks: list[str] = list(fallback_urls or [])

    def _prepare() -> tuple[int, int]:
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest_size = dest.stat().st_size if dest.exists() else -1
        part_size = part.stat().st_size if part.exists() else -1
        return dest_size, part_size

    dest_size, part_size = await asyncio.to_thread(_prepare)

    if dest_size > 0 and part_size < 0:
        return DownloadResult(
            bytes_downloaded=dest_size, bytes_total=dest_size,
            already_present=True, resumed=False,
        )

    resume_from = part_size if part_size > 0 else 0
    headers = {"User-Agent": settings.XTREAM_USER_AGENT}
    if resume_from > 0:
        headers["Range"] = f"bytes={resume_from}-"

    timeout = httpx.Timeout(
        connect=settings.DOWNLOAD_CONNECT_TIMEOUT,
        read=settings.DOWNLOAD_READ_TIMEOUT,
        write=settings.DOWNLOAD_READ_TIMEOUT,
        pool=settings.DOWNLOAD_CONNECT_TIMEOUT,
    )

    use_hls_fallback = False
    try:
        async with httpx.AsyncClient(timeout=timeout, follow_redirects=False) as client:
            # follow_redirects stays False so we vet each hop ourselves (DL-01).
            # Real Xtream providers 302 a stream URL to their CDN, so a 3xx is
            # followed — but only after its target is confirmed to resolve to a
            # public IP (loopback/RFC1918/link-local/etc. rejected, never
            # fetched). The redirect is handled inside the streaming request
            # loop, so a non-redirecting provider still makes exactly one
            # request. DOWNLOAD_MAX_REDIRECTS=0 restores the old strict "any
            # 3xx is a permanent failure" behaviour.
            redirects_left = settings.DOWNLOAD_MAX_REDIRECTS
            while True:
                await _assert_public_redirect_host(httpx.URL(url).host)
                async with client.stream("GET", url, headers=headers) as resp:
                    if resp.status_code in (301, 302, 303, 307, 308):
                        location = resp.headers.get("location")
                        if not location or redirects_left <= 0:
                            raise DownloadPermanentError(f"upstream {resp.status_code}")
                        next_url = str(resp.url.join(location))
                        await _assert_public_redirect_host(httpx.URL(next_url).host)
                        url = next_url
                        redirects_left -= 1
                        continue

                    if resp.status_code == 416:
                        # `.part` is already complete per the server -> promote as-is.
                        await asyncio.to_thread(os.replace, part, dest)
                        return DownloadResult(
                            bytes_downloaded=resume_from, bytes_total=resume_from,
                            already_present=False, resumed=True,
                        )
                    if resp.status_code == 403 and pending_fallbacks:
                        # Plex "download disabled": a shared server gates the
                        # `?download=1` URL with 403 but still serves the
                        # byte-identical original file via the direct-play part
                        # URL. Switch to the next candidate WITHOUT consuming the
                        # retry budget or touching `.part` (a 403 wrote nothing);
                        # `resume_from`/Range headers stay valid for the retry.
                        # Never logs the URL/token (only this benign line).
                        url = pending_fallbacks.pop(0)
                        redirects_left = settings.DOWNLOAD_MAX_REDIRECTS
                        logger.info(
                            "Download: primary source rejected (403) — retrying"
                            " via direct-stream fallback"
                        )
                        continue
                    if resp.status_code == 403 and hls_fallback_url:
                        logger.info(
                            "Download: direct-stream rejected (403) — switching"
                            " to Plex HLS transcode fallback"
                        )
                        use_hls_fallback = True
                        break
                    if resp.status_code in (404, 403):
                        raise DownloadPermanentError(f"upstream {resp.status_code}")
                    if resp.status_code >= 500 or resp.status_code == 429:
                        raise DownloadTransientError(f"upstream {resp.status_code}")
                    if resp.status_code not in (200, 206):
                        raise DownloadPermanentError(f"upstream {resp.status_code}")

                    content_type = resp.headers.get("content-type", "")
                    if _is_error_content_type(content_type):
                        raise DownloadPermanentError(
                            f"invalid content-type {content_type.split(';')[0].strip()}"
                        )

                    if resp.status_code == 206:
                        range_start = _parse_content_range_start(resp.headers)
                        if range_start is not None and range_start != resume_from:
                            # CR-MIN-2: the server's resumed offset doesn't match
                            # what we asked for (`Range: bytes={resume_from}-`) —
                            # appending here would leave a gap or duplicate a
                            # byte range in `.part`. Treat exactly like a "200,
                            # Range ignored" response: truncate and restart.
                            logger.warning(
                                "Download: Content-Range start %d != requested resume offset %d"
                                " — restarting .part instead of appending",
                                range_start, resume_from,
                            )
                            mode = "wb"
                            resume_from = 0
                            resumed = False
                        else:
                            mode = "ab"
                            resumed = True
                    else:
                        mode = "wb"
                        resume_from = 0
                        resumed = False

                    bytes_total = _parse_bytes_total(resp.headers, resume_from)
                    bytes_done = resume_from

                    f = await asyncio.to_thread(open, part, mode)

                    def _flush_and_close(fh) -> None:
                        try:
                            fh.flush()
                        finally:
                            fh.close()

                    try:
                        async for chunk in resp.aiter_bytes(chunk_bytes):
                            if not chunk:
                                continue
                            await asyncio.to_thread(f.write, chunk)
                            bytes_done += len(chunk)
                            # S5.2 (AUDIT-P8-002/F-103): count REAL bytes
                            # transferred over the wire this call, not the
                            # final file size — correct across resumes/retries
                            # (a job resumed 3x increments by each delta, never
                            # the same byte twice) and across a cancel (bytes
                            # already flushed to `.part` before the cancel are
                            # real bytes written to disk, so they still count
                            # even though `.part` is never promoted).
                            metrics.download_bytes_total.inc(len(chunk))
                            if on_progress is not None:
                                await on_progress(bytes_done, bytes_total)
                            if cancel_check is not None and await cancel_check():
                                raise DownloadCanceled("canceled")
                    finally:
                        await asyncio.to_thread(_flush_and_close, f)

                    await asyncio.to_thread(os.replace, part, dest)
                    return DownloadResult(
                        bytes_downloaded=bytes_done, bytes_total=bytes_total,
                        already_present=False, resumed=resumed,
                    )
    except DownloadCanceled:
        raise
    except DownloadPermanentError:
        raise
    except DownloadTransientError:
        raise
    except httpx.TimeoutException:
        # `from None`: never chain the original exception (its repr can
        # embed connection/host details) into anything a caller might log.
        raise DownloadTransientError("network timeout") from None
    except httpx.TransportError:
        raise DownloadTransientError("network error") from None
    except httpx.HTTPError:
        raise DownloadTransientError("network error") from None
    except OSError as exc:
        raise DownloadTransientError(
            f"disk error: {exc.strerror or exc.__class__.__name__}"
        ) from None

    if use_hls_fallback and hls_fallback_url:
        return await download_hls_to_disk(
            hls_fallback_url,
            dest,
            on_progress=on_progress,
            cancel_check=cancel_check,
        )
    raise DownloadPermanentError("upstream 403")


async def download_hls_to_disk(
    hls_url: str,
    dest: Path,
    *,
    on_progress: Optional[Callable[[int, Optional[int]], Awaitable[None]]] = None,
    cancel_check: Optional[Callable[[], Awaitable[bool]]] = None,
) -> DownloadResult:
    """Capture a Plex HLS transcode stream and atomically remux to .mp4/.mkv.

    Writes into `<dest>.hls.part` inside `dest.parent` (confined directory)
    and promotes to `dest` via `os.replace` only on zero exit code and
    non-empty output. Never logs `hls_url` (contains `X-Plex-Token`).
    """
    parsed = httpx.URL(hls_url)
    if parsed.scheme not in ("http", "https") or not parsed.host:
        raise DownloadPermanentError("invalid hls url")
    await _assert_public_redirect_host(parsed.host)

    ffmpeg_bin = shutil.which("ffmpeg")
    if not ffmpeg_bin:
        raise DownloadPermanentError("ffmpeg unavailable for HLS fallback")

    await asyncio.to_thread(dest.parent.mkdir, parents=True, exist_ok=True)
    tmp_part = dest.with_name(dest.name + ".hls.part")
    resolved_tmp = str(tmp_part.resolve())

    if dest.suffix.lower() == ".mp4":
        mux_args = ["-f", "mp4", "-movflags", "+faststart"]
    else:
        mux_args = ["-f", "matroska"]

    cmd = [
        ffmpeg_bin,
        "-nostdin",
        "-hide_banner",
        "-loglevel", "error",
        "-protocol_whitelist", "http,https,tcp,tls,crypto",
        "-user_agent", settings.XTREAM_USER_AGENT,
        "-i", hls_url,
        "-c", "copy",
        *mux_args,
        "-y",
        resolved_tmp,
    ]

    def _cleanup_tmp() -> None:
        try:
            tmp_part.unlink(missing_ok=True)
        except OSError:
            pass

    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        while proc.returncode is None:
            if cancel_check is not None and await cancel_check():
                proc.terminate()
                try:
                    await asyncio.wait_for(proc.wait(), timeout=5.0)
                except asyncio.TimeoutError:
                    proc.kill()
                    await proc.wait()
                await asyncio.to_thread(_cleanup_tmp)
                raise DownloadCanceled("canceled")
            try:
                await asyncio.wait_for(proc.wait(), timeout=1.0)
            except asyncio.TimeoutError:
                continue

        if proc.returncode != 0:
            await asyncio.to_thread(_cleanup_tmp)
            raise DownloadPermanentError("hls remux failed")

        file_size = await asyncio.to_thread(lambda: tmp_part.stat().st_size if tmp_part.exists() else 0)
        if file_size <= 0:
            await asyncio.to_thread(_cleanup_tmp)
            raise DownloadPermanentError("hls remux produced empty file")

        await asyncio.to_thread(os.replace, tmp_part, dest)
        metrics.download_bytes_total.inc(file_size)
        if on_progress is not None:
            await on_progress(file_size, file_size)
        return DownloadResult(
            bytes_downloaded=file_size,
            bytes_total=file_size,
            already_present=False,
            resumed=False,
        )
    except DownloadCanceled:
        raise
    except DownloadPermanentError:
        raise
    except OSError as exc:
        await asyncio.to_thread(_cleanup_tmp)
        raise DownloadTransientError(
            f"disk error: {exc.strerror or exc.__class__.__name__}"
        ) from None


def find_external_subtitle(dest: Path, target_lang: str) -> Optional[Path]:
    """Find an adjacent external subtitle file (.srt or .vtt) for *dest*.

    Excludes the target sidecar `<stem>.<target_lang>.srt` itself so we never
    re-translate an already-generated sidecar. Prefers `.srt` over `.vtt`.
    """
    parent = dest.parent
    if not parent.is_dir():
        return None
    stem = dest.stem
    target_name = f"{stem}.{target_lang}.srt".lower()

    candidates: list[Path] = []
    for ext in (".srt", ".vtt"):
        exact = parent / f"{stem}{ext}"
        if exact.is_file() and exact.name.lower() != target_name:
            candidates.append(exact)
        for p in sorted(parent.glob(f"{glob_escape(stem)}.*{ext}")):
            if p.is_file() and p.name.lower() != target_name and p not in candidates:
                candidates.append(p)
    return candidates[0] if candidates else None


def glob_escape(s: str) -> str:
    """Escape glob metacharacters in a filename stem."""
    return s.replace("[", "[[]").replace("?", "[?]").replace("*", "[*]")


def write_sidecar_subtitle(dest: Path, lang: str, content: str) -> Path:
    """Atomically write `<stem>.<lang>.srt` in `dest.parent` (confined dir)."""
    roots = _configured_download_roots()
    if roots:
        parent_resolved = dest.parent.resolve()
        if not any(parent_resolved == r or parent_resolved.is_relative_to(r) for r in roots):
            raise PathConfinementError("subtitle sidecar escapes DOWNLOAD_DIR")
    sidecar = dest.with_name(f"{dest.stem}.{lang}.srt")
    tmp = sidecar.with_name(sidecar.name + ".tmp")
    sidecar.parent.mkdir(parents=True, exist_ok=True)
    tmp.write_text(content, encoding="utf-8")
    os.replace(tmp, sidecar)
    return sidecar


# --- Enqueue (spec §5.4) ------------------------------------------------------

@dataclass
class EnqueueResult:
    jobs: list[DownloadJob]
    batch_id: Optional[str]
    error: Optional[str]          # user-facing message; jobs=[] when set


def _ext_from_rating_key(rating_key: str) -> str:
    parsed = parse_rating_key(rating_key)
    return parsed.get("ext") or _DEFAULT_EXT


async def _find_non_terminal_job(
    db: AsyncSession, server_id: str, rating_key: str,
) -> Optional[DownloadJob]:
    result = await db.execute(
        select(DownloadJob)
        .where(
            DownloadJob.server_id == server_id,
            DownloadJob.rating_key == rating_key,
            DownloadJob.state.in_(NON_TERMINAL_STATES),
        )
        .order_by(DownloadJob.created_at.desc())
        .limit(1)
    )
    return result.scalars().first()


find_non_terminal_job = _find_non_terminal_job  # public alias for plex_download_service (C5)


async def _resolve_active_account(db: AsyncSession, server_id: str) -> Optional[XtreamAccount]:
    account_id = parse_server_id(server_id)
    if not account_id:
        return None
    result = await db.execute(
        select(XtreamAccount).where(
            XtreamAccount.id == account_id,
            XtreamAccount.is_active == True,  # noqa: E712
        )
    )
    return result.scalars().first()


# --- Granular reads: per-season / per-episode sources + size (X2) -----------

@dataclass
class XtreamSeasonSources:
    season: int
    sources: list[dict]   # {server_id, series_rating_key, label, episode_count, size_bytes, size_estimated}


@dataclass
class XtreamEpisodeSources:
    season: int
    episode: int
    title: str
    sources: list[dict]   # {server_id, episode_rating_key, label, size_bytes, size_estimated}


def _extract_video_bitrate_bps(media_parts_json: Optional[str]) -> Optional[int]:
    """Best-effort VIDEO stream bitrate (bits/sec) from a `Media.media_parts`
    JSON blob — the structure `sync_worker._build_media_parts` writes (a list
    of "parts", each with a `streams[]` list holding one `{"type":
    "VideoStream", "bitrate": <bps>}` entry for Xtream VOD/episodes). Also
    tries the `bit_rate` key defensively (ffprobe-style naming some
    producers use). Parses defensively — this is untrusted/legacy stored
    JSON — and returns `None` on anything missing/malformed rather than
    raising.
    """
    if not media_parts_json:
        return None
    try:
        parts = json.loads(media_parts_json)
    except (TypeError, ValueError):
        return None
    if not isinstance(parts, list):
        return None
    for part in parts:
        if not isinstance(part, dict):
            continue
        streams = part.get("streams")
        if not isinstance(streams, list):
            continue
        for stream in streams:
            if not isinstance(stream, dict) or stream.get("type") != "VideoStream":
                continue
            raw = stream.get("bitrate", stream.get("bit_rate"))
            try:
                bitrate = int(raw)
            except (TypeError, ValueError):
                continue
            if bitrate > 0:
                return bitrate
    return None


def estimate_media_size(media_row: Media) -> tuple[Optional[int], bool]:
    """Best-effort byte size for one `Media` row -> `(size_bytes, is_estimated)`.

    - `file_size` populated (health-check HEAD `Content-Length`, exact,
      bytes) -> `(file_size, False)`.
    - Otherwise, an INDICATIVE estimate derived from the video stream's
      bitrate (`media_parts` JSON, bits/sec) x duration (`Media.duration`,
      milliseconds): ``bytes ≈ bitrate_bps / 8 * duration_s``. This ignores
      audio/container overhead and is only as good as the provider's
      ffprobe-style metadata (sync-time `info.video.bit_rate`/
      `info.duration_secs`) — never treat it as authoritative disk usage;
      `is_estimated=True` flags it so callers/UI can label it accordingly.
    - Neither available -> `(None, False)`.

    Public on purpose: reused by other download read-paths (e.g. the
    film/whole-series version picker) that want a size without duplicating
    this fallback chain.
    """
    if media_row.file_size:
        return int(media_row.file_size), False

    duration_ms = media_row.duration
    if not duration_ms or duration_ms <= 0:
        return None, False

    bitrate_bps = _extract_video_bitrate_bps(media_row.media_parts)
    if not bitrate_bps:
        return None, False

    duration_s = duration_ms / 1000.0
    estimated_bytes = int(bitrate_bps / 8 * duration_s)
    if estimated_bytes <= 0:
        return None, False
    return estimated_bytes, True


def _source_sort_key(entry: dict) -> tuple[bool, int]:
    """Sort sources by size descending, unknown (`None`) size last — shared
    by both `list_series_*_with_sources` helpers below."""
    size = entry["size_bytes"]
    return (size is None, -(size or 0))


async def list_series_seasons_with_sources(
    db: AsyncSession, unification_id: str,
) -> list[XtreamSeasonSources]:
    """Per-season, per-source breakdown for a unified series (X2 — the
    Xtream/`media` counterpart of the Plex season/episode source pickers).

    Reuses `media_service.get_unified_episodes` (the SAME cross-account
    episode aggregation — `aggregation_service.aggregate_series` — the admin
    "versions" panel and the `/episodes/unified` API already use) so the
    (season, source) grouping matches exactly; this only adds an
    episode-count + summed size on top. Returns `[]` if `unification_id`
    doesn't resolve to a show.
    """
    result = await media_service.get_unified_episodes(db, unification_id)
    if result is None:
        return []
    _shows, series_group = result
    labels = await media_service.account_labels(db)

    # (server_id, season) -> running accumulator.
    per_source: dict[tuple[str, int], dict] = {}
    for slot in series_group.slots:
        for ep in slot.members:
            key = (ep.server_id, slot.season)
            acc = per_source.setdefault(key, {
                "series_rating_key": ep.grandparent_rating_key,
                "episode_count": 0,
                "sized_count": 0,
                "size_bytes": 0,
                "size_estimated": False,
                "has_any_size": False,
            })
            acc["episode_count"] += 1
            size, estimated = estimate_media_size(ep)
            if size is not None:
                acc["size_bytes"] += size
                acc["sized_count"] += 1
                acc["size_estimated"] = acc["size_estimated"] or estimated
                acc["has_any_size"] = True

    by_season: dict[int, list[dict]] = {}
    for (server_id, season), acc in per_source.items():
        # Flag the season sum as estimated when some episodes have no known
        # size: the sum then only covers `sized_count`/`episode_count` files and
        # UNDER-reports the true total — showing it as exact would mislead the
        # operator on disk usage.
        partial = acc["has_any_size"] and acc["sized_count"] < acc["episode_count"]
        by_season.setdefault(season, []).append({
            "server_id": server_id,
            "series_rating_key": acc["series_rating_key"],
            "label": labels.get(server_id, server_id),
            "episode_count": acc["episode_count"],
            "size_bytes": acc["size_bytes"] if acc["has_any_size"] else None,
            "size_estimated": acc["size_estimated"] or partial,
        })

    return [
        XtreamSeasonSources(season=season, sources=sorted(by_season[season], key=_source_sort_key))
        for season in sorted(by_season)
    ]


async def list_series_episodes_with_sources(
    db: AsyncSession, unification_id: str, season: int,
) -> list[XtreamEpisodeSources]:
    """Per-(season, episode), per-source breakdown for a unified series, one
    season at a time. Same aggregation source as
    `list_series_seasons_with_sources`. Returns `[]` if `unification_id`
    doesn't resolve to a show, or that show has no episodes in `season`.
    """
    result = await media_service.get_unified_episodes(db, unification_id)
    if result is None:
        return []
    _shows, series_group = result
    labels = await media_service.account_labels(db)

    out: list[XtreamEpisodeSources] = []
    for slot in series_group.slots:
        if slot.season != season:
            continue
        sources = []
        for ep in sorted(slot.members, key=lambda m: (m.server_id or "", m.rating_key or "")):
            size, estimated = estimate_media_size(ep)
            sources.append({
                "server_id": ep.server_id,
                "episode_rating_key": ep.rating_key,
                "label": labels.get(ep.server_id, ep.server_id),
                "size_bytes": size,
                "size_estimated": estimated,
            })
        sources.sort(key=_source_sort_key)
        out.append(XtreamEpisodeSources(
            season=slot.season, episode=slot.episode,
            title=slot.best.title or "", sources=sources,
        ))

    out.sort(key=lambda x: x.episode)
    return out


async def enqueue_selection(
    db: AsyncSession,
    *,
    media_type: str,           # 'movie' | 'show' (type of the selection)
    unification_id: str,
    server_id: Optional[str] = None,
    rating_key: Optional[str] = None,
    scope: str,                # 'movie' | 'series_all' | 'seasons' | 'episodes'
    season_picks: Optional[list[tuple[int, str, str]]] = None,  # (season, server_id, series_rating_key) — scope='seasons'
    episode_picks: Optional[list[tuple[str, str]]] = None,      # (server_id, episode_rating_key) — scope='episodes'
    target_library: Optional[str] = None,
) -> EnqueueResult:
    """Resolve an operator selection into 1..N persisted `DownloadJob` rows.

    Movie -> exactly one job (`batch_id=None`). Series -> one `DownloadBatch` +
    one job per episode of the chosen source (`scope=series_all`). `scope=seasons`/`scope=episodes` (X2 —
    granular per-season/per-episode picker, one physical source PER UNIT,
    mirroring `plex_download_service.enqueue_plex_selection`'s shape) resolve
    `season_picks`/`episode_picks` instead of a single `server_id`/
    `rating_key` — each pick names its own source, so one selection can span
    multiple accounts/seasons/episodes; `server_id`/`rating_key` are unused
    for those two scopes. Never raises for a "normal" failure mode (missing
    config/account/media/episodes, empty season/episode selection) — those
    come back as `EnqueueResult(jobs=[], error=...)`.
    """
    if not settings.DOWNLOAD_DIR:
        return EnqueueResult(jobs=[], batch_id=None, error="DOWNLOAD_DIR n'est pas défini")

    if scope == "seasons":
        return await _enqueue_seasons(
            db, media_type=media_type, unification_id=unification_id,
            season_picks=season_picks, target_library=target_library,
        )

    if scope == "episodes":
        return await _enqueue_episodes(
            db, media_type=media_type, unification_id=unification_id,
            episode_picks=episode_picks, target_library=target_library,
        )

    account = await _resolve_active_account(db, server_id)
    if account is None:
        return EnqueueResult(
            jobs=[], batch_id=None, error="Compte source introuvable ou inactif",
        )

    if scope == "movie":
        media_row = (await db.execute(
            select(Media)
            .where(Media.server_id == server_id, Media.rating_key == rating_key)
            .limit(1)
        )).scalars().first()
        if media_row is None:
            return EnqueueResult(jobs=[], batch_id=None, error="Media introuvable")

        existing = await _find_non_terminal_job(db, server_id, rating_key)
        if existing is not None:
            return EnqueueResult(jobs=[existing], batch_id=existing.batch_id, error=None)

        title, year = canonical_title_year(media_row)
        eff_lib = resolve_target_library(
            "movie", target_library=target_library,
            genres=media_row.genres, category_name=getattr(media_row, "category_name", None),
        )
        dest_path = compute_dest_path(
            media_type="movie", title=title, year=year,
            season=None, episode=None, ext=_ext_from_rating_key(rating_key),
            target_library=eff_lib,
        )
        job = DownloadJob(
            id=uuid.uuid4().hex,
            batch_id=None,
            server_id=server_id,
            rating_key=rating_key,
            media_type="movie",
            unification_id=unification_id or None,
            title=title,
            season=None,
            episode=None,
            dest_path=dest_path,
            state="queued",
            bytes_total=None,
            bytes_done=0,
            attempts=0,
            created_at=now_ms(),
            updated_at=now_ms(),
        )
        db.add(job)

        async def _commit_movie() -> None:
            await db.commit()

        await run_with_retry(_commit_movie, op="enqueue_movie")
        logger.info("Download enqueued: movie job=%s title=%r", job.id, job.title)
        return EnqueueResult(jobs=[job], batch_id=None, error=None)

    if scope == "series_all":
        show_row = (await db.execute(
            select(Media)
            .where(Media.server_id == server_id, Media.rating_key == rating_key)
            .limit(1)
        )).scalars().first()
        if show_row is None:
            return EnqueueResult(jobs=[], batch_id=None, error="Série introuvable")

        episode_filters = [
            Media.type == "episode",
            Media.server_id == server_id,
            Media.grandparent_rating_key == rating_key,
        ]

        episodes = list((await db.execute(
            select(Media).where(*episode_filters)
        )).scalars().all())
        if not episodes:
            return EnqueueResult(jobs=[], batch_id=None, error="aucun épisode disponible")

        show_title, show_year = canonical_title_year(show_row)
        eff_lib = await resolve_series_target_library(
            db, target_library=target_library,
            unification_id=unification_id or show_row.unification_id,
            show_genres=[show_row.genres],
        )
        batch = DownloadBatch(
            id=uuid.uuid4().hex,
            media_type=media_type or "show",
            unification_id=unification_id or None,
            title=show_title,
            server_id=server_id,
            rating_key=rating_key,
            scope=scope,
            total_jobs=0,
            created_at=now_ms(),
        )
        db.add(batch)

        jobs: list[DownloadJob] = []
        new_job_count = 0
        seen_pk: set[tuple[str, str]] = set()
        for ep in episodes:
            pk = (ep.server_id, ep.rating_key)
            if pk in seen_pk:
                continue
            seen_pk.add(pk)

            existing = await _find_non_terminal_job(db, ep.server_id, ep.rating_key)
            if existing is not None:
                jobs.append(existing)
                continue

            dest_path = compute_dest_path(
                media_type="episode", title=show_title, year=show_year,
                season=ep.parent_index, episode=ep.index,
                ext=_ext_from_rating_key(ep.rating_key),
                target_library=eff_lib,
            )
            job = DownloadJob(
                id=uuid.uuid4().hex,
                batch_id=batch.id,
                server_id=ep.server_id,
                rating_key=ep.rating_key,
                media_type="episode",
                unification_id=unification_id or None,
                title=ep.title or show_title,
                season=ep.parent_index,
                episode=ep.index,
                dest_path=dest_path,
                state="queued",
                bytes_total=None,
                bytes_done=0,
                attempts=0,
                created_at=now_ms(),
                updated_at=now_ms(),
            )
            db.add(job)
            jobs.append(job)
            new_job_count += 1

        # total_jobs counts only jobs actually linked to THIS batch — a
        # reused (deduped) job may still point at an earlier batch_id.
        batch.total_jobs = new_job_count

        async def _commit_series() -> None:
            await db.commit()

        await run_with_retry(_commit_series, op="enqueue_series")
        logger.info(
            "Download enqueued: series batch=%s title=%r jobs=%d (new=%d)",
            batch.id, batch.title, len(jobs), new_job_count,
        )
        return EnqueueResult(jobs=jobs, batch_id=batch.id, error=None)

    return EnqueueResult(jobs=[], batch_id=None, error=f"scope inconnu: {scope!r}")


# --- Granular enqueue: per-season / per-episode picks (X2) -------------------
#
# `scope='seasons'`/`scope='episodes'` mirror `plex_download_service`'s
# `_enqueue_seasons`/`_enqueue_episodes`/`_persist_batch_and_jobs` 1:1 (same
# shape: resolve picks -> one `DownloadBatch` + N deduped `DownloadJob`s),
# adapted to the `media` table. Deliberately NOT wired into the
# `series_all` block above — that already-tested code path
# is left byte-for-byte unchanged; these are new, additive scopes only.


async def _persist_episode_batch(
    db: AsyncSession,
    *,
    media_type: str,
    unification_id: str,
    scope: str,
    batch_server_id: str,
    batch_rating_key: str,
    batch_title: str,
    episodes: list[Media],
    show_title_for: Callable[[Media], Optional[str]],
    op: str,
    library: str,
) -> EnqueueResult:
    """Create one `DownloadBatch` + one `DownloadJob` per episode, deduped
    against any existing non-terminal job for the same `(server_id,
    rating_key)`. Shared by the `seasons`/`episodes` scopes — they differ
    only in how `episodes`/`batch_title`/`show_title_for` were resolved by
    the caller. `batch_server_id`/`batch_rating_key` are the FIRST pick —
    used only for the batch's back-nav fields, never to filter `episodes`
    (each episode already carries its own source). `library` is the
    series-level root resolved ONCE by `resolve_series_target_library` —
    never re-derived per episode."""
    batch = DownloadBatch(
        id=uuid.uuid4().hex,
        media_type=media_type or "show",
        unification_id=unification_id or None,
        title=batch_title,
        server_id=batch_server_id,
        rating_key=batch_rating_key,
        scope=scope,
        total_jobs=0,
        created_at=now_ms(),
    )
    db.add(batch)

    jobs: list[DownloadJob] = []
    new_job_count = 0
    seen_pk: set[tuple[str, str]] = set()
    for ep in episodes:
        pk = (ep.server_id, ep.rating_key)
        if pk in seen_pk:
            continue
        seen_pk.add(pk)

        existing = await _find_non_terminal_job(db, ep.server_id, ep.rating_key)
        if existing is not None:
            jobs.append(existing)
            continue

        show_title = show_title_for(ep) or "Unknown"
        dest_path = compute_dest_path(
            media_type="episode", title=show_title, year=None,
            season=ep.parent_index, episode=ep.index,
            ext=_ext_from_rating_key(ep.rating_key),
            target_library=library,
        )
        job = DownloadJob(
            id=uuid.uuid4().hex,
            batch_id=batch.id,
            server_id=ep.server_id,
            rating_key=ep.rating_key,
            media_type="episode",
            unification_id=unification_id or None,
            title=ep.title or show_title,
            season=ep.parent_index,
            episode=ep.index,
            dest_path=dest_path,
            state="queued",
            bytes_total=None,
            bytes_done=0,
            attempts=0,
            created_at=now_ms(),
            updated_at=now_ms(),
        )
        db.add(job)
        jobs.append(job)
        new_job_count += 1

    # total_jobs counts only jobs actually linked to THIS batch — a reused
    # (deduped) job may still point at an earlier batch_id (mirrors the
    # series_all block above).
    batch.total_jobs = new_job_count

    async def _commit() -> None:
        await db.commit()

    await run_with_retry(_commit, op=op)
    logger.info(
        "Download enqueued: batch=%s scope=%s title=%r jobs=%d (new=%d)",
        batch.id, scope, batch.title, len(jobs), new_job_count,
    )
    return EnqueueResult(jobs=jobs, batch_id=batch.id, error=None)


async def _load_show_row(
    db: AsyncSession, server_id: str, series_rating_key: str,
) -> Optional[Media]:
    """`Media(server_id, rating_key=series_rating_key, type='show')` or `None`
    (caller then falls back to an episode's own `grandparent_title`). Also the
    source of the SERIES-level genres fed to `resolve_series_target_library`."""
    return (await db.execute(
        select(Media)
        .where(
            Media.server_id == server_id,
            Media.rating_key == series_rating_key,
            Media.type == "show",
        )
        .limit(1)
    )).scalars().first()


async def _enqueue_seasons(
    db: AsyncSession, *, media_type: str, unification_id: str,
    season_picks: Optional[list[tuple[int, str, str]]],
    target_library: Optional[str] = None,
) -> EnqueueResult:
    """`scope='seasons'` (X2): each pick is `(season, server_id,
    series_rating_key)` — its OWN source, so one operator action can pull
    season 1 from account A and season 2 from account B in a single batch."""
    if not season_picks:
        return EnqueueResult(jobs=[], batch_id=None, error="aucune sélection")

    show_title_cache: dict[tuple[str, str], Optional[str]] = {}
    show_genres: list[Optional[str]] = []
    episodes: list[Media] = []
    seen_pk: set[tuple[str, str]] = set()

    for season, srv, series_rk in season_picks:
        cache_key = (srv, series_rk)
        rows = list((await db.execute(
            select(Media).where(
                Media.type == "episode",
                Media.server_id == srv,
                Media.grandparent_rating_key == series_rk,
                Media.parent_index == season,
            )
        )).scalars().all())

        if cache_key not in show_title_cache:
            show_row = await _load_show_row(db, srv, series_rk)
            title = show_row.title if show_row is not None else None
            if show_row is not None:
                show_genres.append(show_row.genres)
            if title is None and rows:
                title = rows[0].grandparent_title
            show_title_cache[cache_key] = title

        for ep in rows:
            pk = (ep.server_id, ep.rating_key)
            if pk in seen_pk:
                continue
            seen_pk.add(pk)
            episodes.append(ep)

    if not episodes:
        return EnqueueResult(
            jobs=[], batch_id=None, error="aucun épisode pour les saisons sélectionnées",
        )

    _, first_srv, first_series_rk = season_picks[0]
    batch_title = show_title_cache.get((first_srv, first_series_rk)) or "Unknown"

    def _show_title_for(ep: Media) -> Optional[str]:
        return show_title_cache.get((ep.server_id, ep.grandparent_rating_key)) or ep.grandparent_title

    return await _persist_episode_batch(
        db, media_type=media_type, unification_id=unification_id,
        scope="seasons", batch_server_id=first_srv, batch_rating_key=first_series_rk,
        batch_title=batch_title, episodes=episodes, show_title_for=_show_title_for,
        op="enqueue_seasons",
        library=await resolve_series_target_library(
            db, target_library=target_library, unification_id=unification_id,
            show_genres=show_genres,
        ),
    )


async def _enqueue_episodes(
    db: AsyncSession, *, media_type: str, unification_id: str,
    episode_picks: Optional[list[tuple[str, str]]],
    target_library: Optional[str] = None,
) -> EnqueueResult:
    """`scope='episodes'` (X2): each pick is `(server_id,
    episode_rating_key)` — its own source. An unknown/missing episode is
    skipped (non-fatal); the scope only errors if EVERY pick resolves to
    nothing."""
    if not episode_picks:
        return EnqueueResult(jobs=[], batch_id=None, error="aucune sélection")

    show_title_cache: dict[tuple[str, str], Optional[str]] = {}
    show_genres: list[Optional[str]] = []
    episodes: list[Media] = []
    seen_pk: set[tuple[str, str]] = set()

    for srv, ep_rk in episode_picks:
        pk = (srv, ep_rk)
        if pk in seen_pk:
            continue
        ep = (await db.execute(
            select(Media)
            .where(Media.server_id == srv, Media.rating_key == ep_rk, Media.type == "episode")
            .limit(1)
        )).scalars().first()
        if ep is None:
            continue  # unknown episode -> skip non-fatal
        seen_pk.add(pk)
        episodes.append(ep)

        show_key = (ep.server_id, ep.grandparent_rating_key)
        if show_key not in show_title_cache and ep.grandparent_rating_key:
            show_row = await _load_show_row(db, ep.server_id, ep.grandparent_rating_key)
            if show_row is not None:
                show_genres.append(show_row.genres)
                show_title_cache[show_key] = show_row.title
            else:
                show_title_cache[show_key] = ep.grandparent_title

    if not episodes:
        return EnqueueResult(jobs=[], batch_id=None, error="aucun épisode disponible")

    first_srv, first_ep_rk = episode_picks[0]

    def _show_title_for(ep: Media) -> Optional[str]:
        return show_title_cache.get((ep.server_id, ep.grandparent_rating_key)) or ep.grandparent_title

    batch_title = _show_title_for(episodes[0]) or "Unknown"

    return await _persist_episode_batch(
        db, media_type=media_type, unification_id=unification_id,
        scope="episodes", batch_server_id=first_srv, batch_rating_key=first_ep_rk,
        batch_title=batch_title, episodes=episodes, show_title_for=_show_title_for,
        op="enqueue_episodes",
        library=await resolve_series_target_library(
            db, target_library=target_library, unification_id=unification_id,
            show_genres=show_genres,
        ),
    )


# --- Read / mutate (request-path, spec §5.5) ---------------------------------

async def list_jobs(
    db: AsyncSession, *, states: Optional[list[str]] = None,
    limit: int = 200, offset: int = 0,
) -> tuple[list[DownloadJob], int]:
    base_filter = DownloadJob.state.in_(states) if states else None

    count_query = select(func.count()).select_from(DownloadJob)
    query = select(DownloadJob)
    if base_filter is not None:
        count_query = count_query.where(base_filter)
        query = query.where(base_filter)

    total = (await db.execute(count_query)).scalar() or 0
    query = query.order_by(DownloadJob.created_at.desc()).limit(limit).offset(offset)
    jobs = list((await db.execute(query)).scalars().all())
    return jobs, total


async def get_job(db: AsyncSession, job_id: str) -> Optional[DownloadJob]:
    return await db.get(DownloadJob, job_id)


async def cancel_job(db: AsyncSession, job_id: str) -> Optional[DownloadJob]:
    """`queued`/`running` -> `canceled` (immediate write; a running transfer
    discovers it cooperatively via `cancel_check` and leaves its `.part`).
    Terminal states -> no-op. Conditional `UPDATE ... WHERE id AND state IN
    (...)` — cross-process safe (see download_worker §6.2)."""
    job = await db.get(DownloadJob, job_id)
    if job is None:
        return None

    async def _do() -> int:
        result = await db.execute(
            update(DownloadJob)
            .where(DownloadJob.id == job_id, DownloadJob.state.in_(NON_TERMINAL_STATES))
            .values(state="canceled", updated_at=now_ms(), finished_at=now_ms())
        )
        await db.commit()
        return result.rowcount

    rowcount = await run_with_retry(_do, op="cancel_job")
    await db.refresh(job)
    if rowcount:
        logger.info("Download job canceled: id=%s title=%r", job.id, job.title)
    return job


async def retry_job(db: AsyncSession, job_id: str) -> Optional[DownloadJob]:
    """`failed`/`canceled` -> `queued`, resetting `error`/`attempts` (a manual
    retry asks for a full new cycle — attempts is NOT carried over). The
    `.part` file (if any) is left untouched -> the worker resumes via Range.
    `queued`/`running`/`completed` -> no-op."""
    job = await db.get(DownloadJob, job_id)
    if job is None:
        return None

    async def _do() -> int:
        result = await db.execute(
            update(DownloadJob)
            .where(DownloadJob.id == job_id, DownloadJob.state.in_(("failed", "canceled")))
            .values(state="queued", error=None, attempts=0, updated_at=now_ms(), finished_at=None)
        )
        await db.commit()
        return result.rowcount

    rowcount = await run_with_retry(_do, op="retry_job")
    await db.refresh(job)
    if rowcount:
        logger.info("Download job retried: id=%s title=%r", job.id, job.title)
    return job


async def clear_finished(db: AsyncSession) -> int:
    """DELETE every terminal (`completed`/`failed`/`canceled`) job. Returns
    the number deleted. Orphaned `download_batch` rows are left in place
    (harmless — no hard FK, no read path depends on them being pruned)."""
    async def _do() -> int:
        result = await db.execute(
            delete(DownloadJob).where(DownloadJob.state.in_(TERMINAL_STATES))
        )
        await db.commit()
        return result.rowcount

    deleted = await run_with_retry(_do, op="clear_finished")
    if deleted:
        logger.info("Download queue cleared: %d finished job(s) removed", deleted)
    return deleted


# --- Serialization (spec §4/§6.4) --------------------------------------------

def compute_percent(job: DownloadJob) -> Optional[float]:
    if not job.bytes_total:
        return None
    return round((job.bytes_done or 0) / job.bytes_total * 100, 1)


def compute_speed_bps(job: DownloadJob) -> Optional[float]:
    """Average bytes/sec since the job started running. No speed column is
    persisted — this is a point-in-time derivation from `bytes_done` /
    `(updated_at - started_at)`, recomputed on every read."""
    if job.state != "running" or not job.started_at:
        return None
    elapsed_s = max(1, (job.updated_at - job.started_at) / 1000)
    return (job.bytes_done or 0) / elapsed_s


def to_download_response(job: DownloadJob) -> DownloadJobResponse:
    """The single builder that maps a `DownloadJob` ORM row to the wire
    schema — deliberately NOT `from_attributes`/`model_validate` (see
    `DownloadJobResponse`'s docstring): `bytesDownloaded`/`retries` read
    differently-named columns and `percent`/`speedBps` are computed."""
    return DownloadJobResponse(
        job_id=job.id,
        batch_id=job.batch_id,
        type=job.media_type,
        unification_id=job.unification_id,
        title=job.title,
        season=job.season,
        episode=job.episode,
        server_id=job.server_id,
        rating_key=job.rating_key,
        state=job.state,
        bytes_downloaded=job.bytes_done or 0,
        bytes_total=job.bytes_total,
        percent=compute_percent(job),
        speed_bps=compute_speed_bps(job),
        dest_path=job.dest_path,
        error=job.error,
        retries=job.attempts or 0,
        created_at=job.created_at,
        updated_at=job.updated_at,
        started_at=job.started_at,
        finished_at=job.finished_at,
    )
