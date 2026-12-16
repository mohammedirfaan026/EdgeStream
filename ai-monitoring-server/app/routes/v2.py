"""
v2.py — EdgeStream AI Monitoring 2.0 API & Real-Time SSE Streaming Routes.

Provides:
- Batched v2 telemetry ingestion with schema validation, deduplication, rate limiting & auth
- Ephemeral HMAC telemetry token minting
- Private infrastructure ingestion (/v2/infra/host, /nginx, /coturn)
- Complete NOC overview (/v2/overview), Session drill-down (/v2/sessions/{id}/timeline)
- Incident list & lifecycle transitions (/v2/incidents)
- Model governance & prediction reconciliation (/v2/models/governance, /reconcile)
- Low-cardinality Prometheus exposition (/metrics/prometheus)
- OpenTelemetry trace ring buffer (/v2/traces) & system health (/v2/system/health)
- Server-Sent Events live stream (/v2/stream)
"""
from __future__ import annotations

import asyncio
import json
import time
import uuid
from typing import Any, Literal, Optional

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import PlainTextResponse, StreamingResponse
from pydantic import BaseModel, Field

from app import config
from app.database import get_connection
from app.diagnostics import diagnostics_engine
from app.monitoring.analyzer import build_dashboard_data
from app.observability.metrics_registry import compute_percentiles, registry
from app.observability.pipeline import telemetry_pipeline
from app.observability.tracing import get_recent_traces
from app.security import (
    ingest_rate_limiter,
    issue_session_token,
    require_admin_token,
    require_private_or_infra_token,
    verify_telemetry_ingest_auth,
)
from app.storage import get_storage
from app.storage.sqlite_store import utc_iso

router = APIRouter(tags=["Monitoring v2"])


# ── Pydantic v2 Telemetry Schemas ────────────────────────────────────────────


class TelemetrySampleV2(BaseModel):
    session_id: Optional[str] = Field(default=None, max_length=128)
    role: Optional[Literal["viewer", "broadcaster"]] = None
    seq_no: int = Field(default=0, ge=0)
    event_id: Optional[str] = Field(default=None, max_length=128)
    recorded_at: Optional[str] = None
    event_type: Optional[str] = Field(default=None, max_length=64)

    video_id: Optional[str] = Field(default=None, max_length=128)
    video_title: Optional[str] = Field(default=None, max_length=256)
    stream_mode: Optional[str] = Field(default="live-webrtc", max_length=32)
    transport: Optional[str] = Field(default="webrtc", max_length=32)
    quality_profile: Optional[str] = Field(default=None, max_length=32)

    ice_path: Optional[str] = Field(default=None, max_length=32)
    ice_candidate_type: Optional[str] = Field(default=None, max_length=32)
    selected_pair_id: Optional[str] = Field(default=None, max_length=64)
    connection_state: Optional[str] = Field(default=None, max_length=32)
    conn_estab_ms: Optional[float] = Field(default=None, ge=0.0)
    startup_time_ms: Optional[float] = Field(default=None, ge=0.0)
    ice_restarts: Optional[int] = Field(default=None, ge=0)
    ice_failures: Optional[int] = Field(default=None, ge=0)

    resolution: Optional[str] = Field(default=None, max_length=32)
    fps: Optional[float] = Field(default=None, ge=0.0, le=240.0)
    bitrate_kbps: Optional[float] = Field(default=None, ge=0.0)
    audio_bitrate_kbps: Optional[float] = Field(default=None, ge=0.0)
    outgoing_bitrate_kbps: Optional[float] = Field(default=None, ge=0.0)
    available_bw_kbps: Optional[float] = Field(default=None, ge=0.0)

    packet_loss_pct: Optional[float] = Field(default=None, ge=0.0, le=100.0)
    retransmissions_delta: Optional[int] = Field(default=None, ge=0)
    nack_delta: Optional[int] = Field(default=None, ge=0)
    packets_discarded_delta: Optional[int] = Field(default=None, ge=0)
    rtt_ms: Optional[float] = Field(default=None, ge=0.0)
    jitter_ms: Optional[float] = Field(default=None, ge=0.0)
    jitter_buffer_delay_ms: Optional[float] = Field(default=None, ge=0.0)
    jitter_buffer_target_ms: Optional[float] = Field(default=None, ge=0.0)

    frames_captured_delta: Optional[int] = Field(default=None, ge=0)
    frames_encoded_delta: Optional[int] = Field(default=None, ge=0)
    frames_sent_delta: Optional[int] = Field(default=None, ge=0)
    frames_decoded_delta: Optional[int] = Field(default=None, ge=0)
    frames_rendered_delta: Optional[int] = Field(default=None, ge=0)
    dropped_frames_delta: Optional[int] = Field(default=None, ge=0)

    freeze_count_delta: Optional[int] = Field(default=None, ge=0)
    freeze_duration_ms: Optional[float] = Field(default=None, ge=0.0)
    audio_concealment_pct: Optional[float] = Field(default=None, ge=0.0, le=100.0)
    encoding_delay_ms: Optional[float] = Field(default=None, ge=0.0)
    quality_limitation: Optional[str] = Field(default=None, max_length=32)
    buffering_duration_ms: Optional[float] = Field(default=None, ge=0.0)
    live_edge_latency_ms: Optional[float] = Field(default=None, ge=0.0)

    is_buffering: bool = False
    is_paused: bool = False
    diagnosis_code: Optional[str] = Field(default=None, max_length=64)
    risk_score: Optional[float] = Field(default=None, ge=0.0, le=1.0)
    is_synthetic: bool = False

    device_type: Optional[str] = Field(default=None, max_length=32)
    device_os: Optional[str] = Field(default=None, max_length=64)
    browser: Optional[str] = Field(default=None, max_length=64)
    delivery_method: Optional[str] = Field(default=None, max_length=64)
    buffer_duration_s: Optional[float] = Field(default=None, ge=0.0)
    dl_speed_kbps: Optional[float] = Field(default=None, ge=0.0)
    dl_time_ms: Optional[float] = Field(default=None, ge=0.0)
    playback_time_s: Optional[float] = Field(default=None, ge=0.0)
    quality_level: Optional[str] = Field(default=None, max_length=32)
    cache_status: Optional[str] = Field(default=None, max_length=32)
    extra_metrics: dict[str, Any] = Field(default_factory=dict)


