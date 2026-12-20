"""Aggregate v1 API router."""

from fastapi import APIRouter

from app.api.v1 import (
    admin_evals,
    asr,
    assets,
    audit,
    auth,
    canvas_elements,
    canvases,
    events,
    folders,
    health,
    library,
    mcp_connectors,
    nodes,
    notifications,
    permissions,
    runs,
    settings,
    sfx,
    shares,
    styles,
    teams,
    timeline,
    voice_clones,
)

api_router = APIRouter(prefix="/api/v1")
api_router.include_router(health.router)
api_router.include_router(auth.router)
api_router.include_router(settings.router)
api_router.include_router(mcp_connectors.router)
api_router.include_router(teams.router)
api_router.include_router(permissions.router)
api_router.include_router(notifications.router)
api_router.include_router(folders.router)
api_router.include_router(assets.router)
api_router.include_router(library.router)
api_router.include_router(styles.router)
api_router.include_router(canvases.router)
api_router.include_router(canvas_elements.router)
api_router.include_router(shares.router)
api_router.include_router(events.router)
api_router.include_router(runs.router)
api_router.include_router(nodes.router)
api_router.include_router(asr.router)
api_router.include_router(audit.router)
api_router.include_router(admin_evals.router)
api_router.include_router(sfx.router)
api_router.include_router(timeline.router)
api_router.include_router(voice_clones.router)
