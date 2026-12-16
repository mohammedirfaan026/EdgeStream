/**
 * metrics.js - Collects VOD HLS and Live WebRTC/HLS playback telemetry using
 * interval-based counter deltas (never cumulative lifetime packet loss).
 *
 * Design guarantees:
 *   1. Monitoring errors are caught silently so playback is never interrupted.
 *   2. Uses /config/client so HTTPS deployments avoid mixed-content errors.
 *   3. Handles WebRTC counter resets cleanly and guards against division by zero.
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

  // Interval counter baselines (reset cleanly on reconnect / counter wrap)
  let prevInboundBaseline = null;
  let prevOutboundBaseline = null;

  function counterDelta(cur, prev) {
    if (typeof cur !== "number" || !Number.isFinite(cur)) return null;
    if (typeof prev !== "number" || !Number.isFinite(prev)) return null;
    if (cur < prev) return null; // counter reset (e.g. ICE restart / new peer connection)
    return cur - prev;
  }

  /**
   * Pure interval-delta calculator for WebRTC inbound-rtp + outbound-rtp stats.
   * Returns { metrics, nextInboundBaseline, nextOutboundBaseline }.
   */
  function computeWebRtcIntervalStats(inbound, outbound, pair, prevIn, prevOut) {
    const out = {
      bitrateKbps: null,
      outgoingBitrateKbps: null,
      availableOutgoingBitrateKbps: null,
      packetLossPct: null,
      retransmissionsDelta: null,
      rttMs: null,
      jitterMs: null,
      jitterBufferDelayMs: null,
      framesReceivedDelta: null,
      framesDecodedDelta: null,
      droppedFramesDelta: null,
      droppedFramesCumulative: null,
      freezeCountDelta: null,
      freezeDurationMs: null,
      iceCandidateType: null,
      icePath: null,
    };

    let nextIn = prevIn || null;
    let nextOut = prevOut || null;

    if (inbound) {
      const ts = typeof inbound.timestamp === "number" ? inbound.timestamp : null;
      if (prevIn && ts !== null && typeof prevIn.timestamp === "number" && ts > prevIn.timestamp) {
        const dtMs = ts - prevIn.timestamp;
        const dBytes = counterDelta(inbound.bytesReceived, prevIn.bytesReceived);
        if (dBytes !== null && dtMs > 0) {
          out.bitrateKbps = (dBytes * 8) / dtMs;
        }

        const dRecv = counterDelta(inbound.packetsReceived, prevIn.packetsReceived);
        const dLostRaw =
          typeof inbound.packetsLost === "number" && typeof prevIn.packetsLost === "number"
            ? inbound.packetsLost - prevIn.packetsLost
            : null;
        if (dRecv !== null && dLostRaw !== null) {
          // RFC 3550 cumulative packetsLost can momentarily dip if duplicates arrive; clamp delta >= 0.
          const dLost = Math.max(0, dLostRaw);
          const dTotal = dRecv + dLost;
          if (dTotal > 0) {
            out.packetLossPct = Math.min(100, Math.max(0, (dLost / dTotal) * 100));
          }
        }

        const curRetx =
          typeof inbound.retransmittedPacketsReceived === "number"
            ? inbound.retransmittedPacketsReceived
            : inbound.nackCount;
        const prevRetx =
          typeof prevIn.retransmittedPacketsReceived === "number"
            ? prevIn.retransmittedPacketsReceived
            : prevIn.nackCount;
        out.retransmissionsDelta = counterDelta(curRetx, prevRetx);

        out.framesReceivedDelta = counterDelta(inbound.framesReceived, prevIn.framesReceived);
        out.framesDecodedDelta = counterDelta(inbound.framesDecoded, prevIn.framesDecoded);
        out.droppedFramesDelta = counterDelta(inbound.framesDropped, prevIn.framesDropped);
        out.freezeCountDelta = counterDelta(inbound.freezeCount, prevIn.freezeCount);

        const dFreezeSec = counterDelta(inbound.totalFreezesDuration, prevIn.totalFreezesDuration);
        if (dFreezeSec !== null) {
          out.freezeDurationMs = dFreezeSec * 1000;
        }

        const dJbDelay = counterDelta(inbound.jitterBufferDelay, prevIn.jitterBufferDelay);
        const dJbEmitted = counterDelta(inbound.jitterBufferEmittedCount, prevIn.jitterBufferEmittedCount);
        if (dJbDelay !== null && dJbEmitted !== null && dJbEmitted > 0) {
          out.jitterBufferDelayMs = (dJbDelay / dJbEmitted) * 1000;
        }
      }

      if (typeof inbound.jitter === "number" && Number.isFinite(inbound.jitter)) {
        out.jitterMs = inbound.jitter * 1000;
      }
      if (typeof inbound.framesDropped === "number") {
        out.droppedFramesCumulative = inbound.framesDropped;
      }

      nextIn = {
        timestamp: ts,
        bytesReceived: inbound.bytesReceived,
        packetsReceived: inbound.packetsReceived,
        packetsLost: inbound.packetsLost,
        retransmittedPacketsReceived: inbound.retransmittedPacketsReceived,
        nackCount: inbound.nackCount,
        framesReceived: inbound.framesReceived,
        framesDecoded: inbound.framesDecoded,
        framesDropped: inbound.framesDropped,
        freezeCount: inbound.freezeCount,
        totalFreezesDuration: inbound.totalFreezesDuration,
        jitterBufferDelay: inbound.jitterBufferDelay,
        jitterBufferEmittedCount: inbound.jitterBufferEmittedCount,
      };
    }

    if (outbound) {
      const ts = typeof outbound.timestamp === "number" ? outbound.timestamp : null;
      if (prevOut && ts !== null && typeof prevOut.timestamp === "number" && ts > prevOut.timestamp) {
        const dtMs = ts - prevOut.timestamp;
        const dSent = counterDelta(outbound.bytesSent, prevOut.bytesSent);
        if (dSent !== null && dtMs > 0) {
          out.outgoingBitrateKbps = (dSent * 8) / dtMs;
        }
      }
      nextOut = {
        timestamp: ts,
        bytesSent: outbound.bytesSent,
      };
    }

    if (pair) {
      if (typeof pair.currentRoundTripTime === "number" && Number.isFinite(pair.currentRoundTripTime)) {
        out.rttMs = pair.currentRoundTripTime * 1000;
      }
      if (typeof pair.availableOutgoingBitrate === "number" && Number.isFinite(pair.availableOutgoingBitrate)) {
        out.availableOutgoingBitrateKbps = pair.availableOutgoingBitrate / 1000;
      }
    }

    return { metrics: out, nextInboundBaseline: nextIn, nextOutboundBaseline: nextOut };
  }

  window.EdgeStreamMetricsHelpers = {
    counterDelta,
    computeWebRtcIntervalStats,
  };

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

  function drainBufferingDurationMs() {
    let total = state.accumulatedBufferingMs || 0;
    state.accumulatedBufferingMs = 0;
    if (state.bufferingStartedAt !== null) {
      const now = Date.now();
      total += Math.max(0, now - state.bufferingStartedAt);
      state.bufferingStartedAt = now;
    }
    return total > 0 ? Math.round(total) : 0;
  }

  async function collectWebRtcStats(videoEl) {
    const pc = state.webrtc?.pc;
    let resolution = videoEl.videoHeight ? `${videoEl.videoHeight}p` : null;

    if (!pc) {
      prevInboundBaseline = null;
      prevOutboundBaseline = null;
      return { resolution };
    }

    try {
      const stats = await pc.getStats();
      let inboundVideo = null;
      let outboundVideo = null;
      let activePair = null;
      const candidates = new Map();

      stats.forEach((report) => {
        if (report.type === "inbound-rtp" && report.kind === "video") {
          inboundVideo = report;
        } else if (report.type === "outbound-rtp" && report.kind === "video") {
          outboundVideo = report;
        } else if (report.type === "local-candidate" || report.type === "remote-candidate") {
          candidates.set(report.id, report);
        } else if (report.type === "transport" && report.selectedCandidatePairId) {
          activePair = stats.get(report.selectedCandidatePairId) || activePair;
        } else if (report.type === "candidate-pair" && report.nominated && report.state === "succeeded") {
          activePair = activePair || report;
        }
      });

      if (inboundVideo?.frameHeight) {
        resolution = `${inboundVideo.frameHeight}p`;
      }

      const { metrics, nextInboundBaseline, nextOutboundBaseline } = computeWebRtcIntervalStats(
        inboundVideo,
        outboundVideo,
        activePair,
        prevInboundBaseline,
        prevOutboundBaseline
      );
      prevInboundBaseline = nextInboundBaseline;
      prevOutboundBaseline = nextOutboundBaseline;

      if (activePair) {
        const local = candidates.get(activePair.localCandidateId);
        const remote = candidates.get(activePair.remoteCandidateId);
        const types = [local?.candidateType, remote?.candidateType];
        if (types.includes("relay")) {
          metrics.iceCandidateType = "relay";
          metrics.icePath = "TURN Relay";
        } else if (types.includes("srflx") || types.includes("prflx")) {
          metrics.iceCandidateType = types.includes("srflx") ? "srflx" : "prflx";
          metrics.icePath = "STUN Peer";
        } else if (types.includes("host")) {
          metrics.iceCandidateType = "host";
          metrics.icePath = "Direct Peer";
        }
      }

      if (metrics.bitrateKbps && statBitrate) {
        statBitrate.textContent =
          metrics.bitrateKbps >= 1000
            ? `${(metrics.bitrateKbps / 1000).toFixed(1)} Mbps`
            : `${Math.round(metrics.bitrateKbps)} kbps`;
      }

      return { ...metrics, resolution };
    } catch (_) {
      return { resolution };
    }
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
    const bufferingDurationMs = drainBufferingDurationMs();

    if (state.mode === "live" && !state.liveHlsActive) {
      const rtc = await collectWebRtcStats(videoEl);
      const activeLiveId = state.trackedLiveSessionId || "live-broadcast";
      const estLatencyMs =
        rtc.rttMs != null || rtc.jitterBufferDelayMs != null
          ? Math.round((rtc.rttMs ? rtc.rttMs / 2 : 0) + (rtc.jitterBufferDelayMs || 0))
          : null;

      return {
        session_id: sessionId,
        video_id: activeLiveId,
        video_title: state.videoTitle || "Live Broadcast",
        timestamp: new Date().toISOString(),
        playback_time_s: parseFloat((videoEl.currentTime || 0).toFixed(2)),
        buffer_duration_s: 0.0,
        bitrate_kbps: rtc.bitrateKbps !== null && rtc.bitrateKbps !== undefined ? parseFloat(rtc.bitrateKbps.toFixed(1)) : null,
        outgoing_bitrate_kbps: rtc.outgoingBitrateKbps !== null && rtc.outgoingBitrateKbps !== undefined ? parseFloat(rtc.outgoingBitrateKbps.toFixed(1)) : null,
        available_outgoing_bitrate_kbps: rtc.availableOutgoingBitrateKbps !== null && rtc.availableOutgoingBitrateKbps !== undefined ? parseFloat(rtc.availableOutgoingBitrateKbps.toFixed(1)) : null,
        dl_speed_kbps: rtc.bitrateKbps !== null && rtc.bitrateKbps !== undefined ? parseFloat(rtc.bitrateKbps.toFixed(1)) : null,
        dl_time_ms: rtc.rttMs !== null && rtc.rttMs !== undefined ? parseFloat(rtc.rttMs.toFixed(0)) : null,
        is_buffering: isBuffering,
        is_paused: isPaused,
        buffering_duration_ms: bufferingDurationMs,
        quality_level: null,
        stream_mode: "live-webrtc",
        device_type: dev.device_type,
        device_os: dev.device_os,
        browser: dev.browser,
        delivery_method: "Live WebRTC",
        ice_path: rtc.icePath || state.icePath || "Direct Peer",
        ice_candidate_type: rtc.iceCandidateType || null,
        resolution: rtc.resolution || resolution,
        packet_loss_pct: rtc.packetLossPct !== null && rtc.packetLossPct !== undefined ? parseFloat(rtc.packetLossPct.toFixed(2)) : null,
        retransmissions_delta: rtc.retransmissionsDelta,
        rtt_ms: rtc.rttMs !== null && rtc.rttMs !== undefined ? parseFloat(rtc.rttMs.toFixed(1)) : null,
        jitter_ms: rtc.jitterMs !== null && rtc.jitterMs !== undefined ? parseFloat(rtc.jitterMs.toFixed(2)) : null,
        jitter_buffer_delay_ms: rtc.jitterBufferDelayMs !== null && rtc.jitterBufferDelayMs !== undefined ? parseFloat(rtc.jitterBufferDelayMs.toFixed(1)) : null,
        frames_received_delta: rtc.framesReceivedDelta,
        frames_decoded_delta: rtc.framesDecodedDelta,
        dropped_frames: rtc.droppedFramesCumulative,
        dropped_frames_delta: rtc.droppedFramesDelta,
        freeze_count_delta: rtc.freezeCountDelta,
        freeze_duration_ms: rtc.freezeDurationMs !== null && rtc.freezeDurationMs !== undefined ? parseFloat(rtc.freezeDurationMs.toFixed(1)) : null,
        playback_latency_ms: estLatencyMs,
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
      buffering_duration_ms: bufferingDurationMs,
      playback_latency_ms: state.mode === "live" ? state.liveLatencyMs : null,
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
