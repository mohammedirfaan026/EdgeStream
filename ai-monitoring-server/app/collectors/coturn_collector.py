"""
coturn_collector.py — Coturn STUN/TURN health probe & structured log parser.

Tracks:
- STUN UDP Binding round-trip latency & reachability (RFC 5389)
- Active allocations and relays
- Auth failures (401/438/unauthorized)
- Relay byte usage & TURN errors from Coturn logs
"""
from __future__ import annotations

import os
import re
import socket
import struct
import time
from pathlib import Path
from typing import Any, Optional

from app import config
from app.storage.sqlite_store import utc_iso

_STUN_MAGIC = 0x2112A442
_ALLOC_RE = re.compile(r"allocation\s+created|new\s+allocation|total\s+allocations=(\d+)", re.IGNORECASE)
_ALLOC_DEL_RE = re.compile(r"allocation\s+deleted|session\s+closed|deallocated", re.IGNORECASE)
_RELAY_RE = re.compile(r"relay(?:ed)?|session\s+\d+\s+refreshed", re.IGNORECASE)
_AUTH_FAIL_RE = re.compile(r"(?:401\s+Unauthorized|438\s+Stale|wrong\s+credentials|auth\s+failed|error\s+401)", re.IGNORECASE)
_BYTES_RE = re.compile(r"usage:\s+realm=.*?bytes=(\d+)|sent_bytes=(\d+)|rcvd_bytes=(\d+)", re.IGNORECASE)


def probe_stun_rtt(host: str, port: int = 3478, timeout_s: float = 1.2) -> tuple[bool, Optional[float]]:
    """Send a minimal RFC 5389 STUN Binding Request over UDP and measure RTT in ms."""
    if not host:
        return False, None
    tx_id = os.urandom(12)
    req = struct.pack("!HHI", 0x0001, 0, _STUN_MAGIC) + tx_id
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.settimeout(timeout_s)
    t0 = time.perf_counter()
    try:
        sock.sendto(req, (host, int(port)))
        resp, _ = sock.recvfrom(1024)
        rtt_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        if len(resp) >= 20 and resp[8:20] == tx_id:
            return True, rtt_ms
        return False, None
    except Exception:
        return False, None
    finally:
        sock.close()


class CoturnCollector:
    """Incremental log reader + active STUN/TURN health probe."""

    def __init__(self) -> None:
        self._offset: int = 0
        self._active_allocations: int = 0
        self._active_relays: int = 0

    def parse_lines(self, lines: list[str], reachable: bool = True, stun_rtt_ms: Optional[float] = None) -> dict[str, Any]:
        auth_fails = 0
        relay_bytes = 0
        errors = 0
        for line in lines:
            if _AUTH_FAIL_RE.search(line):
                auth_fails += 1
            if "error" in line.lower() and not _AUTH_FAIL_RE.search(line):
                errors += 1
            m_alloc = _ALLOC_RE.search(line)
            if m_alloc:
                if m_alloc.group(1):
                    self._active_allocations = int(m_alloc.group(1))
                else:
                    self._active_allocations += 1
                    if _RELAY_RE.search(line):
                        self._active_relays += 1
            elif _ALLOC_DEL_RE.search(line):
                self._active_allocations = max(0, self._active_allocations - 1)
                self._active_relays = max(0, self._active_relays - 1)
            for b_match in _BYTES_RE.finditer(line):
                for grp in b_match.groups():
                    if grp:
                        relay_bytes += int(grp)

        return {
            "recorded_at": utc_iso(),
            "reachable": reachable,
            "stun_rtt_ms": stun_rtt_ms,
            "active_allocations": self._active_allocations,
            "active_relays": self._active_relays,
            "auth_failures_delta": auth_fails,
            "relay_bytes_delta": relay_bytes,
            "error_count_delta": errors,
            "raw": {"log_lines_parsed": len(lines)},
        }

    def collect(self) -> Optional[dict[str, Any]]:
        host = config.COTURN_HOST
        log_path = config.COTURN_LOG_PATH
        if not host and not log_path:
            return None

        reachable = False
        stun_rtt_ms: Optional[float] = None
        if host:
            reachable, stun_rtt_ms = probe_stun_rtt(host, config.COTURN_PORT, timeout_s=1.0)

        lines: list[str] = []
        if log_path:
            p = Path(log_path)
            if p.exists() and p.is_file():
                try:
                    size = p.stat().st_size
                    if size < self._offset:
                        self._offset = 0
                    with p.open("r", encoding="utf-8", errors="ignore") as f:
                        f.seek(self._offset)
                        lines = f.read().splitlines()
                        self._offset = f.tell()
                    if not host:
                        reachable = True
                except Exception:
                    pass

        return self.parse_lines(lines, reachable=reachable, stun_rtt_ms=stun_rtt_ms)


coturn_collector = CoturnCollector()
