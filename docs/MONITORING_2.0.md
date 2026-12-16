# EdgeStream AI Monitoring 2.0 — Observability & Intelligent Diagnostics Platform

## 1. Architecture & Component Diagram (Deliverable K.1)

```mermaid
flowchart LR
    subgraph Clients["Browser Telemetry (Non-blocking, Explicit Nulls)"]
        PUB["Broadcaster (admin.html + webrtc_client.js)\n1s WebRTC getStats() -> 2s batch"]
        VIEW["Viewer (player.js + metrics.js)\n1s Live WebRTC -> 2s batch | 5s VOD/HLS"]
    end

    subgraph EdgeNode["Edge Node (Nginx + MediaMTX + Coturn)"]
        NGX["Nginx HTTPS Proxy\nJSON access logs (rt, urt, ustatus)\nBlocks public /internal/, /metrics/prometheus, /v2/infra/"]
        MTX["MediaMTX\n:8889/:8189 WebRTC | :8888 Live HLS\nPrivate :9997 API & :9998 Prometheus"]
        TURN["Coturn\n:3478 STUN/TURN | 40000-40048/udp relays"]
        EHOST["host_collector.py\nCPU/RAM/Disk/NIC + docker ps -> /v2/infra/host"]
    end

    subgraph OriginNode["Origin Node"]
        ORG["FastAPI Origin (:8000)\nVOD Catalog, Live Control, /config/client"]
        OHOST["host_collector.py\nCPU/RAM/Disk/NIC -> /v2/infra/host"]
    end

    subgraph AINode["AI Monitoring 2.0 Server (:8001)"]
        SEC["Security & Tracing\nHMAC Session Tokens | Sliding Rate Limit | OTel W3C traceparent"]
        PIPE["Bounded Async Queue (maxsize=2048)\nBatched Flush (250ms / 64 items)"]
        STORE["Storage Abstraction\nSQLite WAL (v2 schema) / Postgres+TimescaleDB Ready"]
        COL["Infra Collectors (3s poll)\nMediaMTX :9998/:9997 | Coturn UDP STUN + logs | Nginx logs | Local Host"]
        DIAG["4-Subsystem Diagnostics Engine\n1. Anomaly (EWMA/MAD) 2. Cross-Layer RCA\n3. Task-Separated Risk Predictor 4. Recommender + Incidents"]
        OUT["Exporters & NOC Console\nGET /v2/stream (SSE ~1.5s) | GET /v2/overview\nGET /metrics/prometheus (private/token) | 10-Panel NOC UI"]
    end

    PUB -->|POST /v2/telemetry/batch| SEC
    VIEW -->|POST /v2/telemetry/batch| SEC
    VIEW -.->|VOD risk /metrics/ingest| SEC
    EHOST --> SEC
    OHOST --> SEC
    NGX -->|Private proxy /ai/*| SEC
    SEC --> PIPE --> STORE
    COL --> PIPE
    COL --> DIAG
    PIPE -->|On batch flush| DIAG --> STORE
    ORG -->|Health probe| COL
    MTX -->|Private :9998/:9997| COL
    TURN -->|UDP 3478 STUN + logs| COL
    NGX -->|Structured JSON access.log| COL
    STORE --> OUT
    DIAG --> OUT
```

## 2. Telemetry v2 Schema & Versioning Strategy (Deliverable K.3)

- **Envelope (`schema_version = "2.0"`):**
  - `POST /v2/telemetry/batch` accepts `{ schema_version, sent_at, samples: TelemetrySampleV2[] }` (1 to 256 samples per request).
  - Unversioned v1 payloads continue to work uninterrupted at `POST /metrics/ingest` and `POST /metrics/disconnect`.
- **Missing Value Policy:** Unavailable browser WebRTC statistics (e.g., `jitterBufferTargetDelay`, `audioConcealmentPct`, `availableOutgoingBitrate`, unestablished RTT) MUST stay explicitly `null` across client collection, ingestion API validation, SQLite persistence, and UI charts — never coerced to `0`.
- **Counter Delta Policy:** Cumulative RTP counters (`bytesReceived`, `bytesSent`, `packetsReceived`, `packetsLost`, `nackCount`, `packetsDiscarded`, `framesDecoded`, `framesRendered`, `framesDropped`, `freezeCount`, `totalFreezesDuration`, `concealedSamples`) are tracked per-SSRC via `Map<ssrcKey, baseline>` (`metrics.js` and `webrtc_client.js`), yielding `null` on counter wrap/reset or zero denominator.
- **Deduplication:** Unique partial SQLite index `idx_telv2_dedup` on `telemetry_samples_v2 (session_id, role, seq_no) WHERE seq_no > 0` idempotently drops duplicate sequence retries.

## 3. Storage & Database Migrations (Deliverable K.5)

