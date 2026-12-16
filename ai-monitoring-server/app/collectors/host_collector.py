"""
host_collector.py — Lightweight cross-platform (Windows & Linux) Host OS & Docker collector.

Zero external dependencies (pure stdlib + ctypes Win32 / /proc Linux + optional docker CLI).
Can run embedded inside ai-monitoring-server OR standalone on Origin / Edge nodes:
  python -m app.collectors.host_collector --ai-url http://100.123.227.15:8001 --host-id edge-1 --role edge --interval 3
"""
from __future__ import annotations

import argparse
import ctypes
import json
import os
import platform
import shutil
import socket
import subprocess
import time
from ctypes import wintypes
from typing import Any, Optional

import httpx

from app import config
from app.storage.sqlite_store import utc_iso

_IS_WINDOWS = os.name == "nt"


if _IS_WINDOWS:
    class _FILETIME(ctypes.Structure):
        _fields_ = [("dwLowDateTime", wintypes.DWORD), ("dwHighDateTime", wintypes.DWORD)]

    class _MEMORYSTATUSEX(ctypes.Structure):
        _fields_ = [
            ("dwLength", wintypes.DWORD),
            ("dwMemoryLoad", wintypes.DWORD),
            ("ullTotalPhys", ctypes.c_uint64),
            ("ullAvailPhys", ctypes.c_uint64),
            ("ullTotalPageFile", ctypes.c_uint64),
            ("ullAvailPageFile", ctypes.c_uint64),
            ("ullTotalVirtual", ctypes.c_uint64),
            ("ullAvailVirtual", ctypes.c_uint64),
            ("ullAvailExtendedVirtual", ctypes.c_uint64),
        ]

    class _MIB_IFROW(ctypes.Structure):
        _fields_ = [
            ("wszName", ctypes.c_wchar * 256),
            ("dwIndex", wintypes.DWORD),
            ("dwType", wintypes.DWORD),
            ("dwMtu", wintypes.DWORD),
            ("dwSpeed", wintypes.DWORD),
            ("dwPhysAddrLen", wintypes.DWORD),
            ("bPhysAddr", ctypes.c_ubyte * 8),
            ("dwAdminStatus", wintypes.DWORD),
            ("dwOperStatus", wintypes.DWORD),
            ("dwLastChange", wintypes.DWORD),
            ("dwInOctets", wintypes.DWORD),
            ("dwInUcastPkts", wintypes.DWORD),
            ("dwInNUcastPkts", wintypes.DWORD),
            ("dwInDiscards", wintypes.DWORD),
            ("dwInErrors", wintypes.DWORD),
            ("dwInUnknownProtos", wintypes.DWORD),
            ("dwOutOctets", wintypes.DWORD),
            ("dwOutUcastPkts", wintypes.DWORD),
            ("dwOutNUcastPkts", wintypes.DWORD),
            ("dwOutDiscards", wintypes.DWORD),
            ("dwOutErrors", wintypes.DWORD),
            ("dwOutQLen", wintypes.DWORD),
            ("dwDescrLen", wintypes.DWORD),
            ("bDescr", ctypes.c_ubyte * 256),
        ]

    def _ft_to_int(ft: _FILETIME) -> int:
        return (int(ft.dwHighDateTime) << 32) | int(ft.dwLowDateTime)


def _read_linux_cpu_times() -> Optional[tuple[int, int]]:
    try:
        with open("/proc/stat", "r", encoding="utf-8") as f:
            parts = f.readline().split()
        if not parts or parts[0] != "cpu":
            return None
        vals = [int(x) for x in parts[1:9]]
        idle = vals[3] + (vals[4] if len(vals) > 4 else 0)
        total = sum(vals)
        return idle, total
    except Exception:
        return None


def _read_linux_mem() -> tuple[Optional[float], Optional[float], Optional[float]]:
    try:
        info: dict[str, int] = {}
        with open("/proc/meminfo", "r", encoding="utf-8") as f:
            for line in f:
                k, _, rest = line.partition(":")
                toks = rest.strip().split()
                if toks:
                    info[k] = int(toks[0])
        total_kb = info.get("MemTotal", 0)
        avail_kb = info.get("MemAvailable", info.get("MemFree", 0))
        if total_kb <= 0:
            return None, None, None
        used_kb = max(0, total_kb - avail_kb)
        return round(used_kb / 1024.0, 1), round(total_kb / 1024.0, 1), round((used_kb / total_kb) * 100.0, 1)
    except Exception:
        return None, None, None


def _read_linux_net() -> Optional[tuple[int, int, int, int]]:
    try:
        rx_b = tx_b = errs = drops = 0
        with open("/proc/net/dev", "r", encoding="utf-8") as f:
            for line in f.readlines()[2:]:
                iface, _, data = line.partition(":")
                if iface.strip() == "lo":
                    continue
                cols = data.split()
                if len(cols) >= 12:
                    rx_b += int(cols[0])
                    errs += int(cols[2]) + int(cols[10])
                    drops += int(cols[3]) + int(cols[11])
                    tx_b += int(cols[8])
        return rx_b, tx_b, errs, drops
    except Exception:
        return None


