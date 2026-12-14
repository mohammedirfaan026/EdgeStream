# Edge Server Setup — Laptop B

This machine runs Nginx as a caching reverse proxy between browsers and the origin server.

**Laptop B IP:** `192.168.1.20` (update in nginx.conf if different)
**Origin IP:**   `192.168.1.10:8000` (update `proxy_pass` in nginx.conf)

---

## Option A — Linux (Recommended)

```bash
# Install Nginx
sudo apt update && sudo apt install -y nginx

# Copy config
sudo cp nginx.conf /etc/nginx/nginx.conf

# Create cache directory
sudo mkdir -p /var/cache/nginx/edgestream
sudo chown -R www-data:www-data /var/cache/nginx/edgestream

# Test configuration
sudo nginx -t

# Start / restart
sudo systemctl enable nginx
sudo systemctl restart nginx

# Verify
curl -s http://localhost/edge-health
```

---

## Option B — Windows (Docker Desktop)

```powershell
# Prerequisite: Docker Desktop is running

cd D:\Edgestream\edge-server

# Start edge server in background
docker compose up -d

# Verify
curl http://localhost/edge-health

# View logs
docker compose logs -f nginx-edge
```

The Edge serves viewer assets from the repository's `viewer-frontend/` directory.
The catalogue, VOD, and live signaling requests continue through Nginx to Origin.

The Compose stack also starts MediaMTX and coturn. Before starting it, create
`edge-server/.env` with `MEDIAMTX_API_BIND` set to this Edge laptop's Tailscale
IPv4 address and `TURN_SHARED_SECRET` set to the same secret used by the Origin.
The MediaMTX API and WebRTC ports and coturn listener/relay ports bind to that
Tailscale address. Windows reserves/uses ports in its dynamic UDP range, so the
coturn relay range is configured as 40000-40048, outside that range. The coturn
TLS listener and Nginx HTTPS listener use the Tailscale certificate files in
`edge-server/certs`. Renew the certificate before it expires, then recreate the
TLS services:

```powershell
tailscale cert --cert-file .\certs\fullchain.pem --key-file .\certs\privkey.pem desktop-j1e0ufj.tail31b880.ts.net
docker compose up -d --force-recreate nginx-edge coturn
```

---

## Option C — Windows Native (Pre-configured & Ready)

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

Open `http://<edge-ip>/` to load the viewer hosted locally by Nginx. Video metadata
and HLS requests (`/videos` and `/hls/`) continue to proxy to the configured origin.
The viewer's **Watch Live** page polls the Origin status endpoint at
`/live/current` and connects to the returned WHEP URL. The status response
should provide `active`, `session`, `whep_url`, and `ice_servers`; an active
stream's `whep_url` must be a same-origin path under `/live/`. The Edge never
caches `/live/` responses.

For a temporary public HTTPS link, run:

```powershell
& "${env:ProgramFiles(x86)}\cloudflared\cloudflared.exe" tunnel --url http://127.0.0.1:8081
```

The native Nginx configuration exposes the restricted listener on
`127.0.0.1:8081` for the tunnel. Share the `trycloudflare.com` URL it prints.
Keep the tunnel process running; the URL changes when it stops. The public
listener exposes the viewer, VOD routes, and `/live/` signaling routes only; the
Origin's admin/API routes are not available through this listener. Cloudflare
Tunnel carries WHEP HTTP signaling, not WebRTC media packets. Public viewers
also need publicly reachable ICE/TURN servers in `ice_servers`; the Edge coturn
listener bound to Tailscale is not publicly reachable through the tunnel.

---

## Verify Cache is Working

```bash
# First request — should return X-Cache-Status: MISS
curl -I http://192.168.1.20/hls/{VIDEO_ID}/seg_00001_360p.ts

# Second request — should return X-Cache-Status: HIT
curl -I http://192.168.1.20/hls/{VIDEO_ID}/seg_00001_360p.ts
```

Replace `{VIDEO_ID}` with an actual video ID from the admin UI on Laptop A.

---

## Troubleshooting

| Symptom | Fix |
|---|---|
| CORS error in browser | Verify CORS headers in nginx.conf; check `add_header Access-Control-Allow-Origin '*'` |
| 502 Bad Gateway | Origin server (Laptop A) is not running or IP is wrong in nginx.conf |
| Cache never shows HIT | Check `proxy_no_cache` directive; master.m3u8 intentionally never caches |
| Connection refused on port 80 | Firewall is blocking port 80 — allow it on Laptop B |

---

## Firewall (Windows Laptop B with Docker)

```powershell
# Allow inbound port 80 from LAN
New-NetFirewallRule -DisplayName "EdgeStream Edge Port 80" `
    -Direction Inbound -Protocol TCP -LocalPort 80 -Action Allow
```

## Firewall (Linux Laptop B)

```bash
sudo ufw allow 80/tcp
sudo ufw reload
```
