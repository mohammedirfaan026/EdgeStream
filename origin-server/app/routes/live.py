"""
live.py — Admin, public, and internal MediaMTX endpoints for live streaming.

Endpoints:
  Admin (unauthenticated in this prototype; do not expose publicly without access control):
    POST /admin/live/start             — Start a live broadcast session
    POST /admin/live/end               — End the active live broadcast session
    POST /admin/live/{session_id}/fail — Mark a starting/live session failed
    GET  /admin/live/status            — Get current/latest live session status

  Public (no-cache, never returns publisher credentials):
    GET  /live/current                 — Current live broadcast metadata & WHEP URL
    GET  /config/client                — Centralized browser endpoint configuration

  Internal (private to edge/MediaMTX; blocked by Nginx):
    POST /internal/mediamtx/auth       — MediaMTX authMethod: http webhook
    POST /internal/mediamtx/hook       — Optional MediaMTX ready/not_ready hook
"""
from typing import Optional

from fastapi import APIRouter, Body, Header, HTTPException, Query
from fastapi.responses import FileResponse, JSONResponse

from app import config
from app.models.schemas import (
    AdminLiveStartResponse,
    AdminLiveStatusResponse,
    LiveStartRequest,
    MediaMtxAuthRequest,
    MediaMtxHookRequest,
    PublicLiveCurrentResponse,
)
from app.services import live_service

router = APIRouter(tags=["live"])

NO_CACHE_HEADERS = {
    "Cache-Control": "no-store, no-cache, must-revalidate",
    "Pragma": "no-cache",
}


def _no_cache_json(model_obj, status_code: int = 200) -> JSONResponse:
    return JSONResponse(
        content=model_obj.model_dump(),
        status_code=status_code,
        headers=NO_CACHE_HEADERS,
    )


def _check_internal_token(x_internal_token: Optional[str]) -> None:
    if config.MEDIAMTX_INTERNAL_TOKEN:
        if x_internal_token != config.MEDIAMTX_INTERNAL_TOKEN:
            raise HTTPException(status_code=403, detail="Forbidden.")


# ─── Admin live endpoints ─────────────────────────────────────────────────────

@router.post("/admin/live/start", response_model=AdminLiveStartResponse, status_code=201)
def start_live_broadcast(payload: LiveStartRequest):
    """Create a new live session and return admin publish configuration."""
    try:
        result = live_service.start_session(
            title=payload.title,
            description=payload.description,
        )
    except live_service.LiveConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    except live_service.LiveValidationError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return _no_cache_json(result, status_code=201)


@router.post("/admin/live/end", response_model=AdminLiveStatusResponse)
def end_live_broadcast(session_id: Optional[str] = Query(default=None)):
    """Disconnect active MediaMTX publisher/readers and mark session ended."""
    try:
        result = live_service.end_session(session_id=session_id)
    except live_service.LiveNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    return _no_cache_json(result)


@router.post("/admin/live/{session_id}/fail", response_model=AdminLiveStatusResponse)
def fail_live_broadcast(
    session_id: str,
    reason: Optional[str] = Body(default=None, embed=True),
):
    """Mark a starting/live session failed (e.g., browser camera or ICE setup failure)."""
    try:
        result = live_service.fail_session(
            session_id=session_id,
            reason=reason or "Broadcast failed to start.",
        )
    except live_service.LiveNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    return _no_cache_json(result)


@router.get("/admin/live/status", response_model=AdminLiveStatusResponse)
def get_admin_live_status():
    """Return reconciled live session state for the admin UI."""
    result = live_service.get_admin_status()
    return _no_cache_json(result)


# ─── Public live & client config endpoints ────────────────────────────────────

@router.get("/live/current", response_model=PublicLiveCurrentResponse)
def get_current_live_broadcast(session_id: Optional[str] = Query(default=None)):
    """
    Public, non-cached endpoint returning active live broadcast display metadata
    and viewer WHEP configuration. Never returns publisher credentials.
    """
    result = live_service.get_public_current(session_id=session_id)
    return _no_cache_json(result)


@router.get("/config/client")
def get_client_config():
    """Centralized non-secret client configuration for viewer and admin UIs."""
    return JSONResponse(
        content={
            "webrtc_signaling_prefix": config.WEBRTC_SIGNALING_PREFIX,
            "ai_server_url": config.AI_SERVER_URL,
            "stun_urls": config.STUN_URLS,
        },
        headers=NO_CACHE_HEADERS,
    )


@router.get("/live/webrtc-client.js", include_in_schema=False)
def get_live_webrtc_client():
    """Serve the publisher client through the uncached live route on Edge."""
    return FileResponse(
        config.STATIC_DIR / "viewer" / "js" / "webrtc_client.js",
        media_type="application/javascript",
        headers=NO_CACHE_HEADERS,
    )


# ─── Private MediaMTX endpoints ───────────────────────────────────────────────

@router.post("/internal/mediamtx/auth", include_in_schema=False)
def mediamtx_auth(
    payload: MediaMtxAuthRequest,
    x_internal_token: Optional[str] = Header(default=None),
):
    """Private MediaMTX authMethod: http webhook."""
    _check_internal_token(x_internal_token)
    if not live_service.authenticate_mediamtx(payload):
        raise HTTPException(status_code=401, detail="Unauthorized stream action.")
    return {"ok": True}


@router.post("/internal/mediamtx/hook", include_in_schema=False)
def mediamtx_hook(
    payload: MediaMtxHookRequest,
    x_internal_token: Optional[str] = Header(default=None),
):
    """Private MediaMTX lifecycle hook for ready/not_ready stream events."""
    _check_internal_token(x_internal_token)
    try:
        session = live_service.handle_mediamtx_hook(payload.event, payload.path)
    except live_service.LiveValidationError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except live_service.LiveNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    return {"ok": True, "session": session.model_dump() if session else None}
