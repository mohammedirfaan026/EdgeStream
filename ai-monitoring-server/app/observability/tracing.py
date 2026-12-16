"""
tracing.py — Lightweight OpenTelemetry-compatible tracing (W3C traceparent + span ring buffer).
"""
from __future__ import annotations

import secrets
import threading
import time
from collections import deque
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any, Iterator, Optional

from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request

from app import config

_MAX_SPANS = 300
_spans: deque[dict[str, Any]] = deque(maxlen=_MAX_SPANS)
_spans_lock = threading.Lock()


def parse_traceparent(header: Optional[str]) -> tuple[str, Optional[str]]:
    """Extract (trace_id, parent_span_id) from W3C traceparent or generate a fresh trace_id."""
    if header:
        parts = header.strip().split("-")
        if len(parts) == 4 and len(parts[1]) == 32 and len(parts[2]) == 16:
            return parts[1].lower(), parts[2].lower()
    return secrets.token_hex(16), None


@contextmanager
def start_span(
    operation: str,
    trace_id: Optional[str] = None,
    parent_span_id: Optional[str] = None,
    attributes: Optional[dict[str, Any]] = None,
) -> Iterator[dict[str, Any]]:
    tid = trace_id or secrets.token_hex(16)
    sid = secrets.token_hex(8)
    t0 = time.perf_counter()
    started_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    span = {
        "trace_id": tid,
        "span_id": sid,
        "parent_span_id": parent_span_id,
        "service": config.OTEL_SERVICE_NAME,
        "operation": operation,
        "started_at": started_iso,
        "status": "OK",
        "attributes": dict(attributes or {}),
        "duration_ms": 0.0,
    }
    try:
        yield span
    except Exception as exc:
        span["status"] = "ERROR"
        span["attributes"]["error.message"] = str(exc)[:200]
        raise
    finally:
        span["duration_ms"] = round((time.perf_counter() - t0) * 1000.0, 2)
        with _spans_lock:
            _spans.append(span)


def get_recent_traces(limit: int = 50) -> list[dict[str, Any]]:
    with _spans_lock:
        items = list(_spans)
    return list(reversed(items[-limit:]))


class OTelTracingMiddleware(BaseHTTPMiddleware):
    """Attach W3C traceparent header and record HTTP server spans."""

    async def dispatch(self, request: Request, call_next):
        if request.url.path.startswith(("/dashboard/static", "/static")):
            return await call_next(request)

        trace_id, parent_id = parse_traceparent(request.headers.get("traceparent"))
        with start_span(
            f"{request.method} {request.url.path}",
            trace_id=trace_id,
            parent_span_id=parent_id,
            attributes={"http.method": request.method, "http.route": request.url.path},
        ) as span:
            response = await call_next(request)
            span["attributes"]["http.status_code"] = response.status_code
            response.headers["traceparent"] = f"00-{trace_id}-{span['span_id']}-01"
            return response
