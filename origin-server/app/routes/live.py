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
from urllib.parse import urlparse

import httpx
from fastapi import APIRouter, Body, Header, HTTPException, Query, Request
from fastapi.responses import FileResponse, JSONResponse, Response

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
            "live_transport": config.LIVE_TRANSPORT,
            "ai_server_url": config.AI_SERVER_URL,
            "edge_url": config.EDGE_URL,
            "stun_urls": config.STUN_URLS,
        },
        headers=NO_CACHE_HEADERS,
    )


_PROXY_REQ_HEADERS = (
    "authorization",
    "content-type",
    "if-match",
    "accept",
    "range",
    "origin",
    "access-control-request-method",
    "access-control-request-headers",
)
_PROXY_RESP_HEADERS = (
    "content-type",
    "etag",
    "link",
    "accept-ranges",
    "content-range",
)


def _resolve_edge_proxy_base(prefix: str) -> Optional[str]:
    """Return upstream base URL for /webrtc or /live-hls fallback proxying."""
    if config.EDGE_URL:
        return f"{config.EDGE_URL.rstrip('/')}/{prefix}"
    parsed = urlparse(config.MEDIAMTX_API_URL)
    if parsed.hostname in {"127.0.0.1", "localhost"}:
        port = 8889 if prefix == "webrtc" else 8888
        return f"http://{parsed.hostname}:{port}"
    return None


def _rewrite_proxy_location(location: str, prefix: str) -> str:
    """Keep WHIP/WHEP Location headers relative to the proxy prefix."""
    edge_base = config.EDGE_URL.rstrip("/")
    prefix_slash = f"/{prefix}/"
    if edge_base and location.startswith(f"{edge_base}{prefix_slash}"):
        return location[len(edge_base):]
    if location.startswith("/") and not location.startswith(prefix_slash):
        return f"/{prefix}{location}"
    return location


async def _proxy_edge_request(request: Request, prefix: str, subpath: str) -> Response:
    """Forward WebRTC signaling or live HLS requests to the configured Edge/MediaMTX."""
    base = _resolve_edge_proxy_base(prefix)
    if not base:
        return JSONResponse(
            content={"detail": "Edge media server URL is not configured."},
            status_code=502,
            headers=NO_CACHE_HEADERS,
        )

    clean_sub = subpath.lstrip("/")
    target_url = f"{base}/{clean_sub}" if clean_sub else base
    if request.url.query:
        target_url = f"{target_url}?{request.url.query}"

    fwd_headers = {
        k: v for k, v in request.headers.items() if k.lower() in _PROXY_REQ_HEADERS
    }
    body = await request.body()

    try:
        async with httpx.AsyncClient(timeout=15.0, follow_redirects=False) as client:
            upstream = await client.request(
                method=request.method,
                url=target_url,
                headers=fwd_headers,
                content=body,
            )
    except httpx.HTTPError:
        return JSONResponse(
            content={"detail": "Edge media server is unreachable."},
            status_code=502,
            headers=NO_CACHE_HEADERS,
        )

    resp_headers = dict(NO_CACHE_HEADERS)
    for name in _PROXY_RESP_HEADERS:
        val = upstream.headers.get(name)
        if val is not None:
            resp_headers[name] = val
    location = upstream.headers.get("location")
    if location:
        resp_headers["location"] = _rewrite_proxy_location(location, prefix)

    return Response(
        content=upstream.content,
        status_code=upstream.status_code,
        headers=resp_headers,
    )


@router.api_route(
    "/webrtc/{subpath:path}",
    methods=["OPTIONS", "GET", "HEAD", "POST", "PATCH", "DELETE"],
    include_in_schema=False,
)
async def proxy_webrtc_signaling(subpath: str, request: Request):
    """Fallback proxy so WHIP/WHEP works even when opened on Origin directly."""
    return await _proxy_edge_request(request, "webrtc", subpath)


@router.api_route(
    "/live-hls/{subpath:path}",
    methods=["OPTIONS", "GET", "HEAD"],
    include_in_schema=False,
)
async def proxy_live_hls(subpath: str, request: Request):
    """Fallback proxy so live HLS fallback works even when opened on Origin directly."""
    return await _proxy_edge_request(request, "live-hls", subpath)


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