class TelemetryBatchPayload(BaseModel):
    schema_version: str = Field(default="2.0", max_length=16)
    session_id: Optional[str] = Field(default=None, max_length=128)
    role: Optional[Literal["viewer", "broadcaster"]] = None
    sent_at: Optional[str] = None
    samples: list[TelemetrySampleV2] = Field(..., min_length=1, max_length=256)


class TelemetryTokenRequest(BaseModel):
    session_id: str = Field(..., min_length=2, max_length=128)
    role: Literal["viewer", "broadcaster"] = "viewer"
    ttl_s: Optional[int] = Field(default=None, ge=30, le=86400)


class IncidentTransitionPayload(BaseModel):
    status: Literal["detected", "investigating", "degraded", "resolved"]
    action_note: Optional[str] = Field(default=None, max_length=500)


class HostInfraPayload(BaseModel):
    host_id: str = Field(..., min_length=1, max_length=64)
    hostname: Optional[str] = None
    os_name: Optional[str] = None
    role: Literal["origin", "edge", "ai", "worker", "unknown"] = "unknown"
    recorded_at: Optional[str] = None
    cpu_pct: Optional[float] = Field(default=None, ge=0.0, le=100.0)
    ram_used_mb: Optional[float] = Field(default=None, ge=0.0)
    ram_total_mb: Optional[float] = Field(default=None, ge=0.0)
    ram_pct: Optional[float] = Field(default=None, ge=0.0, le=100.0)
    disk_used_pct: Optional[float] = Field(default=None, ge=0.0, le=100.0)
    disk_read_kbps: Optional[float] = Field(default=None, ge=0.0)
    disk_write_kbps: Optional[float] = Field(default=None, ge=0.0)
    net_rx_kbps: Optional[float] = Field(default=None, ge=0.0)
    net_tx_kbps: Optional[float] = Field(default=None, ge=0.0)
    net_err_delta: Optional[int] = Field(default=None, ge=0)
    net_drop_delta: Optional[int] = Field(default=None, ge=0)
    uptime_s: Optional[int] = Field(default=None, ge=0)
    docker_containers: list[dict[str, Any]] = Field(default_factory=list)
    process_stats: dict[str, Any] = Field(default_factory=dict)


