/**
 * metrics.js — Collects hls.js VOD playback telemetry and sends it to the
 * configured AI & Monitoring endpoint at a configurable interval.
 *
 * Key design decisions:
 *   1. ALL network errors to the AI server are caught silently.
 *      Video playback must never be interrupted by monitoring failures.
 *   2. Uses centralized /config/client configuration (no hard-coded HTTP/IP URLs)
 *      so HTTPS deployments never hit mixed-content failures.
 *   3. Runs only for VOD HLS playback (live WebRTC streams skip VOD telemetry).
 *
 * Depends on player.js — must be loaded after player.js (see player.html).
 */

const REPORT_INTERVAL_MS = 5000;

const warningEl = document.getElementById("buffering-warning");
const riskBar   = document.getElementById("risk-bar");
const riskScore = document.getElementById("risk-score");
const riskIndic = document.getElementById("risk-indicator");

const { sessionId, videoId: streamVideoId, mode: streamMode } = window.edgeStream;
let resolvedAiServer = null;
let configLoaded = false;

async function resolveAiServerUrl() {
  if (configLoaded) return resolvedAiServer;
  configLoaded = true;
  try {
    const res = await fetch(`${window.location.origin}/config/client`, {
      cache: "no-store",
      signal: AbortSignal.timeout(2500),
    });
    if (res.ok) {
      const cfg = await res.json();
      let url = (cfg.ai_server_url || "").trim().replace(/\/+$/, "");
      if (url.startsWith("/")) {
        url = `${window.location.origin}${url}`;
      }
      // Never make insecure http:// requests from an https:// page.
      if (url && window.location.protocol === "https:" && url.startsWith("http://")) {
        url = "";
      }
      resolvedAiServer = url || null;
    }
  } catch (_) {
    resolvedAiServer = null;
  }
  return resolvedAiServer;
}

function getBufferAhead(videoEl) {
  for (let i = 0; i < videoEl.buffered.length; i++) {
    if (videoEl.buffered.start(i) <= videoEl.currentTime &&
        videoEl.currentTime       <= videoEl.buffered.end(i)) {
      return videoEl.buffered.end(i) - videoEl.currentTime;
    }
  }
  return 0;
}

function buildPayload(videoEl, hls) {
  const bufferAhead  = getBufferAhead(videoEl);
  const isBuffering  = videoEl.readyState < 3 && !videoEl.paused;
  const bitrateKbps  = hls ? Math.round((hls.bandwidthEstimate || 0) / 1000) : 0;
  const currentLevel = hls ? hls.currentLevel : -1;

  return {
    session_id:        sessionId,
    video_id:          streamVideoId,
    timestamp:         new Date().toISOString(),
    playback_time_s:   parseFloat(videoEl.currentTime.toFixed(2)),
    buffer_duration_s: parseFloat(bufferAhead.toFixed(3)),
    bitrate_kbps:      bitrateKbps,
    dl_speed_kbps:     parseFloat((window.edgeStream.lastFragSpeed || 0).toFixed(1)),
    dl_time_ms:        parseFloat((window.edgeStream.lastFragDuration || 0).toFixed(0)),
    is_buffering:      isBuffering,
    quality_level:     currentLevel,
  };
}

function updateRiskUI(riskScoreVal, warning) {
  const pct = Math.round(riskScoreVal * 100);
  riskBar.style.width = `${pct}%`;
  riskScore.textContent = `${pct}%`;

  if (riskScoreVal < 0.4) {
    riskBar.style.background = "var(--success)";
  } else if (riskScoreVal < 0.7) {
    riskBar.style.background = "var(--warning)";
  } else {
    riskBar.style.background = "var(--danger)";
  }

  warningEl.style.display = warning ? "block" : "none";
}

async function sendMetrics() {
  if (streamMode === "live") return;

  const aiServer = await resolveAiServerUrl();
  if (!aiServer) return;

  const videoEl = document.getElementById("videoEl");
  const hls     = window.edgeStream?.hls;

  if (!videoEl || videoEl.readyState < 1) return;

  const payload = buildPayload(videoEl, hls);

  try {
    const res = await fetch(`${aiServer}/metrics/ingest`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
      signal: AbortSignal.timeout(3000),
    });

    if (res.ok) {
      const data = await res.json();
      const score   = typeof data.buffering_risk_score === "number"
                      ? data.buffering_risk_score : 0;
      const warning = data.warning === true;

      updateRiskUI(score, warning);
      riskIndic.style.display = "flex";
    }
  } catch (err) {
    console.debug("[metrics] AI server unavailable:", err.message);
  }
}

if (streamMode !== "live") {
  setTimeout(() => {
    sendMetrics();
    setInterval(sendMetrics, REPORT_INTERVAL_MS);
  }, 1500);
}
