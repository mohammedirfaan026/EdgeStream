"""
security.py — Authentication, short-lived session tokens, private-net guards, and rate limiting.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import ipaddress
import json
import threading
import time
from collections import defaultdict, deque
from typing import Optional

from fastapi import HTTPException, Request

from app import config


def _b64url_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64url_decode(val: str) -> bytes:
    pad = "=" * (-len(val) % 4)
    return base64.urlsafe_b64decode(val + pad)


def issue_session_token(
    session_id: str,
    role: str = "viewer",
    ttl_s: Optional[int] = None,
) -> dict[str, object]:
    """Mint a short-lived HMAC-SHA256 telemetry ingestion token scoped to a session."""
    ttl = int(ttl_s if ttl_s is not None else config.TELEMETRY_TOKEN_TTL_S)
    exp = int(time.time()) + max(30, ttl)
    payload = {"sid": session_id, "role": role, "exp": exp}
    body = _b64url_encode(json.dumps(payload, separators=(",", ":")).encode("utf-8"))
    sig = _b64url_encode(
        hmac.new(
            config.AI_TELEMETRY_SECRET.encode("utf-8"),
            body.encode("ascii"),
            hashlib.sha256,
        ).digest()
    )
    return {"token": f"{body}.{sig}", "expires_at": exp, "ttl_s": max(30, ttl)}


def verify_session_token(token: Optional[str], expected_session_id: Optional[str] = None) -> dict[str, object]:
    """Validate HMAC signature and expiration on a telemetry session token."""
    if not token or "." not in token:
        raise HTTPException(status_code=401, detail="Missing or malformed telemetry token.")
    raw_token = token.strip()
    if raw_token.lower().startswith("bearer "):
        raw_token = raw_token[7:].strip()
    try:
        body, sig = raw_token.split(".", 1)
    except ValueError as exc:
        raise HTTPException(status_code=401, detail="Invalid telemetry token format.") from exc

    expected_sig = _b64url_encode(
        hmac.new(
            config.AI_TELEMETRY_SECRET.encode("utf-8"),
            body.encode("ascii"),
            hashlib.sha256,
        ).digest()
    )
    if not hmac.compare_digest(sig, expected_sig):
        raise HTTPException(status_code=401, detail="Invalid telemetry token signature.")

    try:
        payload = json.loads(_b64url_decode(body).decode("utf-8"))
    except Exception as exc:
        raise HTTPException(status_code=401, detail="Corrupted telemetry token payload.") from exc

    if int(payload.get("exp") or 0) < int(time.time()):
        raise HTTPException(status_code=401, detail="Telemetry token expired.")

    if expected_session_id and payload.get("sid") not in (expected_session_id, "*"):
        raise HTTPException(status_code=403, detail="Telemetry token session mismatch.")

    return payload


def extract_bearer_or_header(request: Request, header_name: str = "x-telemetry-token") -> Optional[str]:
    val = request.headers.get(header_name)
    if val:
        return val.strip()
    auth = request.headers.get("authorization")
    if auth and auth.lower().startswith("bearer "):
        return auth[7:].strip()
    return None


def verify_telemetry_ingest_auth(request: Request, session_ids: list[str]) -> Optional[dict[str, object]]:
    """
    Validate telemetry auth when REQUIRE_TELEMETRY_AUTH=true or when a token is presented.
    Preserves anonymous LAN testing when REQUIRE_TELEMETRY_AUTH=false and no token is sent.
    """
    token = extract_bearer_or_header(request, "x-telemetry-token")
    if not token:
        if config.REQUIRE_TELEMETRY_AUTH:
            raise HTTPException(status_code=401, detail="Telemetry authentication required.")
        return None
    expected_sid = session_ids[0] if len(set(session_ids)) == 1 and session_ids else None
    return verify_session_token(token, expected_session_id=expected_sid)


def is_private_client_ip(host: Optional[str]) -> bool:
    """Return True for loopback, RFC1918, Docker bridge, or Tailscale CGNAT (100.64.0.0/10)."""
    if not host:
        return False
    clean = host.strip()
    if clean in {"testclient", "localhost"}:
        return True
    try:
        ip = ipaddress.ip_address(clean)
    except ValueError:
        return False
    if ip.is_loopback or ip.is_private:
        return True
    tailnet = ipaddress.ip_network("100.64.0.0/10")
    return ip in tailnet


def require_private_or_infra_token(request: Request) -> None:
    """Restrict infrastructure collectors and Prometheus scrape endpoints to private networks or valid token."""
    provided = extract_bearer_or_header(request, "x-infra-token")
    if config.AI_INFRA_TOKEN:
        if provided and hmac.compare_digest(provided, config.AI_INFRA_TOKEN):
            return
        raise HTTPException(status_code=403, detail="Invalid or missing infrastructure token.")

    if config.METRICS_ALLOW_PUBLIC:
        return

    client_host = request.client.host if request.client else None
    if not is_private_client_ip(client_host):
        raise HTTPException(status_code=403, detail="Infrastructure endpoint restricted to private network.")


def require_admin_token(request: Request) -> None:
    """Enforce AI_ADMIN_TOKEN on administrative mutations when configured."""
    if not config.AI_ADMIN_TOKEN:
        return
    provided = extract_bearer_or_header(request, "x-admin-token")
    if not provided or not hmac.compare_digest(provided, config.AI_ADMIN_TOKEN):
        raise HTTPException(status_code=403, detail="Admin token required.")


class SlidingWindowRateLimiter:
    """Thread-safe per-key sliding-window rate limiter protecting ingestion from floods."""

    def __init__(self, max_per_min: int = 600, burst: int = 60) -> None:
        self.max_per_min = max(10, int(max_per_min))
        self.burst = max(5, int(burst))
        self._hits: dict[str, deque[float]] = defaultdict(deque)
        self._lock = threading.Lock()
        self.rejected_count = 0

    def allow(self, key: str) -> bool:
        now = time.monotonic()
        cutoff_min = now - 60.0
        cutoff_burst = now - 2.0
        with self._lock:
            q = self._hits[key]
            while q and q[0] < cutoff_min:
                q.popleft()
            if len(q) >= self.max_per_min:
                self.rejected_count += 1
                return False
            recent_burst = sum(1 for ts in q if ts >= cutoff_burst)
            if recent_burst >= self.burst:
                self.rejected_count += 1
                return False
            q.append(now)
            return True


ingest_rate_limiter = SlidingWindowRateLimiter(
    max_per_min=config.RATE_LIMIT_PER_MIN,
    burst=config.RATE_LIMIT_BURST,
)