- `ai-monitoring-server/app/database.py` tracks schema versions in `schema_migrations` (`SCHEMA_VERSION = 2`) with idempotent `CREATE TABLE IF NOT EXISTS` migrations and SQLite WAL tuning (`journal_mode=WAL`, `synchronous=NORMAL`, `busy_timeout=5000`, `temp_store=MEMORY`, `cache_size=-16000`).
- **v2 Tables:** `broadcaster_sessions`, `telemetry_samples_v2`, `host_metrics`, `mediamtx_metrics`, `coturn_metrics`, `nginx_metrics`, `incidents`, `model_evaluations`.
- **PostgreSQL / TimescaleDB Path:** `app/storage/base.py` defines `TelemetryStorage`; setting `DATABASE_URL=postgresql://...` activates `app/storage/postgres_store.py` (with hypertable DDL included).
- **Retention:** Configured via `METRICS_RETENTION_DAYS` (`30` days default); background maintenance prunes aged telemetry, infra snapshots, evaluation logs, and resolved incidents cleanly.

## 4. Deployment Configuration (Deliverable K.9)

### Edge Server (`edge-server/`)
- `mediamtx.yml`: Enables private Prometheus exporter (`metrics: yes`, `metricsAddress: :9998`) alongside `api: yes` (`:9997`).
- `docker-compose.yml`: Maps `"${MEDIAMTX_API_BIND:-127.0.0.1}:${MEDIAMTX_METRICS_PORT:-9998}:9998/tcp"` on loopback or Tailscale IP only.
- `nginx.conf` & `templates/edgestream.conf.template`:
  - Structured JSON `edgestream_log` logging `$request_time`, `$upstream_response_time`, `$upstream_status`, `$upstream_addr`, `$status`, `$body_bytes_sent`, `$request_uri`.
  - Blocks public external access (`403`) to `/internal/`, `/ai/metrics/prometheus`, and `/ai/v2/infra/`.
  - Dedicated SSE location `/ai/v2/stream` (`proxy_buffering off`, `proxy_read_timeout 3600s`).

### Cross-Platform Host Agent (Run on Origin, Edge, and AI Hosts)
```powershell
python -m app.collectors.host_collector --ai-url http://<AI_TAILSCALE_IP>:8001 --host-id edge-host --role edge --interval 3
```
Optionally supply `--token <AI_INFRA_TOKEN>` or set `AI_INFRA_TOKEN` when deploying across untrusted networks.

## 5. Before / After Performance Measurements (Deliverable K.11)

All measurements below are from local reproducible runs on `experiments/network_tests/load_test_monitoring_v2.py` (synthetic telemetry payloads):

| Benchmark Run | Configuration | Throughput | Client HTTP p50/p95/p99 | Server Handler p50/p95/p99 | DB Flush p50/p95/p99 | Queue Max / Dropped | CPU / RSS |
|---|---|---|---|---|---|---|---|
| Before hot-path optimization | 120 batches x 10, conc=12 | 42.2 events/s | 1347.7 / 1970.4 / 1979.6 ms | 83.14 / 272.79 / 398.80 ms | 688.78 / 2107.64 / 2222.22 ms | 1824 / 0 | 60% CPU |
| After calibration cache & in-memory host lookup (burst) | 120 batches x 10, conc=12 | 508.5 events/s | 30.66 / 43.98 / 49.42 ms | 0.40 / 0.74 / 5.14 ms | 133.25 / 203.65 / 304.76 ms | 2048 / 160 | 62% CPU |
| Steady concurrent run (zero drops) | 80 batches x 10, conc=8 | 313.5 events/s | 30.34 / 49.77 / 55.69 ms | 0.49 / 2.09 / 18.61 ms | 193.39 / 220.58 / 223.45 ms | 1408 / 0 | 53% CPU / 105.21 MB |

## 6. Known Limitations & Future Scaling Recommendations (Deliverable K.12)

1. **Calibration Governance:** `live_webrtc_risk` outputs uncalibrated heuristic risk scores (`calibrated=False`) until >=30 ground-truth reconciled session outcome samples produce empirical `ECE < 0.08`. Collect production impairment labels before deploying Platt/isotonic calibration or supervised gradient-boosted live models.
2. **PostgreSQL + TimescaleDB Migration:** SQLite WAL handles hundreds of telemetry events/second smoothly on one monitoring node, but write concurrency saturates around 1 writer thread. Above ~1,000 events/s sustained or multiple AI workers, set `DATABASE_URL` and complete the async `psycopg` pool methods in `app/storage/postgres_store.py`.
3. **Coturn Allocation Metrics Without Log Mount:** When running AI Monitoring on a separate host from Coturn without Docker log sharing/shipping, `CoturnCollector` measures real UDP STUN RTT/reachability; full allocation & auth-failure telemetry requires running Coturn log shipping to `NGINX_LOG_PATH`/`COTURN_LOG_PATH` or pushing via `/v2/infra/coturn`.
4. **Telemetry HMAC Auth in Browser Prototype:** `REQUIRE_TELEMETRY_AUTH` defaults to `false` to match Origin's unauthenticated prototype mode; enable `REQUIRE_TELEMETRY_AUTH=true` with a shared `AI_TELEMETRY_SECRET` and mint session-scoped tokens via `/v2/telemetry/token` when exposing endpoints beyond a private tailnet.
