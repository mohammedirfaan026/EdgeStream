# Edge Server & Live Media Deployment

The `edge-server/` stack runs **Nginx** (HTTPS termination, VOD HLS disk cache, no-cache live signaling proxy), **MediaMTX** (`bluenviron/mediamtx:1.12.0`, WebRTC WHIP/WHEP), and **Coturn** (`coturn/coturn:4.6.2-r13-alpine`, STUN/TURN relay).

> **Security Notice — Unauthenticated Admin Endpoints:**
> Admin upload, video deletion, and live-broadcast control routes (`/admin/*` and `/static/admin.html`) currently have **no authentication**. If you expose the edge HTTPS site to the public Internet, anyone who can reach those routes can upload/delete VODs or start/stop live broadcasts. Restrict `/admin/*` and `/static/admin.html` at your firewall, VPN/Tailscale ACL, or reverse-proxy layer before exposing the site publicly.

---

## 1. Prerequisites: DNS, Public Hostname & TLS

Browser `getUserMedia()` (camera & microphone) and modern WebRTC require a **secure HTTPS context** on a real hostname:

1. **Public hostname & DNS:** Point an `A` / `AAAA` DNS record (for example, `stream.example.com`) to the Edge host's public IPv4/IPv6 address, and ensure NAT/firewall rules route traffic to the Edge host.
2. **TLS certificates:** Place `fullchain.pem` and `privkey.pem` (from Let's Encrypt / Certbot or your CA) in the directory configured by `TLS_CERT_DIR` (default `./certs`).
3. **Optional Tailscale backbone:** You can run Origin (`origin-server/`) and AI Monitoring (`ai-monitoring-server/`) on separate machines behind NAT and connect the Edge host to them over Tailscale (see [Tailscale Setup](#4-tailscale-setup)).
   - Note: `tailscale funnel` only proxies TCP/HTTPS and does **not** forward WebRTC/TURN UDP ports (`8189/udp`, `3478/udp`, `49152-49200/udp`). Public Internet viewers require a publicly reachable Edge host or VPS with those UDP/TCP ports open.

---

## 2. Required Ports & Firewall Rules

### Publicly Exposed (Edge Host)

| Port / Protocol | Service | Purpose |
|---|---|---|
| `80/tcp` | Nginx | Redirects HTTP to HTTPS (serves `/edge-health` locally) |
| `443/tcp` | Nginx | Public HTTPS site, VOD HLS delivery, WHIP/WHEP signaling (`/webrtc/`), live status (`/live/current`) |
| `8189/udp`, `8189/tcp` | MediaMTX | WebRTC ICE media transport (host/UDP/TCP) |
| `3478/udp`, `3478/tcp` | Coturn | STUN & TURN relay signaling/media |
| `5349/tcp` | Coturn | TURNS (TURN over TLS, enabled automatically when `TLS_CERT_DIR` certs are present) |
| `40000-40048/udp` | Coturn | TURN UDP media relay allocation range (`TURN_MIN_PORT`–`TURN_MAX_PORT`) |

### Kept Private (Never Exposed Through Nginx)

| Port / Protocol | Service | Purpose |
|---|---|---|
| `8000/tcp` | Origin FastAPI | Origin API & `/internal/mediamtx/*` (Nginx explicitly returns `403` for `/internal/`) |
| `9997/tcp` | MediaMTX Control API | Bound to `MEDIAMTX_API_BIND` (`127.0.0.1` or private Tailscale IP); queried only by Origin |
| `8889/tcp` | MediaMTX HTTP | Internal Docker network only; proxied strictly via Nginx `/webrtc/` |

---

## 3. Environment Configuration

Copy the example environment files and fill in real values (never commit `.env` or secrets):

- `edge-server/.env.example` → `edge-server/.env`
- `origin-server/.env.example` → `origin-server/.env`

Key variables:
- `PUBLIC_HOSTNAME`: Public HTTPS hostname (e.g. `stream.example.com`).
- `TLS_CERT_DIR`: Host directory containing `fullchain.pem` and `privkey.pem`.
- `ORIGIN_UPSTREAM`: `host.docker.internal:8000` (single-host) or `<origin-tailscale-ip>:8000` (multi-host).
- `MEDIAMTX_API_BIND`: `127.0.0.1` (single-host) or Edge Tailscale IP (multi-host) for the private MediaMTX API (`9997`). Never `0.0.0.0` on a public interface.
- `MEDIA_BIND`: `0.0.0.0` (or public/LAN interface IP) for WebRTC (`8189`) and Coturn (`3478`, `5349`, `40000-40048`) so external viewers can reach media ports without exposing `9997`.
- `MEDIAMTX_API_URL` (on Origin): `http://127.0.0.1:9997` (single-host) or `http://<edge-tailscale-ip>:9997`.
- `WEBRTC_ADDITIONAL_HOSTS`: Public IP and/or hostname advertised in MediaMTX WebRTC ICE candidates (with `WEBRTC_IPS_FROM_INTERFACES=no` so Docker bridge IPs are not advertised).
- `TURN_HOST`, `TURN_REALM`, `TURN_EXTERNAL_IP`: Public hostname / reachable IP for Coturn relay candidates.
- `TURN_SHARED_SECRET`: Random secret (`openssl rand -hex 32`) shared identically between `origin-server/.env` and `edge-server/.env` for time-limited HMAC-SHA1 TURN credentials.
- `TURN_MIN_PORT` / `TURN_MAX_PORT`: UDP relay port range (`40000`–`40048`, outside Windows' dynamic ephemeral reservation range).

> **TURN Relay Behavior:** When direct peer-to-server WebRTC UDP connectivity fails (symmetric NAT, strict corporate/mobile firewalls), WebRTC falls back to relaying media through Coturn (`turn:` / `turns:`), which increases Edge bandwidth usage.

---

## 4. Tailscale Setup

Tailscale provides encrypted private networking between Origin, Edge, and AI Monitoring across separate networks without hard-coded LAN IPs:

```powershell
# On Windows (from repo root)
.\scripts\setup-tailscale.ps1 -FetchCert
```

```bash
# On Linux/macOS (from repo root)
FETCH_CERT=true ./scripts/setup-tailscale.sh
```

The Edge serves viewer assets from the repository's `viewer-frontend/` directory.
The catalogue, VOD, and live signaling requests continue through Nginx to Origin.

The Compose stack also starts MediaMTX and coturn. Before starting it, create
`edge-server/.env` with `MEDIAMTX_API_BIND` set to this Edge host's loopback or
Tailscale IPv4 address (keeping `:9997` private), `MEDIA_BIND=0.0.0.0` (so WebRTC
`:8189` and Coturn `:3478`/`:5349`/`40000-40048` accept viewer media), `TURN_EXTERNAL_IP`
set to the reachable Edge IPv4 address, and `TURN_SHARED_SECRET` set to the same
secret used by the Origin. Windows reserves/uses ports in its dynamic UDP range (`49152-65535`), so the
coturn relay range is configured consistently as `40000-40048`, outside that range.

> **Important Public Internet / Funnel Limitation:** Tailscale Funnel only proxies TCP/HTTPS (`443`) and does **not** forward WebRTC UDP (`8189/udp`) or Coturn UDP (`3478/udp`, `40000-40048/udp`). If Edge runs behind college Wi-Fi, home CGNAT, or a firewall that blocks inbound UDP, external non-Tailnet viewers (such as public Vercel visitors on cellular data) cannot establish direct or TURN-relayed UDP WebRTC connections and require either a publicly reachable VPS/VM hosting Edge (`nginx` + `mediamtx` + `coturn`) or a public TURN relay with UDP/TCP/TLS ports open. The coturn
TLS listener and Nginx HTTPS listener use the Tailscale certificate files in
`edge-server/certs`. Renew the certificate before it expires, then recreate the
TLS services:

```powershell
tailscale cert --cert-file .\certs\fullchain.pem --key-file .\certs\privkey.pem desktop-j1e0ufj.tail31b880.ts.net
docker compose up -d --force-recreate nginx-edge coturn
```

### Option C — Windows Native (Pre-configured & Ready)

Nginx is already installed via winget (`nginxinc.nginx`), and PowerShell management scripts are provided:

```powershell
cd edge-server

# 1. Start Edge Server (specify Origin server IP:port)
.\start-edge.ps1 -OriginIp "10.1.5.XX:8000"

# 2. Check health and status
.\status-edge.ps1

# 3. Test edge server connectivity and cache
.\test-edge.ps1

# 4. Clear cache if needed
.\clear-cache.ps1

# 5. Stop Edge Server
.\stop-edge.ps1
```

Open `https://<edge-hostname>/` to load the viewer hosted locally by Nginx. Video metadata
and HLS requests (`/videos` and `/hls/`) continue to proxy to the configured origin,
while live WebRTC WHIP/WHEP signaling (`/webrtc/`) proxies uncached to MediaMTX.
The viewer's **Watch Live** banner polls `/live/current` and connects to the returned
same-origin WHEP URL under `/webrtc/`.

For multi-machine deployments (for example, Origin on Laptop A behind home Wi-Fi and Edge on a VPS/Laptop B):
1. Install and sign into Tailscale on Origin, Edge, and (optionally) AI Monitoring.
2. On Edge, run `.\scripts\setup-tailscale.ps1 -OriginHost <origin-tailscale-ip> -AiHost <ai-tailscale-ip> -MultiHostEdge` (then update `PUBLIC_HOSTNAME`, `TURN_HOST`, `TURN_EXTERNAL_IP`, and `WEBRTC_ADDITIONAL_HOSTS` to your public domain/IP and place CA certs in `edge-server/certs/`).
3. On Origin, set `MEDIAMTX_API_URL=http://<edge-tailscale-ip>:9997` and `TURN_SHARED_SECRET` to match Edge.

---

## 5. Startup Order

1. **Start Origin Server:**
   ```powershell
   cd D:\Edgestream\origin-server
   .\run.ps1
   ```
   Verify Origin health locally: `http://127.0.0.1:8000/health`

2. *(Optional)* **Start AI & Monitoring Server:**
   ```powershell
   cd D:\Edgestream\ai-monitoring-server
   .\run.ps1
   ```

3. **Start Edge Stack (Nginx + MediaMTX + Coturn):**
   ```powershell
   cd D:\Edgestream\edge-server
   docker compose up -d
   ```
   Verify Edge health: `curl -s http://localhost/edge-health`

---

## 6. Caching Verification & Browser Smoke-Check Procedure

### Caching Verification
- **Live endpoints must never cache:**
  ```bash
  curl -Ik https://<PUBLIC_HOSTNAME>/live/current
  # Expect: Cache-Control: no-store, no-cache, must-revalidate
  # Expect: X-Cache-Status: BYPASS
  ```
- **VOD HLS segments must still cache:**
  ```bash
  curl -Ik https://<PUBLIC_HOSTNAME>/hls/<VIDEO_ID>/seg_00000_360p.ts
  # 1st request: X-Cache-Status: MISS
  # 2nd request: X-Cache-Status: HIT
  ```

### Browser Smoke-Check (HTTPS)
1. **No-live-stream state:** Open `https://<PUBLIC_HOSTNAME>/static/viewer/index.html`. Verify the Live Broadcast banner displays `OFFLINE` ("No live broadcast is active right now") and uploaded VODs appear and play via HLS.
2. **Admin permission & publish:** Open `https://<PUBLIC_HOSTNAME>/static/admin.html`. Confirm the browser does **not** request camera/mic on page load. Enter a broadcast title and click **Start Broadcast**; grant camera/microphone permission and verify state transitions `starting` → `live` with local preview active.
3. **Cross-network viewer playback & <5s delay:** From a device on another network (e.g. cellular/mobile data), open `https://<PUBLIC_HOSTNAME>/static/viewer/index.html`, click **Watch Live →**, and verify live audio/video plays. Measure glass-to-glass latency (e.g. stopwatch in front of camera vs. viewer screen) and confirm it is under 5 seconds.
4. **TURN fallback test:** Block UDP `8189` on the viewer network/firewall (or test from a symmetric-NAT mobile/restrictive network) and verify the player's `Source:` badge reports `WebRTC (TURN Relay)` and playback succeeds.
5. **Unexpected disconnect & ephemeral cleanup:** Close the admin tab or disable network mid-stream; confirm viewer transitions to "This live broadcast has ended" and no live recording appears in the VOD catalogue.
