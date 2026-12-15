"""
live_service.py — Ephemeral live broadcast session management and MediaMTX sync.

Responsibilities:
  - Create and validate single-active live_sessions rows in SQLite.
  - Generate server-assigned stream paths and secret publish tokens.
  - Generate WebRTC STUN/TURN ICE server configurations (including Coturn REST
    HMAC credentials when TURN_SHARED_SECRET is set).
  - Authenticate MediaMTX publish/read requests via private internal webhook.
  - Reconcile session status against MediaMTX's private v3 Control API and
    disconnect publishers when a session ends or fails.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import logging
import re
import secrets
import sqlite3
import time
import uuid
from datetime import datetime, timezone
from typing import Optional
from urllib.parse import parse_qs

import httpx

from app import config
from app.database import get_connection
from app.models.schemas import (
    AdminLiveStartResponse,
    AdminLiveStatusResponse,
    IceServerConfig,
    LiveSessionPublic,
    MediaMtxAuthRequest,
    PublicLiveCurrentResponse,
)

logger = logging.getLogger(__name__)

# Server-issued stream paths follow live-<uuid>; arbitrary paths are rejected.
STREAM_PATH_RE = re.compile(r"^live-[a-f0-9-]{8,64}$")
ACTIVE_STATUSES = ("starting", "live")
VALID_STATUSES = ("starting", "live", "ended", "failed")


class LiveSessionError(Exception):
    """Base error for live session operations."""


class LiveConflictError(LiveSessionError):
    """Raised when attempting to start a second active live session."""


class LiveNotFoundError(LiveSessionError):
    """Raised when a requested live session does not exist."""


class LiveValidationError(LiveSessionError):
    """Raised when a stream path or state transition is invalid."""


def validate_stream_path(stream_path: str) -> bool:
    """Return True only for server-issued live stream path identifiers."""
    return bool(STREAM_PATH_RE.match(stream_path or ""))


def make_stream_path(session_id: str) -> str:
    """Build a deterministic, collision-free MediaMTX path for a session UUID."""
    stream_path = f"live-{session_id}"
    if not validate_stream_path(stream_path):
        raise LiveValidationError("Generated stream path failed validation.")
    return stream_path


def build_whip_url(stream_path: str) -> str:
    """Return the same-origin WHIP signaling URL proxied through Nginx."""
    return f"{config.WEBRTC_SIGNALING_PREFIX}/{stream_path}/whip"


def build_whep_url(stream_path: str) -> str:
    """Return the same-origin WHEP signaling URL proxied through Nginx."""
    return f"{config.WEBRTC_SIGNALING_PREFIX}/{stream_path}/whep"


def build_ice_servers(role: str = "viewer") -> list[IceServerConfig]:
    """
    Build WebRTC ICE server entries for browser RTCPeerConnection.
    Uses Coturn ephemeral HMAC-SHA1 REST credentials when TURN_SHARED_SECRET
    is configured, or falls back to static TURN_USERNAME/TURN_PASSWORD.
    """
    servers: list[IceServerConfig] = []
    if config.STUN_URLS:
        servers.append(IceServerConfig(urls=list(config.STUN_URLS)))

    if config.TURN_HOST:
        turn_urls = [
            f"turn:{config.TURN_HOST}:{config.TURN_PORT}?transport=udp",
            f"turn:{config.TURN_HOST}:{config.TURN_PORT}?transport=tcp",
        ]
        if config.TURN_ENABLE_TLS:
            turn_urls.append(f"turns:{config.TURN_HOST}:{config.TURN_TLS_PORT}?transport=tcp")

        username: Optional[str] = None
        credential: Optional[str] = None
        if config.TURN_SHARED_SECRET:
            expiry = int(time.time()) + config.TURN_CREDENTIAL_TTL_S
            username = f"{expiry}:{role}"
            mac = hmac.new(
                config.TURN_SHARED_SECRET.encode("utf-8"),
                username.encode("utf-8"),
                hashlib.sha1,
            ).digest()
            credential = base64.b64encode(mac).decode("ascii")
        elif config.TURN_USERNAME and config.TURN_PASSWORD:
            username = config.TURN_USERNAME
            credential = config.TURN_PASSWORD

        servers.append(
            IceServerConfig(urls=turn_urls, username=username, credential=credential)
        )

    return servers


class MediaMtxClient:
    """HTTP client for MediaMTX's private v3 Control API."""

    def __init__(self, base_url: Optional[str] = None, timeout: float = 3.0) -> None:
        self.base_url = (base_url or config.MEDIAMTX_API_URL).rstrip("/")
        self.timeout = timeout

    def get_path_state(self, stream_path: str) -> Optional[dict]:
        """Return MediaMTX path details, or None if the path does not exist."""
        with httpx.Client(base_url=self.base_url, timeout=self.timeout) as client:
            resp = client.get(f"/v3/paths/get/{stream_path}")
            if resp.status_code == 404:
                return None
            resp.raise_for_status()
            return resp.json()

    def list_webrtc_sessions(self) -> list[dict]:
        """Return active WebRTC sessions from MediaMTX."""
        with httpx.Client(base_url=self.base_url, timeout=self.timeout) as client:
            resp = client.get("/v3/webrtcsessions/list")
            if resp.status_code == 404:
                return []
            resp.raise_for_status()
            payload = resp.json()
            return payload.get("items") or []

    def is_publisher_active(self, stream_path: str) -> tuple[bool, bool]:
        """
        Query MediaMTX for publisher readiness.
        Returns (mediamtx_reachable, publisher_connected).
        """
        try:
            path_state = self.get_path_state(stream_path)
            if path_state is not None and path_state.get("ready") is True:
                return True, True

            sessions = self.list_webrtc_sessions()
            for item in sessions:
                if item.get("path") == stream_path and item.get("state") == "publish":
                    if item.get("peerConnectionEstablished") is True:
                        return True, True
            return True, False
        except httpx.HTTPError as exc:
            logger.debug("MediaMTX API unreachable while checking %s: %s", stream_path, exc)
            return False, False

    def kick_path_sessions(self, stream_path: str) -> None:
        """Terminate publisher and reader WebRTC sessions for a stream path."""
        try:
            with httpx.Client(base_url=self.base_url, timeout=self.timeout) as client:
                resp = client.get("/v3/webrtcsessions/list")
                if resp.status_code == 200:
                    items = resp.json().get("items") or []
                    # Kick publishers first, then readers.
                    ordered = sorted(
                        (i for i in items if i.get("path") == stream_path),
                        key=lambda i: 0 if i.get("state") == "publish" else 1,
                    )
                    for item in ordered:
                        session_id = item.get("id")
                        if session_id:
                            client.post(f"/v3/webrtcsessions/kick/{session_id}")
        except httpx.HTTPError as exc:
            logger.warning("Failed to kick MediaMTX sessions for %s: %s", stream_path, exc)


