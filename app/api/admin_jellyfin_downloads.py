"""Admin web UI — Jellyfin download source & server management.

Mounted at ``/admin/jellyfin-downloads`` (Basic Auth at mount time in
``main.py``, CSRF-protected by ``AdminCsrfMiddleware``).
Used by ``/admin/unified-downloads`` for:
  - Lazy-loading Jellyfin movie/show versions & episode pickers
  - Enqueuing Jellyfin downloads onto the shared ``#downloads-queue``
  - Adding/removing Jellyfin servers and triggering catalogue syncs.
"""
from __future__ import annotations

import logging
from pathlib import Path
from typing import Optional

from fastapi import APIRouter, Depends, Form, HTTPException, Query, Request, status
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.admin_downloads import _queue_context
from app.db.database import async_session_factory, get_db
from app.services import jellyfin_catalog_service, jellyfin_download_service, jellyfin_sync_service
from app.services.jellyfin_api_service import JellyfinApiError
from app.utils.tasks import create_background_task

logger = logging.getLogger("plexhub.api.admin_jellyfin_downloads")

router = APIRouter(prefix="/admin/jellyfin-downloads", tags=["admin-jellyfin-downloads"])

_TEMPLATES_DIR = Path(__file__).resolve().parent.parent / "templates"
templates = Jinja2Templates(directory=str(_TEMPLATES_DIR))

_GIB = 1024**3
_MIB = 1024**2


def _fmt_size(size_bytes: Optional[int]) -> str:
    if size_bytes is None:
        return "—"
    if size_bytes >= _GIB:
        return f"{size_bytes / _GIB:.1f} Go"
    return f"{size_bytes / _MIB:.1f} Mo"


def _source_to_dict(source: "jellyfin_catalog_service.JellyfinSource") -> dict:
    return {
        "server_id": source.server_id,
        "rating_key": source.rating_key,
        "server_name": source.server_name,
        "resolution": source.resolution,
        "height": source.height,
        "size_bytes": source.size_bytes,
        "size_h": _fmt_size(source.size_bytes),
        "video_codec": source.video_codec,
        "audio_codec": source.audio_codec,
        "container": source.container,
        "source_name": source.source_name,
        "audio_langs": source.audio_langs,
        "sub_langs": source.sub_langs,
    }


def _parse_two_part(raw: Optional[str]) -> tuple[Optional[str], Optional[str]]:
    if not raw or "|" not in raw:
        return None, None
    srv, rk = raw.split("|", 1)
    srv, rk = srv.strip(), rk.strip()
    return (srv, rk) if (srv and rk) else (None, None)


def _parse_season_picks(raw_list: list[str]) -> list[tuple]:
    out: list[tuple] = []
    for raw in raw_list:
        if not raw:
            continue
        parts = raw.split("|")
        if len(parts) not in (3, 4):
            continue
        s_str, srv, rk = parts[0].strip(), parts[1].strip(), parts[2].strip()
        if not s_str.isdigit() or not srv or not rk:
            continue
        profile_id = parts[3].strip() if len(parts) == 4 and parts[3].strip() else None
        out.append((int(s_str), srv, rk, profile_id))
    return out


def _parse_episode_picks(raw_list: list[str]) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    for raw in raw_list:
        srv, rk = _parse_two_part(raw)
        if srv and rk:
            out.append((srv, rk))
    return out


# ── Server management & sync (declared before {unification_id:path} routes) ──


