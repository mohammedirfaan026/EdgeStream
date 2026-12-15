# EdgeStream AI

Adaptive multi-bitrate video streaming (VOD HLS + low-latency Live WebRTC/HLS) with an Nginx caching edge layer and an AI-assisted Quality-of-Experience (QoE) monitoring dashboard.

---

## System Architecture

```text
  [ Publisher / Admin ] --(Upload / WHIP Live)--> [ Origin Server :8000 ]
                                                          |
                                          VOD HLS + API + Live MediaMTX
                                                          v
  [ Viewer Browser ] <---(HLS / WebRTC / Edge)--- [ Edge Server :80 / :443 ]
          |
          +-----(Live & VOD Playback Telemetry)--> [ AI Monitoring Server :8001 ]
                                                     - Live device & stream health
                                                     - Cache & pipeline analytics
                                                     - Buffering risk prediction
```

1. **Origin Server (`origin-server/`)**: FastAPI backend (port `8000`) with SQLite and FFmpeg. Handles video uploads, multi-bitrate adaptive HLS transcoding, video thumbnails, live stream state, and the Admin Studio (`origin-server/static/admin.html`).
2. **Edge Server (`edge-server/`)**: Nginx caching proxy + MediaMTX WebRTC/HLS media server + Coturn TURN server. Caches VOD manifests and segments to reduce Origin load, terminates HTTPS/Tailscale Funnel traffic, and relays WHIP/WHEP WebRTC signaling and `/live-hls/` live streams.
3. **Viewer Frontend (`viewer-frontend/`)**: Lightweight Daylight/Cinema web UI (`index.html`, `player.html`) with adaptive `hls.js` VOD playback, low-latency WebRTC live playback with automatic Live HLS fallback, and telemetry reporting (`js/metrics.js`). Synced into `origin-server/static/viewer/` by `origin-server/run.ps1`, and deployable standalone via `viewer-frontend/vercel.json`.
4. **AI Monitoring Server (`ai-monitoring-server/`)**: FastAPI backend (port `8001`) + SQLite + `scikit-learn` buffering predictor. Tracks connected devices, active streams, edge cache hit/miss ratios, and upstream Origin/Edge health (`app/monitoring/analyzer.py`), and presents plain-English health diagnostics on `/dashboard`.

---

## Quick Start

Copy and edit environment files first if running across separate hosts or Tailscale:
- Origin config: `origin-server/.env.example` -> `origin-server/.env`
- Edge config: `edge-server/.env.example` -> `edge-server/.env`
- Tailscale Funnel setup (optional public HTTPS ingress): `scripts/setup-tailscale.ps1` (Windows) or `scripts/setup-tailscale.sh` (Linux/macOS)

### 1. Origin Server (Port 8000)

```powershell
cd origin-server
.\.venv\Scripts\Activate.ps1
.\run.ps1
```

- Local Admin Studio: `http://localhost:8000/static/admin.html`
- Origin API docs: `http://localhost:8000/api/docs`
- Running `.\run.ps1` also syncs `viewer-frontend/` into `origin-server/static/viewer/`.

### 2. Edge Server (Port 80 / 443)

Run with Docker Compose (Nginx + MediaMTX + Coturn) or Windows native Nginx scripts. See [edge-server/README.md](edge-server/README.md) for setup details.

```powershell
cd edge-server
docker compose up -d
```

### 3. AI & Monitoring Server (Port 8001)

```powershell
cd ai-monitoring-server
.\.venv\Scripts\Activate.ps1
.\run.ps1
```

- Monitoring Dashboard: `http://localhost:8001/dashboard`
- Monitoring API docs: `http://localhost:8001/api/docs`

### Optional: Vercel Frontends

- `vercel.json` at repository root deploys the Admin UI (`origin-server/static/admin.html`) and WebRTC publisher helper.
- `viewer-frontend/vercel.json` deploys the public Viewer UI and proxies API, HLS, and WHIP/WHEP requests with `no-store` cache rules for live stream routes.

---

## Project Structure

```text
EdgeStream/
|-- origin-server/               # Origin API, FFmpeg HLS pipeline, Admin UI, synced viewer copy
|   |-- app/                     # FastAPI routes (admin, videos, live), DB, and media services
|   |-- static/admin.html        # Admin broadcast & VOD management console
|   |-- static/viewer/           # FastAPI-served copy synced from viewer-frontend/
|   `-- tests/                   # Origin & live streaming unit tests
|-- edge-server/                 # Nginx VOD cache, MediaMTX live broker, Coturn config
|   |-- conf/                    # Windows native Nginx config & MIME types
|   |-- templates/               # Docker nginx.conf envsubst template
|   |-- mediamtx.yml             # WHIP/WHEP + LL-HLS stream routing config
|   `-- *.ps1                    # Windows Edge start/stop/status/cache helper scripts
|-- viewer-frontend/             # Canonical Viewer UI source & Vercel proxy config
|-- ai-monitoring-server/        # Telemetry API, end-to-end analyzer, ML predictor, Dashboard UI
|   |-- app/monitoring/          # Event processor & plain-English QoE analyzer
|   |-- app/prediction/          # Feature extraction, event labeler, baseline & ML inference
|   |-- scripts/                 # Synthetic data generator, CSV exporter, offline model trainer
|   |-- static/                  # Minimalist end-to-end Monitoring Dashboard UI
|   `-- tests/                   # Prediction pipeline & monitoring analyzer unit tests
|-- experiments/                 # Cache hit-ratio test script, network throttling guide, AI evaluation
|-- scripts/                     # Tailscale Serve / Funnel configuration scripts
`-- THIRD_PARTY_NOTICES.md       # Attribution notices for bundled third-party libraries
```

---

## Running Tests & Training

Run unit tests for each backend from its directory:

```powershell
cd origin-server
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
```

```powershell
cd ai-monitoring-server
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
```

To train the buffering prediction classifier from collected or synthetic telemetry and evaluate it against the 2-second buffer baseline:

```powershell
cd ai-monitoring-server
.\.venv\Scripts\python.exe scripts\train.py
```

```powershell
cd experiments\ai_evaluation
..\..\ai-monitoring-server\.venv\Scripts\python.exe evaluate.py
```