# ── Helpers ──────────────────────────────────────────────────────────────────


def _evaluate_and_enrich_samples(items: list[dict[str, Any]], hosts: dict[str, Any]) -> list[dict[str, Any]]:
    """Attach task-separated predictive risk scores and queue auditable model_evaluations entries."""
    first_host = next(iter(hosts.values()), None)
    eval_rows: list[dict[str, Any]] = []
    for item in items:
        mode = str(item.get("stream_mode") or "live-webrtc").lower()
        if mode == "vod":
            pred = diagnostics_engine.predictor.predict_vod_buffering(item["session_id"], item)
        else:
            pred = diagnostics_engine.predictor.predict_live_webrtc_risk(
                item, host_sample=first_host, record_audit=False
            )
        if item.get("risk_score") is None:
            item["risk_score"] = pred["risk_score"]
        eval_rows.append(
            {
                "prediction_id": f"pred-{uuid.uuid4().hex[:12]}",
                "session_id": item["session_id"],
                "task": pred["task"],
                "model_version": pred["model_version"],
                "predicted_at": item.get("recorded_at") or utc_iso(),
                "risk_score": pred["risk_score"],
                "calibrated": pred["calibrated"],
                "predicted_label": 1 if (pred.get("impending_freeze") or pred.get("predicted_label")) else 0,
                "diagnosed_cause": item.get("diagnosis_code"),
                "latency_ms": pred["latency_ms"],
                "features": {
                    "packet_loss_pct": item.get("packet_loss_pct"),
                    "rtt_ms": item.get("rtt_ms"),
                    "jitter_ms": item.get("jitter_ms"),
                    "bitrate_kbps": item.get("bitrate_kbps"),
                },
            }
        )
    if eval_rows:
        telemetry_pipeline.enqueue("model_eval", eval_rows, source="predictor")
    return items


def run_diagnostics_on_flushed_batch(telemetry_items: list[dict[str, Any]]) -> None:
    """Pipeline hook called after telemetry items flush to SQLite/storage."""
    if not telemetry_items:
        return
    diagnostics_engine.process_telemetry_batch(telemetry_items)


telemetry_pipeline.set_telemetry_hook(run_diagnostics_on_flushed_batch)


