"""
schemas.py — Pydantic models for request validation and response serialisation.

These are the data shapes that travel over the API.
Pydantic validates incoming data automatically when used as FastAPI parameters.
"""
from pydantic import BaseModel, Field, field_validator
from typing import List, Optional


class VideoSummary(BaseModel):
    """Returned by GET /videos — basic info without HLS path details."""
    video_id:    str
    title:       str
    description: str
    duration_s:  Optional[float]
    resolutions: List[str]
    status:      str
    created_at:  str


class VideoDetail(VideoSummary):
    """Returned by GET /videos/{video_id} — includes HLS path."""
    hls_path: Optional[str]


class UploadResponse(BaseModel):
    """Returned immediately after POST /admin/upload (202 Accepted)."""
    video_id: str
    job_id:   str
    message:  str


class JobStatus(BaseModel):
    """Returned by GET /admin/jobs/{job_id}."""
    job_id:      str
    video_id:    str
    status:      str                    # queued | processing | ready | failed
    progress:    int = Field(ge=0, le=100)
    error_msg:   Optional[str] = None
    started_at:  Optional[str] = None
    finished_at: Optional[str] = None


class ErrorResponse(BaseModel):
    """Standard error shape."""
    detail: str


# ─── Live streaming schemas ───────────────────────────────────────────────────

class LiveStartRequest(BaseModel):
    """Request body for POST /admin/live/start."""
    title: str = Field(..., min_length=1, max_length=200)
    description: str = Field("", max_length=1000)


class IceServerConfig(BaseModel):
    """WebRTC STUN/TURN server descriptor returned to browser clients."""
    urls: List[str]
    username: Optional[str] = None
    credential: Optional[str] = None


class AdminLiveStartResponse(BaseModel):
    """Returned by POST /admin/live/start — includes publisher credentials for admin only."""
    session_id: str
    title: str
    description: str
    stream_path: str
    status: str
    created_at: str
    whip_url: str
    whep_url: str
    publish_token: str
    ice_servers: List[IceServerConfig]
    start_timeout_s: int


class LiveSessionPublic(BaseModel):
    """Public display metadata for a live session — never includes publisher credentials."""
    session_id: str
    title: str
    description: str
    stream_path: str
    status: str
    created_at: str
    started_at: Optional[str] = None
    ended_at: Optional[str] = None
    error_msg: Optional[str] = None
    whep_url: Optional[str] = None


class PublicLiveCurrentResponse(BaseModel):
    """Returned by GET /live/current — never includes publisher credentials."""
    active: bool
    status: str  # none | starting | live | ended | failed
    session: Optional[LiveSessionPublic] = None
    whep_url: Optional[str] = None
    ice_servers: List[IceServerConfig] = Field(default_factory=list)


class AdminLiveStatusResponse(BaseModel):
    """Returned by GET /admin/live/status and POST /admin/live/end."""
    active: bool
    status: str
    session: Optional[LiveSessionPublic] = None


class MediaMtxAuthRequest(BaseModel):
    """Payload sent by MediaMTX authMethod: http."""
    ip: Optional[str] = ""
    user: Optional[str] = ""
    password: Optional[str] = ""
    token: Optional[str] = ""
    path: Optional[str] = ""
    protocol: Optional[str] = ""
    id: Optional[str] = ""
    action: Optional[str] = ""
    query: Optional[str] = ""

    @field_validator("*", mode="before")
    @classmethod
    def _coerce_none_to_empty(cls, value: object) -> object:
        return "" if value is None else value


class MediaMtxHookRequest(BaseModel):
    """Payload for optional internal MediaMTX ready/not_ready lifecycle hooks."""
    event: str = Field(..., pattern="^(ready|not_ready)$")
    path: str = Field(..., min_length=1, max_length=128)
