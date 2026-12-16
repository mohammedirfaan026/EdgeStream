"""
pipeline.py — Bounded asynchronous ingestion queue with batched SQLite/DB writes.

Prevents monitoring bursts from blocking HTTP playback handlers or exhausting RAM.
"""
from __future__ import annotations

import asyncio
import logging
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Callable, Optional

from app import config
from app.observability.metrics_registry import registry
from app.observability.tracing import start_span
from app.storage import get_storage

logger = logging.getLogger(__name__)


@dataclass
class IngestionStats:
    accepted_events: int = 0
    accepted_batches: int = 0
    flushed_events: int = 0
    duplicates_skipped: int = 0
    dropped_events: int = 0
    max_queue_depth: int = 0
    last_flush_at: Optional[float] = None
    event_timestamps: deque[float] = field(default_factory=lambda: deque(maxlen=2000))


class BoundedTelemetryPipeline:
    """Bounded async queue + background batch flusher with backpressure metrics."""

    def __init__(self, maxsize: int = config.INGEST_QUEUE_MAX_SIZE) -> None:
        self.maxsize = max(64, int(maxsize))
        self._queue: Optional[asyncio.Queue[tuple[str, dict[str, Any]]]] = None
        self._worker_task: Optional[asyncio.Task] = None
        self._running = False
        self.stats = IngestionStats()
        self._on_telemetry_flushed: Optional[Callable[[list[dict[str, Any]]], None]] = None

    def set_telemetry_hook(self, fn: Callable[[list[dict[str, Any]]], None]) -> None:
        self._on_telemetry_flushed = fn

    def _ensure_queue(self) -> asyncio.Queue[tuple[str, dict[str, Any]]]:
        if self._queue is None:
            self._queue = asyncio.Queue(maxsize=self.maxsize)
        return self._queue

    async def start(self) -> None:
        self._ensure_queue()
        if self._running:
            return
        self._running = True
        self._worker_task = asyncio.create_task(self._worker_loop())

    async def stop(self) -> None:
        self._running = False
        if self._worker_task is not None:
            self._worker_task.cancel()
            try:
                await self._worker_task
            except asyncio.CancelledError:
                pass
            self._worker_task = None
        await self.flush_now()

    def queue_depth(self) -> int:
        return self._queue.qsize() if self._queue is not None else 0

    def enqueue(self, kind: str, items: list[dict[str, Any]], source: str = "api") -> tuple[int, int]:
        """
        Non-blocking bounded enqueue.
        Returns (accepted_count, dropped_count). Never blocks caller.
        """
        q = self._ensure_queue()
        accepted = 0
        dropped = 0
        now = time.monotonic()
        for item in items:
            try:
                q.put_nowait((kind, item))
                accepted += 1
                self.stats.accepted_events += 1
                self.stats.event_timestamps.append(now)
            except asyncio.QueueFull:
                dropped += 1
                self.stats.dropped_events += 1
                registry.inc(
                    "edgestream_ingestion_dropped_total",
                    "Dropped telemetry events due to bounded queue backpressure",
                    labels={"reason": "queue_full"},
                )

        depth = q.qsize()
        if depth > self.stats.max_queue_depth:
            self.stats.max_queue_depth = depth
        self.stats.accepted_batches += 1
        registry.set_gauge("edgestream_ingestion_queue_depth", "Current queued telemetry items", float(depth))
        registry.inc(
            "edgestream_ingestion_batches_total",
            "Telemetry batches received",
            labels={"source": source, "status": "partial" if dropped else "ok"},
        )
        return accepted, dropped

    def _write_grouped(self, batch: list[tuple[str, dict[str, Any]]]) -> None:
        if not batch:
            return
        storage = get_storage()
        tel_items = [item for kind, item in batch if kind == "telemetry"]
        host_items = [item for kind, item in batch if kind == "host"]
        mtx_items = [item for kind, item in batch if kind == "mediamtx"]
        turn_items = [item for kind, item in batch if kind == "coturn"]
        ngx_items = [item for kind, item in batch if kind == "nginx"]
        eval_items = [item for kind, item in batch if kind == "model_eval"]

        t0 = time.perf_counter()
        with start_span("storage.write_batch", attributes={"batch.size": len(batch)}):
            if tel_items:
                res = storage.write_telemetry_batch(tel_items)
                self.stats.flushed_events += res["inserted"]
                self.stats.duplicates_skipped += res["duplicates"]
                if self._on_telemetry_flushed:
                    try:
                        self._on_telemetry_flushed(tel_items)
                    except Exception as exc:
                        logger.warning("Diagnostics hook error: %s", exc)
            if host_items:
                self.stats.flushed_events += storage.write_host_samples(host_items)
            if mtx_items:
                self.stats.flushed_events += storage.write_mediamtx_samples(mtx_items)
            if turn_items:
                self.stats.flushed_events += storage.write_coturn_samples(turn_items)
            if ngx_items:
                self.stats.flushed_events += storage.write_nginx_samples(ngx_items)
            if eval_items:
                storage.write_model_evaluations(eval_items)

        db_ms = (time.perf_counter() - t0) * 1000.0
        self.stats.last_flush_at = time.time()
        registry.observe("edgestream_db_write_latency_ms", "Database batch write latency in ms", db_ms)

    async def flush_now(self) -> int:
        """Drain all queued items immediately in batches (safe for tests and shutdown)."""
        q = self._ensure_queue()
        total = 0
        while not q.empty():
            chunk: list[tuple[str, dict[str, Any]]] = []
            while len(chunk) < config.INGEST_BATCH_MAX_ITEMS and not q.empty():
                chunk.append(q.get_nowait())
            if chunk:
                await asyncio.to_thread(self._write_grouped, chunk)
                total += len(chunk)
        registry.set_gauge("edgestream_ingestion_queue_depth", "Current queued telemetry items", float(q.qsize()))
        return total

    async def _worker_loop(self) -> None:
        q = self._ensure_queue()
        flush_s = max(0.05, config.INGEST_BATCH_FLUSH_MS / 1000.0)
        while self._running:
            try:
                first = await asyncio.wait_for(q.get(), timeout=flush_s)
                batch = [first]
                while len(batch) < config.INGEST_BATCH_MAX_ITEMS and not q.empty():
                    batch.append(q.get_nowait())
                await asyncio.to_thread(self._write_grouped, batch)
                registry.set_gauge("edgestream_ingestion_queue_depth", "Current queued telemetry items", float(q.qsize()))
            except asyncio.TimeoutError:
                continue
            except asyncio.CancelledError:
                break
            except Exception as exc:
                logger.warning("Ingestion worker flush error: %s", exc)

    def health_snapshot(self) -> dict[str, Any]:
        now = time.monotonic()
        cutoff = now - 10.0
        eps = sum(1 for ts in list(self.stats.event_timestamps) if ts >= cutoff) / 10.0
        return {
            "queue_depth": self.queue_depth(),
            "queue_capacity": self.maxsize,
            "max_queue_depth": self.stats.max_queue_depth,
            "accepted_batches": self.stats.accepted_batches,
            "accepted_events": self.stats.accepted_events,
            "flushed_events": self.stats.flushed_events,
            "duplicates_skipped": self.stats.duplicates_skipped,
            "dropped_events": self.stats.dropped_events,
            "events_per_sec": round(eps, 2),
            "latencies": registry.latency_summary(),
        }


telemetry_pipeline = BoundedTelemetryPipeline()