@router.get("/sync-status", response_class=HTMLResponse)
async def admin_jellyfin_sync_status(
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    sync_status = await jellyfin_catalog_service.get_sync_status(db)
    return templates.TemplateResponse(
        request, "admin/_jellyfin_sync_status.html", {"jellyfin_sync_status": sync_status},
    )


@router.post("/sync", response_class=HTMLResponse)
async def admin_jellyfin_sync_trigger(
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    current = await jellyfin_catalog_service.get_sync_status(db)
    if current["state"] != "running":
        create_background_task(
            jellyfin_sync_service.run_full_sync(async_session_factory),
            name="jellyfin_catalogue_sync",
        )
    sync_status = {"state": "running", "started_at": current["started_at"], "finished_at": current["finished_at"], "error": None}
    return templates.TemplateResponse(
        request, "admin/_jellyfin_sync_status.html", {"jellyfin_sync_status": sync_status},
    )


@router.get("/servers", response_class=HTMLResponse)
async def admin_jellyfin_servers_panel(
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    servers = await jellyfin_catalog_service.list_servers(db)
    return templates.TemplateResponse(
        request, "admin/_jellyfin_servers_panel.html",
        {"jellyfin_servers": servers, "jf_error": None, "jf_notice": None},
    )


@router.post("/servers", response_class=HTMLResponse)
async def admin_jellyfin_servers_add(
    request: Request,
    name: Optional[str] = Form(None),
    base_url: str = Form(...),
    username: str = Form(...),
    password: str = Form(...),
    db: AsyncSession = Depends(get_db),
):
    jf_error: Optional[str] = None
    jf_notice: Optional[str] = None
    try:
        srv = await jellyfin_sync_service.add_server(
            db, name=name, base_url=base_url, username=username, password=password,
        )
        jf_notice = f"Serveur « {srv.name} » ajouté et authentifié. Lance une synchronisation pour indexer son catalogue."
    except JellyfinApiError as exc:
        jf_error = str(exc)
    except Exception:
        logger.warning("Unexpected error adding Jellyfin server", exc_info=True)
        jf_error = "Erreur inattendue lors de la connexion au serveur Jellyfin."

    servers = await jellyfin_catalog_service.list_servers(db)
    return templates.TemplateResponse(
        request, "admin/_jellyfin_servers_panel.html",
        {"jellyfin_servers": servers, "jf_error": jf_error, "jf_notice": jf_notice},
    )


@router.post("/servers/{server_id}/delete", response_class=HTMLResponse)
async def admin_jellyfin_servers_delete(
    request: Request,
    server_id: str,
    db: AsyncSession = Depends(get_db),
):
    deleted = await jellyfin_sync_service.delete_server(db, server_id)
    jf_notice = "Serveur Jellyfin supprimé." if deleted else None
    jf_error = None if deleted else "Serveur introuvable."
    servers = await jellyfin_catalog_service.list_servers(db)
    return templates.TemplateResponse(
        request, "admin/_jellyfin_servers_panel.html",
        {"jellyfin_servers": servers, "jf_error": jf_error, "jf_notice": jf_notice},
    )


# ── Enqueue & lazy version/episode pickers ───────────────────────────────────


@router.post("", response_class=HTMLResponse)
@router.post("/", response_class=HTMLResponse)
async def admin_jellyfin_downloads_enqueue(
    request: Request,
    type: str = Form("movie"),
    unification_id: str = Form(...),
    scope: str = Form("movie"),
    source: Optional[str] = Form(None),
    season_pick: list[str] = Form(default=[]),
    episode_pick: list[str] = Form(default=[]),
    target_library: Optional[str] = Form(None),
    db: AsyncSession = Depends(get_db),
):
    srv_id, rk = _parse_two_part(source)
    result = await jellyfin_download_service.enqueue_jellyfin_selection(
        db,
        media_type=type if type in ("movie", "show") else "movie",
        unification_id=unification_id,
        scope=scope,
        server_id=srv_id,
        rating_key=rk,
        season_picks=_parse_season_picks(season_pick),
        episode_picks=_parse_episode_picks(episode_pick),
        target_library=target_library or None,
    )
    return templates.TemplateResponse(
        request, "admin/_downloads_queue.html",
        await _queue_context(db, enqueue_error=result.error),
    )


async def _render_versions(
    request: Request,
    db: AsyncSession,
    media_type: str,
    unification_id: str,
    *,
    episodes_sync_attempted: bool = False,
) -> HTMLResponse:
    """Read-only rendering of the versions fragment (shared by the GET and the
    POST lazy-episode-sync handlers)."""
    if media_type not in ("movie", "show"):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="type inconnu")
    group = await jellyfin_catalog_service.get_group(db, media_type, unification_id)
    if group is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="titre introuvable")

    sources = [_source_to_dict(s) for s in group.sources]
    seasons = []
    episodes_missing = False
    if media_type == "show":
        raw_seasons = await jellyfin_catalog_service.list_seasons_with_sources(db, unification_id)
        for s in raw_seasons:
            seasons.append({
                "season": s.season,
                "sources": [{**src, "size_h": _fmt_size(src.get("size_bytes"))} for src in s.sources],
            })
        episodes_missing = await jellyfin_catalog_service.show_episodes_missing(db, unification_id)

    return templates.TemplateResponse(
        request,
        "admin/_jellyfin_downloads_versions.html",
        {
            "type": media_type,
            "unification_id": unification_id,
            "title": group.title,
            "year": group.year,
            "sources": sources,
            "seasons": seasons,
            "episodes_missing": episodes_missing,
            "episodes_sync_attempted": episodes_sync_attempted,
        },
    )


@router.get("/{media_type}/{unification_id:path}/versions", response_class=HTMLResponse)
async def admin_jellyfin_downloads_versions(
    request: Request,
    media_type: str,
    unification_id: str,
    db: AsyncSession = Depends(get_db),
):
    """Read-only: never touches the network nor writes the DB. Missing
    episodes are fetched by the POST below (auto-fired by the fragment)."""
    return await _render_versions(request, db, media_type, unification_id)


@router.post("/{unification_id:path}/sync-episodes", response_class=HTMLResponse)
async def admin_jellyfin_downloads_sync_episodes(
    request: Request,
    unification_id: str,
    db: AsyncSession = Depends(get_db),
):
    """Explicit write path for the lazy per-show episode sync (CSRF-checked
    POST). Bounded by `ensure_show_episodes_synced` (single-flight per show,
    cooldown after an empty/failed attempt, network timeout), then re-renders
    the versions fragment."""
    await jellyfin_sync_service.ensure_show_episodes_synced(db, unification_id)
    return await _render_versions(
        request, db, "show", unification_id, episodes_sync_attempted=True,
    )


@router.get("/{unification_id:path}/episodes", response_class=HTMLResponse)
async def admin_jellyfin_downloads_episodes(
    request: Request,
    unification_id: str,
    season: int = Query(..., ge=0),
    db: AsyncSession = Depends(get_db),
):
    raw_eps = await jellyfin_catalog_service.list_episodes_with_sources(db, unification_id, season)
    episodes = [
        {
            "season": ep.season,
            "episode": ep.episode,
            "title": ep.title,
            "sources": [{**src, "size_h": _fmt_size(src.get("size_bytes"))} for src in ep.sources],
        }
        for ep in raw_eps
    ]
    return templates.TemplateResponse(
        request,
        "admin/_jellyfin_downloads_episodes.html",
        {"unification_id": unification_id, "season": season, "episodes": episodes},
    )