def _read_linux_disk_sectors() -> Optional[tuple[int, int]]:
    try:
        r_sec = w_sec = 0
        with open("/proc/diskstats", "r", encoding="utf-8") as f:
            for line in f:
                cols = line.split()
                if len(cols) >= 14 and not cols[2].startswith(("loop", "ram")):
                    r_sec += int(cols[5])
                    w_sec += int(cols[9])
        return r_sec * 512, w_sec * 512
    except Exception:
        return None


def _read_windows_net() -> Optional[tuple[int, int, int, int]]:
    try:
        iphlpapi = ctypes.windll.iphlpapi
        size = wintypes.DWORD(0)
        iphlpapi.GetIfTable(None, ctypes.byref(size), False)
        if size.value <= 0:
            return None
        buf = ctypes.create_string_buffer(size.value)
        res = iphlpapi.GetIfTable(buf, ctypes.byref(size), False)
        if res != 0:
            return None
        count = wintypes.DWORD.from_buffer(buf, 0).value
        row_size = ctypes.sizeof(_MIB_IFROW)
        offset = ctypes.sizeof(wintypes.DWORD)
        rx_b = tx_b = errs = drops = 0
        for i in range(count):
            row = _MIB_IFROW.from_buffer_copy(buf, offset + i * row_size)
            # Skip software loopback (type 24)
            if row.dwType == 24:
                continue
            rx_b += int(row.dwInOctets)
            tx_b += int(row.dwOutOctets)
            errs += int(row.dwInErrors) + int(row.dwOutErrors)
            drops += int(row.dwInDiscards) + int(row.dwOutDiscards)
        return rx_b, tx_b, errs, drops
    except Exception:
        return None