def _metric_percentiles(samples: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    metrics_meta = {
        "bitrate_kbps": ("kbps", "WebRTC/HLS media bitrate"),
        "packet_loss_pct": ("%", "Interval delta RTP packet loss percentage"),
        "rtt_ms": ("ms", "ICE candidate pair round-trip time"),
        "jitter_ms": ("ms", "RTP inter-arrival jitter"),
        "jitter_buffer_delay_ms": ("ms", "Receiver jitter buffer emitted delay"),
        "fps": ("fps", "Decoded/encoded video frames per second"),
        "dropped_frames_delta": ("frames", "Interval dropped frames"),
        "freeze_duration_ms": ("ms", "Video freeze duration in interval"),
        "encoding_delay_ms": ("ms", "Broadcaster totalEncodeTime / framesEncoded"),
        "buffering_duration_ms": ("ms", "Stall / buffering duration"),
    }
    out: dict[str, dict[str, Any]] = {}
    for field_name, (unit, desc) in metrics_meta.items():
        vals = [float(s[field_name]) for s in samples if s.get(field_name) is not None]
        pct = compute_percentiles(vals)
        out[field_name] = {
            **pct,
            "unit": unit,
            "description": desc,
            "latest": round(vals[-1], 2) if vals else None,
        }
    return out


def _rate_limiter_snapshot() -> dict[str, Any]:
    return {
        "max_per_min": ingest_rate_limiter.max_per_min,
        "burst": ingest_rate_limiter.burst,
        "rejected_count": ingest_rate_limiter.rejected_count,
    }


async def assemble_v2_overview(minutes: int = 15, include_synthetic: bool = False) -> dict[str, Any]:
    storage = get_storage()
    with get_connection() as conn:
        base_v1 = build_dashboard_data(conn, include_synthetic=include_synthetic)
    broadcasters = storage.list_active_broadcasters(timeout_s=config.BROADCASTER_TIMEOUT_S)
    samples = storage.get_recent_telemetry(minutes=minutes, limit=240)
    viewer_samples = [s for s in samples if s.get("role") != "broadcaster"]
    bcast_samples = [s for s in samples if s.get("role") == "broadcaster"]
    hosts_data = storage.list_recent_hosts(minutes=minutes, limit_per_host=60)
    infra = storage.get_latest_infra(minutes=minutes, limit=60)
    incidents = storage.list_incidents(limit=60)
    active_incidents = [i for i in incidents if i.get("status") != "resolved"]

    ice_counts: dict[str, int] = {"direct": 0, "stun": 0, "turn_relay": 0, "hls": 0, "unknown": 0}
    seen_sids: dict[str, dict[str, Any]] = {}
    for s in viewer_samples:
        seen_sids[s["session_id"]] = s
    for _, s in seen_sids.items():
        tr = str(s.get("transport") or "").lower()
        cand = str(s.get("ice_candidate_type") or s.get("ice_path") or "").lower()
        if tr == "hls" or "hls" in str(s.get("stream_mode") or ""):
            ice_counts["hls"] += 1
        elif cand in {"relay", "turn", "turn_relay"}:
            ice_counts["turn_relay"] += 1
        elif cand in {"srflx", "prflx", "stun"}:
            ice_counts["stun"] += 1
        elif cand in {"host", "direct"}:
            ice_counts["direct"] += 1
        else:
            ice_counts["unknown"] += 1

    registry.set_gauge("edgestream_active_viewers", "Currently tracked viewer sessions", float(len(base_v1.get("devices") or [])))
    registry.set_gauge("edgestream_active_broadcasters", "Currently active live broadcasters", float(len(broadcasters)))
    registry.set_gauge("edgestream_incidents_active", "Currently unresolved incidents", float(len(active_incidents)))

    return {
        "schema_version": "2.0",
        "generated_at": utc_iso(),
        "provenance": {
            "missing_value_policy": "explicit_null (unavailable WebRTC stats never reported as 0)",
            "counter_policy": "per-SSRC interval deltas with reset protection",
            "live_sampling_interval_ms": 1000,
            "live_batch_submit_ms": 2000,
        },
        "v1_summary": base_v1.get("summary") or {},
        "infrastructure": {
            **base_v1.get("infrastructure", {}),
            "mediamtx": infra["mediamtx"],
            "coturn": infra["coturn"],
            "nginx": infra["nginx"],
            "hosts": hosts_data["hosts"],
            "host_series": hosts_data["series"],
        },
        "diagnostics": diagnostics_engine.get_snapshot(),
        "broadcasters": broadcasters,
        "broadcaster_series": bcast_samples[-90:],
        "devices": base_v1.get("devices") or [],
        "viewer_series": viewer_samples[-150:],
        "percentiles": {
            "viewer": _metric_percentiles(viewer_samples),
            "broadcaster": _metric_percentiles(bcast_samples),
        },
        "ice_intelligence": {
            "path_distribution": ice_counts,
            "latest_viewer_sessions": list(seen_sids.values())[:30],
        },
        "incidents": incidents,
        "active_incidents_count": len(active_incidents),
        "governance": storage.get_governance_summary(minutes=max(minutes, 60)),
        "system_health": {
            "pipeline": telemetry_pipeline.health_snapshot(),
            "rate_limiter": _rate_limiter_snapshot(),
            "latencies": registry.latency_summary(),
            "retention_days": config.RETENTION_DAYS,
            "telemetry_auth_required": config.REQUIRE_TELEMETRY_AUTH,
        },
        "ai_summary": base_v1.get("ai_summary") or {},
    }


# ── Endpoints ────────────────────────────────────────────────────────────────


@router.post("/v2/telemetry/token")
async def mint_telemetry_token(payload: TelemetryTokenRequest, request: Request):
    """Issue a short-lived HMAC token scoped to a session_id and role."""
    if config.AI_ADMIN_TOKEN:
        require_admin_token(request)
    token_info = issue_session_token(payload.session_id, payload.role, ttl_s=payload.ttl_s)
    return {
        "session_id": payload.session_id,
        "role": payload.role,
        **token_info,
    }


@router.post("/v2/telemetry/batch")
async def ingest_telemetry_batch(
    payload: TelemetryBatchPayload,
    request: Request,
    flush: bool = Query(default=False, description="Force immediate flush to SQLite before responding"),
):
    """Batched, schema-validated telemetry intake (supports both broadcaster & viewer streams)."""
    t0 = time.perf_counter()
    client_ip = request.client.host if request.client else "127.0.0.1"
    if not ingest_rate_limiter.allow(client_ip):
        registry.inc("edgestream_rate_limited_total", "Rate limited telemetry requests")
        raise HTTPException(status_code=429, detail="Telemetry ingestion rate limit exceeded")

    raw_items: list[dict[str, Any]] = []
    now_iso = utc_iso()
    for s in payload.samples:
        d = s.model_dump()
        d["session_id"] = (d.get("session_id") or payload.session_id or "").strip()
        if len(d["session_id"]) < 2:
            raise HTTPException(status_code=422, detail="Each telemetry sample requires a valid session_id (>=2 chars).")
        d["role"] = d.get("role") or payload.role or "viewer"
        if not d.get("recorded_at"):
            d["recorded_at"] = payload.sent_at or now_iso
        raw_items.append(d)

    session_ids = [item["session_id"] for item in raw_items]
    verify_telemetry_ingest_auth(request, session_ids=session_ids)

    snap_hosts = diagnostics_engine.get_snapshot().get("hosts") or []
    hosts = {str(h.get("host_id") or i): h for i, h in enumerate(snap_hosts)}

    enriched = _evaluate_and_enrich_samples(raw_items, hosts=hosts)
    accepted, dropped = telemetry_pipeline.enqueue("telemetry", enriched, source="api_v2")
    registry.inc("edgestream_telemetry_batches_total", "Telemetry v2 batches received")

    flushed_now = False
    if flush or not telemetry_pipeline._running:
        await telemetry_pipeline.flush_now()
        flushed_now = True

    ing_ms = round((time.perf_counter() - t0) * 1000.0, 3)
    registry.observe("edgestream_ingestion_latency_ms", "Ingestion API handler latency in ms", ing_ms)
    latest_risk = enriched[-1].get("risk_score") if enriched else None

    return {
        "status": "accepted" if dropped == 0 else "partial_backpressure",
        "schema_version": payload.schema_version,
        "accepted": accepted,
        "dropped": dropped,
        "flushed_immediately": flushed_now,
        "queue_depth": telemetry_pipeline.queue_depth(),
        "ingestion_ms": ing_ms,
        "latest_risk_score": latest_risk,
    }


@router.post("/v2/infra/host")
async def ingest_host_infra(payload: HostInfraPayload, request: Request, flush: bool = Query(default=False)):
    """Receive host OS + Docker metrics from private Edge / Origin / AI host agents."""
    require_private_or_infra_token(request)
    item = payload.model_dump()
    if not item.get("recorded_at"):
        item["recorded_at"] = utc_iso()
    accepted, dropped = telemetry_pipeline.enqueue("host", [item], source="host_agent")
    diagnostics_engine.update_infra(host=item)
    if flush or not telemetry_pipeline._running:
        await telemetry_pipeline.flush_now()
    return {"accepted": accepted, "dropped": dropped}


@router.post("/v2/infra/nginx")
async def ingest_nginx_infra(payload: dict[str, Any], request: Request, flush: bool = Query(default=False)):
    require_private_or_infra_token(request)
    if not payload.get("recorded_at"):
        payload["recorded_at"] = utc_iso()
    accepted, dropped = telemetry_pipeline.enqueue("nginx", [payload], source="nginx_agent")
    diagnostics_engine.update_infra(nginx=payload)
    if flush or not telemetry_pipeline._running:
        await telemetry_pipeline.flush_now()
    return {"accepted": accepted, "dropped": dropped}


@router.post("/v2/infra/coturn")
async def ingest_coturn_infra(payload: dict[str, Any], request: Request, flush: bool = Query(default=False)):
    require_private_or_infra_token(request)
    if not payload.get("recorded_at"):
        payload["recorded_at"] = utc_iso()
    accepted, dropped = telemetry_pipeline.enqueue("coturn", [payload], source="coturn_agent")
    diagnostics_engine.update_infra(coturn=payload)
    if flush or not telemetry_pipeline._running:
        await telemetry_pipeline.flush_now()
    return {"accepted": accepted, "dropped": dropped}


@router.get("/v2/overview")
async def get_v2_overview(
    minutes: int = Query(default=15, ge=1, le=240),
    include_synthetic: bool = Query(default=False),
):
    """Comprehensive NOC 2.0 snapshot covering all 10 dashboard panels."""
    return await assemble_v2_overview(minutes=minutes, include_synthetic=include_synthetic)


@router.get("/v2/sessions/{session_id}/timeline")
async def get_session_timeline(session_id: str, limit: int = Query(default=180, ge=1, le=600)):
    """Drill-down endpoint: Session metadata + chronological metric timeline + linked incidents."""
    tl = get_storage().get_session_timeline(session_id=session_id, limit=limit)
    samples = tl.get("samples") or []
    tl["percentiles"] = _metric_percentiles(samples)
    if samples:
        hosts = get_storage().list_recent_hosts(minutes=5, limit_per_host=1).get("hosts", {})
        tl["latest_prediction"] = diagnostics_engine.predictor.predict_live_webrtc_risk(
            samples[-1], host_sample=next(iter(hosts.values()), None), record_audit=False
        )
    else:
        tl["latest_prediction"] = None
    return tl


@router.get("/v2/incidents")
async def list_v2_incidents(
    status: Optional[str] = Query(default=None),
    limit: int = Query(default=100, ge=1, le=500),
):
    return {"incidents": get_storage().list_incidents(status=status, limit=limit)}


@router.post("/v2/incidents/{incident_id}/status")
async def transition_v2_incident(
    incident_id: str, payload: IncidentTransitionPayload, request: Request
):
    require_admin_token(request)
    updated = diagnostics_engine.incidents.transition_status(
        incident_id=incident_id,
        new_status=payload.status,
        action_note=payload.action_note,
    )
    if not updated:
        raise HTTPException(status_code=404, detail="Incident not found")
    return updated


@router.get("/v2/models/governance")
async def get_model_governance(minutes: int = Query(default=60, ge=5, le=1440)):
    return get_storage().get_governance_summary(minutes=minutes)


@router.post("/v2/models/reconcile")
async def reconcile_models(request: Request, lookahead_s: int = Query(default=10, ge=2, le=120)):
    require_admin_token(request)
    updated = get_storage().reconcile_prediction_outcomes(lookahead_s=lookahead_s)
    return {"reconciled": updated}


@router.get("/v2/traces")
async def get_traces(limit: int = Query(default=50, ge=1, le=200)):
    return {"service_name": config.OTEL_SERVICE_NAME, "traces": get_recent_traces(limit=limit)}


@router.get("/v2/system/health")
async def get_v2_system_health():
    return {
        "status": "ok",
        "timestamp": utc_iso(),
        "pipeline": telemetry_pipeline.health_snapshot(),
        "rate_limiter": _rate_limiter_snapshot(),
        "latencies": registry.latency_summary(),
        "retention_days": config.RETENTION_DAYS,
    }


@router.get("/metrics/prometheus")
async def prometheus_metrics_endpoint(request: Request):
    """Low-cardinality Prometheus text exporter. Restricted to private networks or X-Infra-Token."""
    if not config.METRICS_ALLOW_PUBLIC:
        require_private_or_infra_token(request)
    h = telemetry_pipeline.health_snapshot()
    registry.set_gauge("edgestream_ingest_queue_depth", "Current async ingestion queue depth", float(h["queue_depth"]))
    return PlainTextResponse(
        content=registry.render_prometheus(),
        media_type="text/plain; version=0.0.4; charset=utf-8",
    )


@router.get("/v2/stream")
async def sse_dashboard_stream(request: Request):
    """Real-time Server-Sent Events stream pushing NOC snapshots every ~1.5s."""

    async def _gen():
        try:
            while True:
                if await request.is_disconnected():
                    break
                payload = await assemble_v2_overview(minutes=15)
                data_str = json.dumps(payload, default=str, separators=(",", ":"))
                yield f"event: snapshot\ndata: {data_str}\n\n"
                await asyncio.sleep(max(0.8, config.SSE_PUSH_INTERVAL_S))
        except asyncio.CancelledError:
            return

    return StreamingResponse(
        _gen(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )
