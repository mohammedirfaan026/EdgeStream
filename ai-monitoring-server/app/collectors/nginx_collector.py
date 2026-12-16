"""
nginx_collector.py — Structured Nginx access-log parser & percentile aggregator.

Supports the EdgeStream structured JSON Nginx log format:
{"ts":..., "status":200, "req_time":0.012, "upstream_time":0.008, "upstream_status":"200", "uri":"/webrtc/...", "bytes":1234}
as well as standard key=value or EdgeStream legacy access log lines.
"""
from __future__ import annotations

import json
import re
from collections import Counter
from pathlib import Path
from typing import Any, Optional

from app import config
from app.observability.metrics_registry import compute_percentiles
from app.storage.sqlite_store import utc_iso

_LEGACY_RE = re.compile(
    r'"[A-Z]+\s+([^\s"]+)\s+[^"]*"\s+(\d{3})\s+(\d+)\s+"[^"]*"\s+([\d.]+)s'
)
_KV_URT_RE = re.compile(r'urt=([^\s]+)')
_KV_USTATUS_RE = re.compile(r'ustatus="([^"]*)"')


def _safe_float(v: Any) -> Optional[float]:
    if v is None or v == "-" or v == "":
        return None
    try:
        # Handle Nginx multi-upstream comma values e.g. "0.012, 0.004"
        if isinstance(v, str) and "," in v:
            parts = [float(x.strip()) for x in v.split(",") if x.strip() not in {"", "-"}]
            return sum(parts) if parts else None
        return float(v)
    except ValueError:
        return None


def parse_nginx_lines(lines: list[str], window_s: float = 5.0) -> dict[str, Any]:
    req_ms: list[float] = []
    up_ms: list[float] = []
    s2xx = 0
    s4xx = 0
    s5xx = 0
    upstream_errors = 0
    total_bytes = 0
    paths: Counter[str] = Counter()

    for raw in lines:
        line = raw.strip()
        if not line:
            continue
        status: Optional[int] = None
        uri = "/"
        b_sent = 0
        rt_s: Optional[float] = None
        ut_s: Optional[float] = None
        up_status_raw: Any = None

        if line.startswith("{"):
            try:
                obj = json.loads(line)
                status = int(obj.get("status") or 0)
                uri = str(obj.get("uri") or obj.get("request_uri") or "/").split("?")[0]
                b_sent = int(obj.get("bytes") or obj.get("body_bytes_sent") or 0)
                rt_s = _safe_float(
                    obj.get("rt")
                    if obj.get("rt") is not None
                    else (obj.get("req_time") if obj.get("req_time") is not None else obj.get("request_time"))
                )
                ut_s = _safe_float(
                    obj.get("urt")
                    if obj.get("urt") is not None
                    else (obj.get("upstream_time") if obj.get("upstream_time") is not None else obj.get("upstream_response_time"))
                )
                up_status_raw = obj.get("ustatus") if obj.get("ustatus") is not None else obj.get("upstream_status")
            except Exception:
                continue
        else:
            m = _LEGACY_RE.search(line)
            if not m:
                continue
            uri = m.group(1).split("?")[0]
            status = int(m.group(2))
            b_sent = int(m.group(3))
            rt_s = float(m.group(4))
            m_urt = _KV_URT_RE.search(line)
            if m_urt:
                ut_s = _safe_float(m_urt.group(1))
            m_ust = _KV_USTATUS_RE.search(line)
            if m_ust:
                up_status_raw = m_ust.group(1)

        if status is None or status == 0:
            continue
        if 200 <= status < 400:
            s2xx += 1
        elif 400 <= status < 500:
            s4xx += 1
        elif status >= 500:
            s5xx += 1
            if status in {502, 503, 504}:
                upstream_errors += 1

        if up_status_raw and any(str(tok).strip().startswith("5") for tok in str(up_status_raw).split(",")):
            if status < 502:
                upstream_errors += 1

        if rt_s is not None:
            req_ms.append(round(rt_s * 1000.0, 2))
        if ut_s is not None:
            up_ms.append(round(ut_s * 1000.0, 2))
        total_bytes += max(0, b_sent)
        paths[uri] += 1

    pct = compute_percentiles(req_ms)
    up_pct = compute_percentiles(up_ms)
    top_paths = [{"path": p, "count": c} for p, c in paths.most_common(6)]

    return {
        "recorded_at": utc_iso(),
        "window_s": float(window_s),
        "request_count": s2xx + s4xx + s5xx,
        "p50_ms": pct["p50"],
        "p95_ms": pct["p95"],
        "p99_ms": pct["p99"],
        "upstream_p95_ms": up_pct["p95"],
        "status_2xx": s2xx,
        "status_4xx": s4xx,
        "status_5xx": s5xx,
        "upstream_errors": upstream_errors,
        "bytes_sent": total_bytes,
        "top_paths": top_paths,
    }


class NginxLogCollector:
    """Tail-style incremental Nginx access log collector."""

    def __init__(self) -> None:
        self._offset: int = 0

    def collect(self, window_s: float = 5.0) -> Optional[dict[str, Any]]:
        path_str = config.NGINX_LOG_PATH
        if not path_str:
            return None
        p = Path(path_str)
        if not p.exists() or not p.is_file():
            return None
        try:
            size = p.stat().st_size
            if size < self._offset:
                self._offset = 0
            with p.open("r", encoding="utf-8", errors="ignore") as f:
                f.seek(self._offset)
                lines = f.read().splitlines()
                self._offset = f.tell()
            return parse_nginx_lines(lines, window_s=window_s)
        except Exception:
            return None


nginx_collector = NginxLogCollector()