_default_mediamtx_client = MediaMtxClient()


def get_mediamtx_client() -> MediaMtxClient:
    """Return the active MediaMTX control API client (patchable in tests)."""
    return _default_mediamtx_client


def _parse_sqlite_utc(ts: Optional[str]) -> Optional[datetime]:
    if not ts:
        return None
    try:
        dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except ValueError:
        return None


def _row_to_public(row: sqlite3.Row) -> LiveSessionPublic:
    is_active = row["status"] in ACTIVE_STATUSES
    return LiveSessionPublic(
        session_id=row["session_id"],
        title=row["title"],
        description=row["description"] or "",
        stream_path=row["stream_path"],
        status=row["status"],
        created_at=row["created_at"],
        started_at=row["started_at"],
        ended_at=row["ended_at"],
        error_msg=row["error_msg"],
        whep_url=build_whep_url(row["stream_path"]) if is_active else None,
    )


def _fetch_active_row(conn: sqlite3.Connection) -> Optional[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM live_sessions WHERE status IN ('starting', 'live') LIMIT 1"
    ).fetchone()


def reconcile_active_session(
    client: Optional[MediaMtxClient] = None,
) -> Optional[sqlite3.Row]:
    """
    Synchronize any active ('starting' or 'live') DB session with MediaMTX.
    - 'starting' + MediaMTX ready -> 'live'
    - 'starting' + exceeded LIVE_START_TIMEOUT_S -> 'failed'
    - 'live' + MediaMTX publisher disconnected -> 'ended'
    """
    mtx = client or get_mediamtx_client()
    with get_connection() as conn:
        row = _fetch_active_row(conn)
        if row is None:
            return None

        session_id = row["session_id"]
        stream_path = row["stream_path"]
        status = row["status"]

    reachable, publisher_active = mtx.is_publisher_active(stream_path)
    now_utc = datetime.now(timezone.utc)
    created_dt = _parse_sqlite_utc(row["created_at"])
    age_s = (now_utc - created_dt).total_seconds() if created_dt else 0.0

    with get_connection() as conn:
        current = conn.execute(
            "SELECT * FROM live_sessions WHERE session_id = ?", (session_id,)
        ).fetchone()
        if current is None or current["status"] not in ACTIVE_STATUSES:
            return current

        status = current["status"]
        if reachable:
            if status == "starting":
                if publisher_active:
                    conn.execute(
                        """UPDATE live_sessions
                           SET status = 'live',
                               started_at = COALESCE(started_at, datetime('now')),
                               updated_at = datetime('now'),
                               error_msg = NULL
                           WHERE session_id = ? AND status = 'starting'""",
                        (session_id,),
                    )
                elif age_s >= config.LIVE_START_TIMEOUT_S:
                    conn.execute(
                        """UPDATE live_sessions
                           SET status = 'failed',
                               ended_at = datetime('now'),
                               updated_at = datetime('now'),
                               error_msg = ?
                           WHERE session_id = ? AND status = 'starting'""",
                        ("Publisher did not connect before startup timeout.", session_id),
                    )
            elif status == "live" and not publisher_active:
                conn.execute(
                    """UPDATE live_sessions
                       SET status = 'ended',
                           ended_at = datetime('now'),
                           updated_at = datetime('now'),
                           error_msg = COALESCE(error_msg, 'Publisher disconnected.')
                       WHERE session_id = ? AND status = 'live'""",
                    (session_id,),
                )
        elif status == "starting" and age_s >= config.LIVE_START_TIMEOUT_S:
            conn.execute(
                """UPDATE live_sessions
                   SET status = 'failed',
                       ended_at = datetime('now'),
                       updated_at = datetime('now'),
                       error_msg = ?
                   WHERE session_id = ? AND status = 'starting'""",
                ("Media server unreachable during broadcast startup.", session_id),
            )

        return conn.execute(
            "SELECT * FROM live_sessions WHERE session_id = ?", (session_id,)
        ).fetchone()


def start_session(
    title: str,
    description: str = "",
    client: Optional[MediaMtxClient] = None,
) -> AdminLiveStartResponse:
    """Create a new 'starting' live broadcast session if none is active."""
    clean_title = title.strip()
    if not clean_title:
        raise LiveValidationError("Title must not be empty.")
    clean_desc = description.strip()

    reconcile_active_session(client=client)

    session_id = str(uuid.uuid4())
    stream_path = make_stream_path(session_id)
    publish_token = secrets.token_urlsafe(32)

    try:
        with get_connection() as conn:
            existing = _fetch_active_row(conn)
            if existing is not None:
                raise LiveConflictError("A live broadcast is already active or starting.")

            conn.execute(
                """INSERT INTO live_sessions
                   (session_id, title, description, stream_path, status, publish_token)
                   VALUES (?, ?, ?, ?, 'starting', ?)""",
                (session_id, clean_title, clean_desc, stream_path, publish_token),
            )
            row = conn.execute(
                "SELECT * FROM live_sessions WHERE session_id = ?", (session_id,)
            ).fetchone()
    except sqlite3.IntegrityError as exc:
        raise LiveConflictError("A live broadcast is already active or starting.") from exc

    return AdminLiveStartResponse(
        session_id=row["session_id"],
        title=row["title"],
        description=row["description"] or "",
        stream_path=row["stream_path"],
        status=row["status"],
        created_at=row["created_at"],
        whip_url=build_whip_url(row["stream_path"]),
        whep_url=build_whep_url(row["stream_path"]),
        publish_token=row["publish_token"],
        ice_servers=build_ice_servers("publisher"),
        start_timeout_s=config.LIVE_START_TIMEOUT_S,
    )


