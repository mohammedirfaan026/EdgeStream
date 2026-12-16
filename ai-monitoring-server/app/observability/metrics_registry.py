"""
metrics_registry.py — Low-cardinality Prometheus metrics & latency percentiles.

Strict rule: NEVER put session_id, viewer_id, IP, or arbitrary UUIDs in labels.
"""
from __future__ import annotations

import math
import threading
from collections import Counter, deque
from typing import Iterable, Optional


def compute_percentiles(values: Iterable[float]) -> dict[str, Optional[float]]:
    """Compute p50, p95, p99 for a non-empty numeric collection."""
    arr = sorted(float(v) for v in values if v is not None and not math.isnan(float(v)))
    if not arr:
        return {"p50": None, "p95": None, "p99": None, "count": 0}

    def _pct(p: float) -> float:
        if len(arr) == 1:
            return round(arr[0], 2)
        idx = (p / 100.0) * (len(arr) - 1)
        lo = int(math.floor(idx))
        hi = int(math.ceil(idx))
        frac = idx - lo
        val = arr[lo] + (arr[hi] - arr[lo]) * frac
        return round(val, 2)

    return {
        "p50": _pct(50.0),
        "p95": _pct(95.0),
        "p99": _pct(99.0),
        "count": len(arr),
    }


def _esc_label(val: str) -> str:
    return str(val).replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


class PrometheusRegistry:
    """Thread-safe, zero-dependency low-cardinality Prometheus metric registry."""

    LATENCY_BUCKETS = (1.0, 5.0, 10.0, 25.0, 50.0, 100.0, 250.0, 500.0, 1000.0)

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._counters: dict[tuple[str, tuple[tuple[str, str], ...]], float] = Counter()
        self._gauges: dict[tuple[str, tuple[tuple[str, str], ...]], float] = {}
        self._histograms: dict[tuple[str, tuple[tuple[str, str], ...]], dict[str, object]] = {}
        self._help: dict[str, tuple[str, str]] = {}
        self._ingest_latencies: deque[float] = deque(maxlen=500)
        self._db_latencies: deque[float] = deque(maxlen=500)
        self._pred_latencies: dict[str, deque[float]] = {
            "vod_buffering": deque(maxlen=300),
            "live_webrtc_risk": deque(maxlen=300),
            "root_cause": deque(maxlen=300),
        }

    def _reg(self, name: str, mtype: str, help_text: str) -> None:
        if name not in self._help:
            self._help[name] = (mtype, help_text)

    @staticmethod
    def _norm_labels(labels: Optional[dict[str, str]]) -> tuple[tuple[str, str], ...]:
        if not labels:
            return ()
        return tuple(sorted((str(k), str(v)) for k, v in labels.items()))

    def inc(self, name: str, help_text: str = "", value: float = 1.0, labels: Optional[dict[str, str]] = None) -> None:
        key = (name, self._norm_labels(labels))
        with self._lock:
            self._reg(name, "counter", help_text or name)
            self._counters[key] += float(value)

    def set_gauge(self, name: str, help_text: str, value: float, labels: Optional[dict[str, str]] = None) -> None:
        key = (name, self._norm_labels(labels))
        with self._lock:
            self._reg(name, "gauge", help_text)
            self._gauges[key] = float(value)

    def observe(self, name: str, help_text: str, value: float, labels: Optional[dict[str, str]] = None) -> None:
        val = float(value)
        key = (name, self._norm_labels(labels))
        with self._lock:
            self._reg(name, "histogram", help_text)
            h = self._histograms.get(key)
            if h is None:
                h = {
                    "buckets": {b: 0 for b in self.LATENCY_BUCKETS},
                    "sum": 0.0,
                    "count": 0,
                }
                self._histograms[key] = h
            buckets: dict[float, int] = h["buckets"]  # type: ignore[assignment]
            for b in self.LATENCY_BUCKETS:
                if val <= b:
                    buckets[b] += 1
            h["sum"] = float(h["sum"]) + val  # type: ignore[arg-type]
            h["count"] = int(h["count"]) + 1  # type: ignore[arg-type]

            if name == "edgestream_ingestion_latency_ms":
                self._ingest_latencies.append(val)
            elif name == "edgestream_db_write_latency_ms":
                self._db_latencies.append(val)
            elif name == "edgestream_prediction_latency_ms" and labels and "task" in labels:
                task = labels["task"]
                if task in self._pred_latencies:
                    self._pred_latencies[task].append(val)

    def latency_summary(self) -> dict[str, object]:
        with self._lock:
            return {
                "ingestion_ms": compute_percentiles(self._ingest_latencies),
                "db_write_ms": compute_percentiles(self._db_latencies),
                "prediction_ms": {
                    task: compute_percentiles(buf)
                    for task, buf in self._pred_latencies.items()
                },
            }

    def render_prometheus(self) -> str:
        lines: list[str] = []
        with self._lock:
            emitted_headers: set[str] = set()

            def _header(name: str) -> None:
                if name in emitted_headers:
                    return
                emitted_headers.add(name)
                mtype, help_txt = self._help.get(name, ("gauge", name))
                lines.append(f"# HELP {name} {help_txt}")
                lines.append(f"# TYPE {name} {mtype}")

            def _fmt_labels(lbls: tuple[tuple[str, str], ...], extra: Optional[tuple[str, str]] = None) -> str:
                items = list(lbls)
                if extra:
                    items.append(extra)
                if not items:
                    return ""
                body = ",".join(f'{k}="{_esc_label(v)}"' for k, v in items)
                return "{" + body + "}"

            for (name, lbls), val in sorted(self._counters.items()):
                _header(name)
                lines.append(f"{name}{_fmt_labels(lbls)} {val}")

            for (name, lbls), val in sorted(self._gauges.items()):
                _header(name)
                lines.append(f"{name}{_fmt_labels(lbls)} {val}")

            for (name, lbls), h in sorted(self._histograms.items()):
                _header(name)
                buckets: dict[float, int] = h["buckets"]  # type: ignore[assignment]
                for b in self.LATENCY_BUCKETS:
                    lines.append(f"{name}_bucket{_fmt_labels(lbls, ('le', str(b)))} {buckets[b]}")
                lines.append(f"{name}_bucket{_fmt_labels(lbls, ('le', '+Inf'))} {h['count']}")
                lines.append(f"{name}_sum{_fmt_labels(lbls)} {round(float(h['sum']), 4)}")
                lines.append(f"{name}_count{_fmt_labels(lbls)} {h['count']}")

        return "\n".join(lines) + "\n"


registry = PrometheusRegistry()