class HostCollector:
    """Samples local host CPU/RAM/Disk/Net + Docker container health cleanly with state deltas."""

    def __init__(self, host_id: Optional[str] = None, role: Optional[str] = None) -> None:
        self.host_id = host_id or config.HOST_ID
        self.role = role or config.HOST_ROLE
        self.hostname = socket.gethostname()
        self.os_name = f"{platform.system()} {platform.release()}"
        self._prev_ts: Optional[float] = None
        self._prev_cpu: Optional[tuple[int, int]] = None
        self._prev_net: Optional[tuple[int, int, int, int]] = None
        self._prev_disk: Optional[tuple[int, int]] = None
        self._docker_available: Optional[bool] = None
        self._last_docker_check: float = 0.0
        self._cached_docker: list[dict[str, Any]] = []
        self._start_ts = time.monotonic()

    def _sample_cpu_pct(self) -> Optional[float]:
        if _IS_WINDOWS:
            try:
                idle, kernel, user = _FILETIME(), _FILETIME(), _FILETIME()
                if not ctypes.windll.kernel32.GetSystemTimes(ctypes.byref(idle), ctypes.byref(kernel), ctypes.byref(user)):
                    return None
                i_v = _ft_to_int(idle)
                tot_v = _ft_to_int(kernel) + _ft_to_int(user)
                cur = (i_v, tot_v)
            except Exception:
                return None
        else:
            cur = _read_linux_cpu_times()
            if cur is None:
                return None

        prev = self._prev_cpu
        self._prev_cpu = cur
        if prev is None:
            return None
        d_idle = max(0, cur[0] - prev[0])
        d_tot = cur[1] - prev[1]
        if d_tot <= 0:
            return None
        return round(max(0.0, min(100.0, (1.0 - d_idle / d_tot) * 100.0)), 1)

    def _sample_mem(self) -> tuple[Optional[float], Optional[float], Optional[float]]:
        if _IS_WINDOWS:
            try:
                mem = _MEMORYSTATUSEX()
                mem.dwLength = ctypes.sizeof(_MEMORYSTATUSEX)
                ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(mem))
                tot_mb = round(mem.ullTotalPhys / (1024 * 1024), 1)
                used_mb = round((mem.ullTotalPhys - mem.ullAvailPhys) / (1024 * 1024), 1)
                pct = round((used_mb / max(1.0, tot_mb)) * 100.0, 1)
                return used_mb, tot_mb, pct
            except Exception:
                return None, None, None
        return _read_linux_mem()

    def _sample_uptime_s(self) -> Optional[int]:
        if _IS_WINDOWS:
            try:
                return int(ctypes.windll.kernel32.GetTickCount64() // 1000)
            except Exception:
                return None
        try:
            with open("/proc/uptime", "r", encoding="utf-8") as f:
                return int(float(f.readline().split()[0]))
        except Exception:
            return None

    def _sample_docker(self) -> list[dict[str, Any]]:
        now = time.monotonic()
        if self._docker_available is False:
            return []
        if now - self._last_docker_check < 12.0:
            return self._cached_docker
        self._last_docker_check = now
        if shutil.which("docker") is None:
            self._docker_available = False
            return []
        try:
            proc = subprocess.run(
                ["docker", "ps", "--format", "{{json .}}"],
                capture_output=True,
                text=True,
                timeout=1.5,
                check=False,
            )
            if proc.returncode != 0:
                if "daemon" in (proc.stderr or "").lower():
                    self._cached_docker = []
                return self._cached_docker
            containers = []
            for line in proc.stdout.splitlines():
                line = line.strip()
                if not line:
                    continue
                try:
                    c = json.loads(line)
                    containers.append(
                        {
                            "name": c.get("Names"),
                            "image": c.get("Image"),
                            "state": c.get("State"),
                            "status": c.get("Status"),
                        }
                    )
                except Exception:
                    continue
            self._docker_available = True
            self._cached_docker = containers
            return containers
        except Exception:
            return self._cached_docker

    def collect(self, include_docker: bool = True) -> dict[str, Any]:
        now = time.monotonic()
        dt = (now - self._prev_ts) if self._prev_ts is not None else None
        self._prev_ts = now

        cpu_pct = self._sample_cpu_pct()
        ram_used, ram_total, ram_pct = self._sample_mem()

        try:
            du = shutil.disk_usage(os.path.abspath(os.sep))
            disk_used_pct = round((du.used / max(1, du.total)) * 100.0, 1)
        except Exception:
            disk_used_pct = None

        net_now = _read_windows_net() if _IS_WINDOWS else _read_linux_net()
        net_rx_kbps = net_tx_kbps = None
        net_err_delta = net_drop_delta = None
        if net_now and self._prev_net and dt and dt > 0:
            d_rx = net_now[0] - self._prev_net[0]
            d_tx = net_now[1] - self._prev_net[1]
            d_err = net_now[2] - self._prev_net[2]
            d_drop = net_now[3] - self._prev_net[3]
            if d_rx >= 0:
                net_rx_kbps = round((d_rx * 8) / (dt * 1000.0), 1)
            if d_tx >= 0:
                net_tx_kbps = round((d_tx * 8) / (dt * 1000.0), 1)
            net_err_delta = max(0, d_err)
            net_drop_delta = max(0, d_drop)
        if net_now:
            self._prev_net = net_now

        disk_r_kbps = disk_w_kbps = None
        if not _IS_WINDOWS:
            d_now = _read_linux_disk_sectors()
            if d_now and self._prev_disk and dt and dt > 0:
                disk_r_kbps = round(max(0, d_now[0] - self._prev_disk[0]) / (dt * 1024.0), 1)
                disk_w_kbps = round(max(0, d_now[1] - self._prev_disk[1]) / (dt * 1024.0), 1)
            if d_now:
                self._prev_disk = d_now

        containers = self._sample_docker() if include_docker else []
        return {
            "host_id": self.host_id,
            "hostname": self.hostname,
            "os_name": self.os_name,
            "role": self.role,
            "recorded_at": utc_iso(),
            "cpu_pct": cpu_pct,
            "ram_used_mb": ram_used,
            "ram_total_mb": ram_total,
            "ram_pct": ram_pct,
            "disk_used_pct": disk_used_pct,
            "disk_read_kbps": disk_r_kbps,
            "disk_write_kbps": disk_w_kbps,
            "net_rx_kbps": net_rx_kbps,
            "net_tx_kbps": net_tx_kbps,
            "net_err_delta": net_err_delta,
            "net_drop_delta": net_drop_delta,
            "uptime_s": self._sample_uptime_s(),
            "docker_containers": containers,
            "process_stats": {
                "pid": os.getpid(),
                "agent_uptime_s": int(now - self._start_ts),
            },
        }


local_host_collector = HostCollector()


def _main() -> None:
    parser = argparse.ArgumentParser(description="EdgeStream lightweight Host + Docker metrics shipper")
    parser.add_argument("--ai-url", required=True, help="AI Monitoring server base URL (e.g. http://100.123.227.15:8001)")
    parser.add_argument("--host-id", default=socket.gethostname(), help="Logical host identifier")
    parser.add_argument("--role", default="edge", choices=["origin", "edge", "ai", "worker"], help="Server role")
    parser.add_argument("--interval", type=float, default=3.0, help="Collection interval in seconds (2-5s)")
    parser.add_argument("--token", default=os.getenv("AI_INFRA_TOKEN", ""), help="Optional X-Infra-Token")
    args = parser.parse_args()

    collector = HostCollector(host_id=args.host_id, role=args.role)
    endpoint = f"{args.ai_url.rstrip('/')}/v2/infra/host"
    headers = {"X-Infra-Token": args.token} if args.token else {}

    # Prime delta counters
    collector.collect(include_docker=True)
    while True:
        time.sleep(max(1.5, args.interval))
        snap = collector.collect(include_docker=True)
        try:
            httpx.post(endpoint, json=snap, headers=headers, timeout=2.5)
        except Exception:
            pass


if __name__ == "__main__":
    _main()