def end_session(
    session_id: Optional[str] = None,
    client: Optional[MediaMtxClient] = None,
) -> AdminLiveStatusResponse:
    """Close any active publisher on MediaMTX and mark the live session ended."""
    mtx = client or get_mediamtx_client()

    with get_connection() as conn:
        if session_id:
            row = conn.execute(
                "SELECT * FROM live_sessions WHERE session_id = ?", (session_id,)
            ).fetchone()
            if row is None:
                raise LiveNotFoundError("Live session not found.")
        else:
            row = _fetch_active_row(conn)
            if row is None:
                return AdminLiveStatusResponse(active=False, status="none", session=None)

    stream_path = row["stream_path"]
    if row["status"] in ACTIVE_STATUSES:
        mtx.kick_path_sessions(stream_path)
        with get_connection() as conn:
            conn.execute(
                """UPDATE live_sessions
                   SET status = 'ended',
                       ended_at = COALESCE(ended_at, datetime('now')),
                       updated_at = datetime('now')
                   WHERE session_id = ? AND status IN ('starting', 'live')""",
                (row["session_id"],),
            )
            row = conn.execute(
                "SELECT * FROM live_sessions WHERE session_id = ?", (row["session_id"],)
            ).fetchone()

    return AdminLiveStatusResponse(
        active=False,
        status=row["status"],
        session=_row_to_public(row),
    )


def fail_session(
    session_id: str,
    reason: str = "Broadcast failed to start.",
    client: Optional[MediaMtxClient] = None,
) -> AdminLiveStatusResponse:
    """Mark a 'starting' or 'live' session as 'failed' and close MediaMTX sessions."""
    mtx = client or get_mediamtx_client()
    clean_reason = (reason or "Broadcast failed to start.").strip()[:500]

    with get_connection() as conn:
        row = conn.execute(
            "SELECT * FROM live_sessions WHERE session_id = ?", (session_id,)
        ).fetchone()
        if row is None:
            raise LiveNotFoundError("Live session not found.")

    if row["status"] in ACTIVE_STATUSES:
        mtx.kick_path_sessions(row["stream_path"])
        with get_connection() as conn:
            conn.execute(
                """UPDATE live_sessions
                   SET status = 'failed',
                       ended_at = COALESCE(ended_at, datetime('now')),
                       updated_at = datetime('now'),
                       error_msg = ?
                   WHERE session_id = ? AND status IN ('starting', 'live')""",
                (clean_reason, session_id),
            )
            row = conn.execute(
                "SELECT * FROM live_sessions WHERE session_id = ?", (session_id,)
            ).fetchone()

    return AdminLiveStatusResponse(
        active=row["status"] in ACTIVE_STATUSES,
        status=row["status"],
        session=_row_to_public(row),
    )


def get_admin_status(client: Optional[MediaMtxClient] = None) -> AdminLiveStatusResponse:
    """Reconcile and return the current active session, or latest session if none active."""
    reconcile_active_session(client=client)
    with get_connection() as conn:
        row = _fetch_active_row(conn)
        if row is None:
            row = conn.execute(
                "SELECT * FROM live_sessions ORDER BY rowid DESC LIMIT 1"
            ).fetchone()
    if row is None:
        return AdminLiveStatusResponse(active=False, status="none", session=None)
    return AdminLiveStatusResponse(
        active=row["status"] in ACTIVE_STATUSES,
        status=row["status"],
        session=_row_to_public(row),
    )


