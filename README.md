# EdgeStream AI

A distributed video-on-demand and live WebRTC streaming platform demonstrating:
- Ephemeral live camera/microphone broadcasting via WebRTC WHIP/WHEP (`MediaMTX` + `Coturn` TURN fallback)
- Distributed VOD video delivery with Nginx edge caching (HLS segment caching + no-cache live signaling)
- Adaptive Bitrate Streaming via `hls.js` for uploaded VODs
- AI-based buffering prediction using `scikit-learn`
- Tailscale support for cross-network Origin ↔ Edge ↔ AI communication

> **Security Notice:** Admin upload, video deletion, and live-control endpoints (`/admin/*`, `/static/admin.html`) remain **unauthenticated**. Restrict access at your firewall, Tailscale ACLs, or reverse proxy before exposing the edge site publicly.

---

## Network & Deployment Topology

Instead of hard-coded `10.1.x` / `192.168.1.x` addresses, configuration is centralized via environment files (`edge-server/.env` and `origin-server/.env`) and same-origin HTTPS paths:

- **Origin Server (`origin-server/`, port `8000`):** FastAPI + SQLite + FFmpeg VOD transcoding + live session state & MediaMTX auth/reconciliation.
- **Edge Server (`edge-server/`, ports `80/443`, `8189/udp+tcp`, `3478/udp+tcp`, `5349/tcp`, `49152-49200/udp`):** Nginx HTTPS reverse proxy + MediaMTX (`bluenviron/mediamtx:1.12.0`) + Coturn (`coturn/coturn:4.6.2-r13-alpine`).
- **AI & Monitoring Server (`ai-monitoring-server/`, port `8001`):** Optional VOD telemetry ingestion & buffering risk prediction (proxied via `/ai/` on Edge HTTPS to avoid mixed content).

See [`edge-server/README.md`](edge-server/README.md) for DNS/TLS setup, port forwarding, TURN configuration, startup order, Tailscale setup (`scripts/setup-tailscale.ps1` / `.sh`), and browser smoke checks.

---

## Quick Start

### Laptop A — Origin Server

```powershell
# 1. Install FFmpeg — download from https://www.gyan.dev/ffmpeg/builds/
# 2. Extract to C:\ffmpeg\ and add C:\ffmpeg\bin to system PATH
# 3. Verify: ffmpeg -version

cd D:\Edgestream\origin-server
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt

# Copy viewer frontend into static directory
xcopy /E /I ..\viewer-frontend ..\origin-server\static\viewer

# Start server
uvicorn app.main:app --host 0.0.0.0 --port 8000
```

Admin UI:     http://192.168.1.10:8000/static/admin.html
Viewer UI:    http://192.168.1.20/static/viewer/index.html

### Laptop B — Edge Server

See `edge-server/README.md` for platform-specific Nginx setup.

### Laptop C — AI & Monitoring Server

```powershell
cd D:\Edgestream\ai-monitoring-server
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
uvicorn app.main:app --host 0.0.0.0 --port 8001
```

Dashboard:    http://192.168.1.30:8001/dashboard

---

## Project Structure

```
EdgeStream-AI/
├── origin-server/      # Laptop A — FastAPI + FFmpeg
├── edge-server/        # Laptop B — Nginx config
├── ai-monitoring-server/ # Laptop C — FastAPI + scikit-learn
├── viewer-frontend/    # Browser UI (served from Laptop A)
├── experiments/        # Experiment scripts and results
└── README.md
```

---

## Development Status

| Phase | Description                  | Status      |
|-------|------------------------------|-------------|
| 1     | Environment Setup            | ✅ Complete  |
| 2     | Origin Server                | ✅ Complete  |
| 3     | Edge Server                  | ✅ Complete  |
| 4     | Viewer Frontend              | ✅ Complete  |
| 5     | AI & Monitoring Server       | ✅ Complete  |
| 6     | Data Collection & Training   | 🟡 Pipeline complete; real LAN data pending |
| 7     | Experiments                  | ⬜ Pending (must use measured LAN results) |
| 8     | Demo Preparation             | ⬜ Pending   |

## Data integrity note

The repository includes a synthetic-data generator only to verify the training
pipeline and dashboard. It is not experimental evidence. `scripts/train.py`
excludes `synth-` sessions by default; train a reportable model only after
collecting controlled LAN playback sessions. Use `--include-synthetic` solely
for a UI or pipeline dry run.
