/**
 * metrics.js - Collects VOD HLS and Live WebRTC/HLS playback telemetry and sends
 * it to the configured AI & Monitoring endpoint every 5 seconds.
 *
 * Design guarantees:
 *   1. Monitoring errors are caught silently so playback is never interrupted.
 *   2. Uses /config/client so HTTPS deployments avoid mixed-content errors.
 *   3. Sends device/title/delivery context and a disconnect beacon on page exit.
 */

(function () {
  "use strict";

  const REPORT_INTERVAL_MS = 5000;

  const warningEl = document.getElementById("buffering-warning");
  const riskBar = document.getElementById("risk-bar");
  const riskScore = document.getElementById("risk-score");
  const statHealth = document.getElementById("stat-health");
  const statBitrate = document.getElementById("stat-bitrate");

  const state = window.edgeStream;
  const sessionId = state.sessionId;

  let resolvedAiServer = null;
  let configLoaded = false;

  // WebRTC delta state for real incoming bitrate calculation
  let prevRtcBytes = null;
  let prevRtcTimestamp = null;

  function getApiOrigin() {
    const qsServer = (new URLSearchParams(window.location.search).get("server") || "").trim().replace(/\/+$/, "");
    if (qsServer && (/^https:\/\//i.test(qsServer) || (window.location.protocol !== "https:" && /^http:\/\//i.test(qsServer)))) {
      return qsServer;
    }
    if (window.EDGESTREAM_CONFIG && window.EDGESTREAM_CONFIG.apiBase) {
      return window.EDGESTREAM_CONFIG.apiBase.replace(/\/+$/, "");
    }
    return window.location.origin;
  }

  async function resolveAiServerUrl() {
    if (configLoaded) return resolvedAiServer;
    configLoaded = true;

    if (window.EDGESTREAM_CONFIG && window.EDGESTREAM_CONFIG.aiBase) {
      resolvedAiServer = window.EDGESTREAM_CONFIG.aiBase.replace(/\/+$/, "");
      return resolvedAiServer;
    }

    try {
      const res = await fetch(`${getApiOrigin()}/config/client`, {
        cache: "no-store",
        signal: AbortSignal.timeout(2500),
      });
      if (res.ok) {
        const cfg = await res.json();
        let url = (cfg.ai_server_url || "").trim().replace(/\/+$/, "");
        if (url.startsWith("/")) {
          url = `${getApiOrigin()}${url}`;
        }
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

  function getDeviceInfo() {
    const ua = navigator.userAgent || "";
    const u = ua.toLowerCase();

    let deviceType = "Desktop";
    if (/ipad|tablet/.test(u) || (/android/.test(u) && !/mobile/.test(u))) {
      deviceType = "Tablet";
    } else if (navigator.userAgentData?.mobile || /mobile|iphone|android/.test(u)) {
      deviceType = "Mobile";
    }

    let deviceOs = "Other";
    if (/windows/.test(u)) deviceOs = "Windows";
    else if (/iphone|ipad|ipod/.test(u)) deviceOs = "iOS";
    else if (/android/.test(u)) deviceOs = "Android";
    else if (/mac os|macintosh/.test(u)) deviceOs = "macOS";
    else if (/linux/.test(u)) deviceOs = "Linux";

    let browser = "Browser";
    if (/edg\//.test(u)) browser = "Edge";
    else if (/opr\//.test(u) || /opera/.test(u)) browser = "Opera";
    else if (/firefox\//.test(u)) browser = "Firefox";
    else if (/chrome\//.test(u) || /crios\//.test(u)) browser = "Chrome";
    else if (/safari\//.test(u)) browser = "Safari";

    return {
      device_type: deviceType,
      device_os: deviceOs,
      browser,
    };
  }

  function getBufferAhead(videoEl) {
    for (let i = 0; i < videoEl.buffered.length; i++) {
      if (
        videoEl.buffered.start(i) <= videoEl.currentTime &&
        videoEl.currentTime <= videoEl.buffered.end(i)
      ) {
        return videoEl.buffered.end(i) - videoEl.currentTime;
      }
    }
    return 0;
  }

  async function collectWebRtcStats(videoEl) {
    const pc = state.webrtc?.pc;
    let bitrateKbps = null;
    let packetLossPct = null;
    let rttMs = null;
    let droppedFrames = null;
    let resolution = videoEl.videoHeight ? `${videoEl.videoHeight}p` : null;

    if (!pc) {
      return { bitrateKbps, packetLossPct, rttMs, droppedFrames, resolution };
    }

    try {
      const stats = await pc.getStats();
      stats.forEach((report) => {
        if (report.type === "inbound-rtp" && report.kind === "video") {
          if (typeof report.bytesReceived === "number" && typeof report.timestamp === "number") {
            if (prevRtcBytes !== null && prevRtcTimestamp !== null && report.timestamp > prevRtcTimestamp) {
              const deltaBytes = report.bytesReceived - prevRtcBytes;
              const deltaMs = report.timestamp - prevRtcTimestamp;
              if (deltaBytes >= 0 && deltaMs > 0) {
                bitrateKbps = (deltaBytes * 8) / deltaMs;
              }
            }
            prevRtcBytes = report.bytesReceived;
            prevRtcTimestamp = report.timestamp;
          }

          if (typeof report.packetsReceived === "number" && typeof report.packetsLost === "number") {
            const total = report.packetsReceived + report.packetsLost;
            if (total > 0) {
              packetLossPct = Math.max(0, (report.packetsLost / total) * 100);
            }
          }

          if (typeof report.framesDropped === "number") {
            droppedFrames = report.framesDropped;
          }
          if (report.frameHeight) {
            resolution = `${report.frameHeight}p`;
          }
        } else if (
          report.type === "candidate-pair" &&
          report.nominated &&
          typeof report.currentRoundTripTime === "number"
        ) {
          rttMs = report.currentRoundTripTime * 1000;
        }
      });
    } catch (_) {}

    if (bitrateKbps && statBitrate) {
      statBitrate.textContent =
        bitrateKbps >= 1000
          ? `${(bitrateKbps / 1000).toFixed(1)} Mbps`
          : `${Math.round(bitrateKbps)} kbps`;
    }

    return { bitrateKbps, packetLossPct, rttMs, droppedFrames, resolution };
  }

  function updateRiskUI(riskScoreVal, warning, isPaused, isBuffering) {
    const pct = Math.round(riskScoreVal * 100);
    if (riskBar) {
      riskBar.style.width = `${pct}%`;
      if (riskScoreVal < 0.4) {
        riskBar.style.background = "var(--good-ink)";
      } else if (riskScoreVal < 0.7) {
        riskBar.style.background = "var(--watch-ink)";
      } else {
        riskBar.style.background = "var(--issue-ink)";
      }
    }
    if (riskScore) {
      riskScore.textContent = `${pct}%`;
    }

    if (statHealth) {
      if (isPaused) {
        statHealth.className = "status-chip chip-idle";
        statHealth.textContent = "Paused";
      } else if (isBuffering) {
        statHealth.className = "status-chip chip-issue";
        statHealth.textContent = "Buffering";
      } else if (warning || riskScoreVal >= 0.45) {
        statHealth.className = "status-chip chip-watch";
        statHealth.textContent = "Slow connection";
      } else {
        statHealth.className = "status-chip chip-good";
        statHealth.textContent = "Smooth";
      }
    }

    if (warningEl) {
      if (warning && !state.warnDismissed && state.mode === "vod") {
        warningEl.hidden = false;
      } else if (!warning) {
        state.warnDismissed = false;
        warningEl.hidden = true;
      }
    }
  }

  async function buildPayload(videoEl) {
    const dev = getDeviceInfo();
    const isPaused = Boolean(videoEl.paused);
    const isBuffering = videoEl.readyState < 3 && !isPaused;
    const resolution =
      state.currentResolution || (videoEl.videoHeight ? `${videoEl.videoHeight}p` : null);

    if (state.mode === "live" && !state.liveHlsActive) {
      const rtc = await collectWebRtcStats(videoEl);
      const activeLiveId = state.trackedLiveSessionId || "live-broadcast";
      return {
        session_id: sessionId,
        video_id: activeLiveId,
        video_title: state.videoTitle || "Live Broadcast",
        timestamp: new Date().toISOString(),
        playback_time_s: parseFloat((videoEl.currentTime || 0).toFixed(2)),
        buffer_duration_s: 0.0,
        bitrate_kbps: rtc.bitrateKbps ? parseFloat(rtc.bitrateKbps.toFixed(1)) : null,
        dl_speed_kbps: rtc.bitrateKbps ? parseFloat(rtc.bitrateKbps.toFixed(1)) : null,
        dl_time_ms: rtc.rttMs ? parseFloat(rtc.rttMs.toFixed(0)) : null,
        is_buffering: isBuffering,
        is_paused: isPaused,
        quality_level: null,
        stream_mode: "live-webrtc",
        device_type: dev.device_type,
        device_os: dev.device_os,
        browser: dev.browser,
        delivery_method: "Live WebRTC",
        ice_path: state.icePath || "Direct Peer",
        resolution: rtc.resolution || resolution,
        packet_loss_pct: rtc.packetLossPct !== null ? parseFloat(rtc.packetLossPct.toFixed(2)) : null,
        rtt_ms: rtc.rttMs !== null ? parseFloat(rtc.rttMs.toFixed(1)) : null,
        dropped_frames: rtc.droppedFrames,
      };
    }

    const hls = state.hls;
    const bufferAhead = getBufferAhead(videoEl);
    const bitrateKbps = hls ? Math.round((hls.bandwidthEstimate || 0) / 1000) : 0;
    const currentLevel = hls ? hls.currentLevel : -1;
    const streamMode = state.mode === "live" ? "live-hls" : "vod";
    const vid =
      state.mode === "live"
        ? (state.trackedLiveSessionId || "live-broadcast")
        : state.videoId;

    const hitsDelta = state.pendingCacheHits || 0;
    const missesDelta = state.pendingCacheMisses || 0;

    return {
      session_id: sessionId,
      video_id: vid,
      video_title: state.videoTitle || null,
      timestamp: new Date().toISOString(),
      playback_time_s: parseFloat((videoEl.currentTime || 0).toFixed(2)),
      buffer_duration_s: parseFloat(bufferAhead.toFixed(3)),
      bitrate_kbps: bitrateKbps,
      dl_speed_kbps: parseFloat((state.lastFragSpeed || 0).toFixed(1)),
      dl_time_ms: parseFloat((state.lastFragDuration || 0).toFixed(0)),
      is_buffering: isBuffering,
      is_paused: isPaused,
      quality_level: currentLevel,
      stream_mode: streamMode,
      device_type: dev.device_type,
      device_os: dev.device_os,
      browser: dev.browser,
      delivery_method: state.mode === "live" ? "Live HLS" : "On-Demand HLS",
      resolution,
      cache_status: state.lastCacheStatus,
      cache_hits_delta: hitsDelta,
      cache_misses_delta: missesDelta,
    };
  }

  async function sendMetrics() {
    const aiServer = await resolveAiServerUrl();
    if (!aiServer) return;

    const videoEl = document.getElementById("videoEl");
    if (!videoEl || videoEl.readyState < 1) return;

    const payload = await buildPayload(videoEl);

    try {
      const res = await fetch(`${aiServer}/metrics/ingest`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
        signal: AbortSignal.timeout(3000),
      });

      if (res.ok) {
        if (payload.cache_hits_delta) {
          state.pendingCacheHits = Math.max(0, state.pendingCacheHits - payload.cache_hits_delta);
        }
        if (payload.cache_misses_delta) {
          state.pendingCacheMisses = Math.max(0, state.pendingCacheMisses - payload.cache_misses_delta);
        }

        const data = await res.json();
        const score = typeof data.buffering_risk_score === "number" ? data.buffering_risk_score : 0;
        const warning = data.warning === true;
        updateRiskUI(score, warning, payload.is_paused, payload.is_buffering);
      }
    } catch (err) {
      console.debug("[metrics] AI server unavailable:", err.message);
    }
  }

  function sendDisconnectBeacon() {
    if (!resolvedAiServer) return;
    const url = `${resolvedAiServer}/metrics/disconnect`;
    const body = JSON.stringify({ session_id: sessionId });
    try {
      if (navigator.sendBeacon) {
        navigator.sendBeacon(url, new Blob([body], { type: "text/plain;charset=UTF-8" }));
      }
    } catch (_) {}
  }

  window.addEventListener("pagehide", sendDisconnectBeacon);

  setTimeout(() => {
    sendMetrics();
    setInterval(sendMetrics, REPORT_INTERVAL_MS);
  }, 1500);
})();