def get_public_current(
    session_id: Optional[str] = None,
    client: Optional[MediaMtxClient] = None,
) -> PublicLiveCurrentResponse:
    """
    Return the currently active live session metadata for viewers (no-cache).
    Never returns publisher credentials.
    If session_id is supplied and that session has ended/failed, returns its
    public terminal status so viewers can display ended/failed states clearly.
    """
    reconcile_active_session(client=client)
    with get_connection() as conn:
        active_row = _fetch_active_row(conn)
        if active_row is not None:
            return PublicLiveCurrentResponse(
                active=True,
                status=active_row["status"],
                session=_row_to_public(active_row),
                whep_url=build_whep_url(active_row["stream_path"]),
                ice_servers=build_ice_servers("viewer"),
            )

        if session_id:
            target = conn.execute(
                "SELECT * FROM live_sessions WHERE session_id = ?", (session_id,)
            ).fetchone()
            if target is not None:
                return PublicLiveCurrentResponse(
                    active=False,
                    status=target["status"],
                    session=_row_to_public(target),
                    whep_url=None,
                    ice_servers=[],
                )

    return PublicLiveCurrentResponse(
        active=False,
        status="none",
        session=None,
        whep_url=None,
        ice_servers=[],
    )


def _extract_auth_token(req: MediaMtxAuthRequest) -> str:
    if req.token:
        tok = req.token.strip()
        if tok.lower().startswith("bearer "):
            return tok[7:].strip()
        return tok
    if req.password:
        return req.password
    if req.query:
        parsed = parse_qs(req.query.lstrip("?"))
        tokens = parsed.get("token") or parsed.get("publish_token") or []
        if tokens:
            return tokens[0]
    return ""


def authenticate_mediamtx(req: MediaMtxAuthRequest) -> bool:
    """
    Validate MediaMTX publish/read attempts against active live_sessions.
    Prevents publishing to arbitrary paths or reusing ended sessions.
    """
    if not validate_stream_path(req.path):
        return False

    with get_connection() as conn:
        row = conn.execute(
            """SELECT * FROM live_sessions
               WHERE stream_path = ? AND status IN ('starting', 'live')
               LIMIT 1""",
            (req.path,),
        ).fetchone()

    if row is None:
        return False

    if req.action == "publish":
        token = _extract_auth_token(req)
        if not token:
            return False
        return secrets.compare_digest(token, row["publish_token"])

    if req.action == "read":
        return True

    return False


def handle_mediamtx_hook(event: str, stream_path: str) -> Optional[LiveSessionPublic]:
    """Handle MediaMTX ready / not_ready lifecycle hooks safely."""
    if not validate_stream_path(stream_path):
        raise LiveValidationError("Invalid live stream path.")

    with get_connection() as conn:
        row = conn.execute(
            "SELECT * FROM live_sessions WHERE stream_path = ?", (stream_path,)
        ).fetchone()
        if row is None:
            raise LiveNotFoundError("Stream path does not match any live session.")

        if event == "ready" and row["status"] == "starting":
            conn.execute(
                """UPDATE live_sessions
                   SET status = 'live',
                       started_at = COALESCE(started_at, datetime('now')),
                       updated_at = datetime('now'),
                       error_msg = NULL
                   WHERE session_id = ? AND status = 'starting'""",
                (row["session_id"],),
            )
        elif event == "not_ready" and row["status"] == "live":
            conn.execute(
                """UPDATE live_sessions
                   SET status = 'ended',
                       ended_at = COALESCE(ended_at, datetime('now')),
                       updated_at = datetime('now'),
                       error_msg = COALESCE(error_msg, 'Publisher disconnected.')
                   WHERE session_id = ? AND status = 'live'""",
                (row["session_id"],),
            )

        updated = conn.execute(
            "SELECT * FROM live_sessions WHERE session_id = ?", (row["session_id"],)
        ).fetchone()
    return _row_to_public(updated)
