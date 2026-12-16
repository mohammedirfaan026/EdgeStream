/**
 * metrics.js - EdgeStream AI Monitoring 2.0 Client Telemetry Collector
 *
 * Design guarantees:
 *   1. Monitoring errors are caught cleanly so playback is never interrupted.
 *   2. Uses /config/client so HTTPS deployments avoid mixed-content errors.
 *   3. Maintains per-SSRC delta baselines cleanly, handles counter resets,
 *      avoids dividing by zero, and never coerces unavailable browser stats to 0.
 *   4. Live WebRTC samples every 1s locally and submits aggregated batches every 2s
 *      to /v2/telemetry/batch; VOD reports every 5s; critical events flush immediately.
 */

(function () {
  "use strict";

  const LIVE_SAMPLE_INTERVAL_MS = 1000;
  const LIVE_FLUSH_INTERVAL_MS = 2000;
  const VOD_REPORT_INTERVAL_MS = 5000;
  const MAX_QUEUE_LEN = 64;

  const warningEl = document.getElementById("buffering-warning");
  const riskBar = document.getElementById("risk-bar");
  const riskScore = document.getElementById("risk-score");
  const statHealth = document.getElementById("stat-health");
  const statBitrate = document.getElementById("stat-bitrate");

  const state = window.edgeStream || {};
  const sessionId = state.sessionId || `anon-${Date.now()}`;

  let resolvedAiServer = null;
  let resolvedTelemetryToken = null;
  let configLoaded = false;

  // Per-SSRC state tracking map: key (e.g. "in:video:1234", "in:audio:5678", "out:video:999") -> baseline obj
  const ssrcBaselines = new Map();
  // Legacy single-pair baseline kept solely for backwards-compatible helper callers
  let prevInboundBaseline = null;
  let prevOutboundBaseline = null;

  const v2Queue = [];
  let seqNo = 0;
  let liveSampleTimer = null;
  let liveFlushTimer = null;
  let vodTimer = null;

  function counterDelta(cur, prev) {
    if (typeof cur !== "number" || !Number.isFinite(cur)) return null;
    if (typeof prev !== "number" || !Number.isFinite(prev)) return null;
    if (cur < prev) return null; // Counter reset (ICE restart, track switch, new PeerConnection)
    return cur - prev;
  }

  function finiteOrNull(val, scale = 1) {
    if (typeof val !== "number" || !Number.isFinite(val)) return null;
    return val * scale;
  }

  /**
   * Pure single-pair interval-delta calculator (kept compatible with unit tests).
   * Unavailable metrics remain strictly null (never 0).
   */
  function computeWebRtcIntervalStats(inbound, outbound, pair, prevIn, prevOut) {
    const out = {
      bitrateKbps: null,
      outgoingBitrateKbps: null,
      availableOutgoingBitrateKbps: null,
      packetLossPct: null,
      retransmissionsDelta: null,
      nackDelta: null,
      packetsDiscardedDelta: null,
      rttMs: null,
      jitterMs: null,
      jitterBufferDelayMs: null,
      jitterBufferTargetMs: null,
      framesReceivedDelta: null,
      framesDecodedDelta: null,
      framesRenderedDelta: null,
      droppedFramesDelta: null,
      droppedFramesCumulative: null,
      freezeCountDelta: null,
      freezeDurationMs: null,
      fps: null,
      iceCandidateType: null,
      icePath: null,
      selectedPairId: pair?.id || null,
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
          // RFC 3550 cumulative packetsLost can dip briefly if duplicates arrive; clamp >= 0.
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
        out.nackDelta = counterDelta(inbound.nackCount, prevIn.nackCount);
        out.packetsDiscardedDelta = counterDelta(inbound.packetsDiscarded, prevIn.packetsDiscarded);

        out.framesReceivedDelta = counterDelta(inbound.framesReceived, prevIn.framesReceived);
        out.framesDecodedDelta = counterDelta(inbound.framesDecoded, prevIn.framesDecoded);
        out.framesRenderedDelta = counterDelta(inbound.framesRendered, prevIn.framesRendered);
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

        const dJbTarget = counterDelta(inbound.jitterBufferTargetDelay, prevIn.jitterBufferTargetDelay);
        if (dJbTarget !== null && dJbEmitted !== null && dJbEmitted > 0) {
          out.jitterBufferTargetMs = (dJbTarget / dJbEmitted) * 1000;
        }
      }

      if (typeof inbound.jitter === "number" && Number.isFinite(inbound.jitter)) {
        out.jitterMs = inbound.jitter * 1000;
      }
      if (typeof inbound.framesDropped === "number" && Number.isFinite(inbound.framesDropped)) {
        out.droppedFramesCumulative = inbound.framesDropped;
      }
      if (typeof inbound.framesPerSecond === "number" && Number.isFinite(inbound.framesPerSecond)) {
        out.fps = inbound.framesPerSecond;
      }

      nextIn = {
        timestamp: ts,
        bytesReceived: inbound.bytesReceived,
        packetsReceived: inbound.packetsReceived,
        packetsLost: inbound.packetsLost,
        retransmittedPacketsReceived: inbound.retransmittedPacketsReceived,
        nackCount: inbound.nackCount,
        packetsDiscarded: inbound.packetsDiscarded,
        framesReceived: inbound.framesReceived,
        framesDecoded: inbound.framesDecoded,
        framesRendered: inbound.framesRendered,
        framesDropped: inbound.framesDropped,
        freezeCount: inbound.freezeCount,
        totalFreezesDuration: inbound.totalFreezesDuration,
        jitterBufferDelay: inbound.jitterBufferDelay,
        jitterBufferTargetDelay: inbound.jitterBufferTargetDelay,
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

  /**
   * Per-SSRC multi-track collector extracting video + audio + ICE metrics safely.
   * Missing stats stay null.
   */
  function collectPerSsrcStats(statsReports, prevMap) {
    let inboundVideo = null;
    let inboundAudio = null;
    let outboundVideo = null;
    let activePair = null;
    const candidates = new Map();

    const iterate = (cb) => {
      if (!statsReports) return;
      if (typeof statsReports.forEach === "function") {
        statsReports.forEach((r) => cb(r));
      } else if (Array.isArray(statsReports)) {
        for (const r of statsReports) cb(r);
      }
    };

    const getById = (id) => {
      if (!id || !statsReports) return null;
      if (typeof statsReports.get === "function") return statsReports.get(id) || null;
      if (Array.isArray(statsReports)) return statsReports.find((r) => r.id === id) || null;
      return null;
    };

    iterate((report) => {
      if (report.type === "inbound-rtp" && report.kind === "video") {
        if (!inboundVideo || (report.bytesReceived || 0) >= (inboundVideo.bytesReceived || 0)) {
          inboundVideo = report;
        }
      } else if (report.type === "inbound-rtp" && report.kind === "audio") {
        if (!inboundAudio || (report.bytesReceived || 0) >= (inboundAudio.bytesReceived || 0)) {
          inboundAudio = report;
        }
      } else if (report.type === "outbound-rtp" && report.kind === "video") {
        outboundVideo = report;
      } else if (report.type === "local-candidate" || report.type === "remote-candidate") {
        candidates.set(report.id, report);
      } else if (report.type === "transport" && report.selectedCandidatePairId) {
        activePair = getById(report.selectedCandidatePairId) || activePair;
      } else if (report.type === "candidate-pair" && report.nominated && report.state === "succeeded") {
        activePair = activePair || report;
      }
    });

    const vKey = `in:video:${inboundVideo?.ssrc || "0"}`;
    const oKey = `out:video:${outboundVideo?.ssrc || "0"}`;
    const prevInV = prevMap.get(vKey) || null;
    const prevOutV = prevMap.get(oKey) || null;

    const { metrics, nextInboundBaseline, nextOutboundBaseline } = computeWebRtcIntervalStats(
      inboundVideo,
      outboundVideo,
      activePair,
      prevInV,
      prevOutV
    );
    if (nextInboundBaseline) prevMap.set(vKey, nextInboundBaseline);
    if (nextOutboundBaseline) prevMap.set(oKey, nextOutboundBaseline);

    let audioBitrateKbps = null;
    let audioConcealmentPct = null;
    if (inboundAudio) {
      const aKey = `in:audio:${inboundAudio.ssrc || "0"}`;
      const prevA = prevMap.get(aKey) || null;
      const tsA = typeof inboundAudio.timestamp === "number" ? inboundAudio.timestamp : null;
      if (prevA && tsA !== null && typeof prevA.timestamp === "number" && tsA > prevA.timestamp) {
        const dtMs = tsA - prevA.timestamp;
        const dBytes = counterDelta(inboundAudio.bytesReceived, prevA.bytesReceived);
        if (dBytes !== null && dtMs > 0) {
          audioBitrateKbps = (dBytes * 8) / dtMs;
        }
        const dConc = counterDelta(inboundAudio.concealedSamples, prevA.concealedSamples);
        const dTotal = counterDelta(
          inboundAudio.totalSamplesForConcealment || inboundAudio.totalSamplesReceived,
          prevA.totalSamples
        );
        if (dConc !== null && dTotal !== null && dTotal > 0) {
          audioConcealmentPct = Math.min(100, Math.max(0, (dConc / dTotal) * 100));
        }
      }
      prevMap.set(aKey, {
        timestamp: tsA,
        bytesReceived: inboundAudio.bytesReceived,
        concealedSamples: inboundAudio.concealedSamples,
        totalSamples: inboundAudio.totalSamplesForConcealment || inboundAudio.totalSamplesReceived,
      });
    }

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

    const resolution = inboundVideo?.frameHeight ? `${inboundVideo.frameHeight}p` : null;
    return {
      ...metrics,
      audioBitrateKbps,
      audioConcealmentPct,
      resolution,
    };
  }

  window.EdgeStreamMetricsHelpers = {
    counterDelta,
    computeWebRtcIntervalStats,
    collectPerSsrcStats,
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
        if (cfg.ai_telemetry_token) {
          resolvedTelemetryToken = cfg.ai_telemetry_token;
        }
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

    return { device_type: deviceType, device_os: deviceOs, browser };
  }

  function getBufferAhead(videoEl) {
    for (let i = 0; i < videoEl.buffered.length; i++) {
      if (videoEl.buffered.start(i) <= videoEl.currentTime && videoEl.currentTime <= videoEl.buffered.end(i)) {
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

  function roundOrNull(val, decimals = 1) {
    if (typeof val !== "number" || !Number.isFinite(val)) return null;
    return parseFloat(val.toFixed(decimals));
  }

  async function collectWebRtcStats(videoEl) {
    const webrtc = state.webrtc;
    const pc = webrtc?.pc;
    let resolution = videoEl?.videoHeight ? `${videoEl.videoHeight}p` : null;

    if (!pc) {
      ssrcBaselines.clear();
      prevInboundBaseline = null;
      prevOutboundBaseline = null;
      return { resolution };
    }

    try {
      const stats = await pc.getStats();
      const m = collectPerSsrcStats(stats, ssrcBaselines);

      if (m.bitrateKbps && statBitrate) {
        statBitrate.textContent =
          m.bitrateKbps >= 1000
            ? `${(m.bitrateKbps / 1000).toFixed(1)} Mbps`
            : `${Math.round(m.bitrateKbps)} kbps`;
      }

      return {
        ...m,
        resolution: m.resolution || resolution,
        connectionState: pc.connectionState || null,
        connEstabMs: webrtc?.connEstabMs ?? null,
        iceRestarts: webrtc?.iceRestarts ?? 0,
        iceFailures: webrtc?.iceFailures ?? 0,
      };
    } catch (_) {
      return { resolution };
    }
  }

  function updateRiskUI(riskScoreVal, warning, isPaused, isBuffering) {
    const pct = Math.round((riskScoreVal || 0) * 100);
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
    if (riskScore) riskScore.textContent = `${pct}%`;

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

  async function buildV2Sample(videoEl, eventType = "sample") {
    const dev = getDeviceInfo();
    const isPaused = Boolean(videoEl?.paused);
    const isBuffering = Boolean(videoEl && videoEl.readyState < 3 && !isPaused);
    const resolution = state.currentResolution || (videoEl?.videoHeight ? `${videoEl.videoHeight}p` : null);
    const bufferingDurationMs = drainBufferingDurationMs();
    seqNo += 1;

    if (state.mode === "live" && !state.liveHlsActive) {
      const rtc = await collectWebRtcStats(videoEl);
      const activeLiveId = state.trackedLiveSessionId || "live-broadcast";
      const estLatencyMs =
        rtc.rttMs != null || rtc.jitterBufferDelayMs != null
          ? Math.round((rtc.rttMs ? rtc.rttMs / 2 : 0) + (rtc.jitterBufferDelayMs || 0))
          : null;

      return {
        session_id: sessionId,
        role: "viewer",
        seq_no: seqNo,
        event_id: `${sessionId}:viewer:${seqNo}`,
        recorded_at: new Date().toISOString(),
        event_type: eventType,
        video_id: activeLiveId,
        video_title: state.videoTitle || "Live Broadcast",
        stream_mode: "live-webrtc",
        transport: "webrtc",
        ice_path: rtc.icePath || state.icePath || null,
        ice_candidate_type: rtc.iceCandidateType || null,
        selected_pair_id: rtc.selectedPairId || null,
        connection_state: rtc.connectionState || null,
        conn_estab_ms: rtc.connEstabMs,
        startup_time_ms: state.startupTimeMs ?? null,
        ice_restarts: rtc.iceRestarts ?? null,
        ice_failures: rtc.iceFailures ?? null,
        resolution: rtc.resolution || resolution,
        fps: roundOrNull(rtc.fps, 1),
        bitrate_kbps: roundOrNull(rtc.bitrateKbps, 1),
        audio_bitrate_kbps: roundOrNull(rtc.audioBitrateKbps, 1),
        outgoing_bitrate_kbps: roundOrNull(rtc.outgoingBitrateKbps, 1),
        available_bw_kbps: roundOrNull(rtc.availableOutgoingBitrateKbps, 1),
        packet_loss_pct: roundOrNull(rtc.packetLossPct, 2),
        retransmissions_delta: rtc.retransmissionsDelta,
        nack_delta: rtc.nackDelta,
        packets_discarded_delta: rtc.packetsDiscardedDelta,
        rtt_ms: roundOrNull(rtc.rttMs, 1),
        jitter_ms: roundOrNull(rtc.jitterMs, 2),
        jitter_buffer_delay_ms: roundOrNull(rtc.jitterBufferDelayMs, 1),
        jitter_buffer_target_ms: roundOrNull(rtc.jitterBufferTargetMs, 1),
        frames_received_delta: rtc.framesReceivedDelta,
        frames_decoded_delta: rtc.framesDecodedDelta,
        frames_rendered_delta: rtc.framesRenderedDelta,
        dropped_frames_delta: rtc.droppedFramesDelta,
        freeze_count_delta: rtc.freezeCountDelta,
        freeze_duration_ms: roundOrNull(rtc.freezeDurationMs, 1),
        audio_concealment_pct: roundOrNull(rtc.audioConcealmentPct, 2),
        buffering_duration_ms: bufferingDurationMs,
        live_edge_latency_ms: estLatencyMs,
        is_buffering: isBuffering,
        is_paused: isPaused,
        playback_time_s: videoEl ? roundOrNull(videoEl.currentTime || 0, 2) : null,
        device_type: dev.device_type,
        device_os: dev.device_os,
        browser: dev.browser,
        delivery_method: "Live WebRTC",
      };
    }

    const hls = state.hls;
    const bufferAhead = videoEl ? getBufferAhead(videoEl) : 0;
    const bitrateKbps = hls && typeof hls.bandwidthEstimate === "number" ? Math.round(hls.bandwidthEstimate / 1000) : null;
    const currentLevel = hls ? hls.currentLevel : null;
    const streamMode = state.mode === "live" ? "live-hls" : "vod";
    const vid = state.mode === "live" ? (state.trackedLiveSessionId || "live-broadcast") : state.videoId;

    return {
      session_id: sessionId,
      role: "viewer",
      seq_no: seqNo,
      event_id: `${sessionId}:viewer:${seqNo}`,
      recorded_at: new Date().toISOString(),
      event_type: eventType,
      video_id: vid,
      video_title: state.videoTitle || null,
      stream_mode: streamMode,
      transport: "hls",
      startup_time_ms: state.startupTimeMs ?? null,
      resolution,
      bitrate_kbps: bitrateKbps,
      buffer_duration_s: roundOrNull(bufferAhead, 3),
      dl_speed_kbps: state.lastFragSpeed ? roundOrNull(state.lastFragSpeed, 1) : null,
      dl_time_ms: state.lastFragDuration ? roundOrNull(state.lastFragDuration, 0) : null,
      buffering_duration_ms: bufferingDurationMs,
      live_edge_latency_ms: state.mode === "live" ? state.liveLatencyMs : null,
      is_buffering: isBuffering,
      is_paused: isPaused,
      playback_time_s: videoEl ? roundOrNull(videoEl.currentTime || 0, 2) : null,
      quality_level: currentLevel !== null ? String(currentLevel) : null,
      cache_status: state.lastCacheStatus || null,
      device_type: dev.device_type,
      device_os: dev.device_os,
      browser: dev.browser,
      delivery_method: state.mode === "live" ? "Live HLS" : "On-Demand HLS",
    };
  }

  function enqueueV2(sample) {
    if (v2Queue.length >= MAX_QUEUE_LEN) {
      v2Queue.shift(); // Bounded backpressure
    }
    v2Queue.push(sample);
  }

  async function flushV2Batch(useBeacon = false) {
    const aiServer = await resolveAiServerUrl();
    if (!aiServer || !v2Queue.length) return;
    const batch = v2Queue.splice(0, v2Queue.length);
    const body = JSON.stringify({
      schema_version: "2.0",
      sent_at: new Date().toISOString(),
      samples: batch,
    });
    const url = `${aiServer}/v2/telemetry/batch`;

    try {
      if (useBeacon && navigator.sendBeacon) {
        navigator.sendBeacon(url, new Blob([body], { type: "application/json" }));
        return;
      }
      const headers = { "Content-Type": "application/json" };
      if (resolvedTelemetryToken) {
        headers["Authorization"] = `Bearer ${resolvedTelemetryToken}`;
      }
      const res = await fetch(url, {
        method: "POST",
        headers,
        body,
        keepalive: Boolean(useBeacon),
        signal: AbortSignal.timeout(2500),
      });
      if (res.ok) {
        const data = await res.json().catch(() => null);
        if (data && typeof data.latest_risk_score === "number") {
          const last = batch[batch.length - 1];
          updateRiskUI(data.latest_risk_score, data.latest_risk_score >= 0.45, last.is_paused, last.is_buffering);
        }
      }
    } catch (_) {
      // Never impact playback if AI monitoring server is unreachable
    }
  }

  async function sendLegacyVodIngest(v2Sample) {
    const aiServer = await resolveAiServerUrl();
    if (!aiServer) return;
    const hitsDelta = state.pendingCacheHits || 0;
    const missesDelta = state.pendingCacheMisses || 0;
    const legacyPayload = {
      session_id: v2Sample.session_id,
      video_id: v2Sample.video_id,
      video_title: v2Sample.video_title,
      timestamp: v2Sample.recorded_at,
      playback_time_s: v2Sample.playback_time_s || 0,
      buffer_duration_s: v2Sample.buffer_duration_s ?? 0,
      bitrate_kbps: v2Sample.bitrate_kbps ?? 0,
      dl_speed_kbps: v2Sample.dl_speed_kbps ?? 0,
      dl_time_ms: v2Sample.dl_time_ms ?? 0,
      is_buffering: v2Sample.is_buffering,
      is_paused: v2Sample.is_paused,
      buffering_duration_ms: v2Sample.buffering_duration_ms || 0,
      playback_latency_ms: v2Sample.live_edge_latency_ms,
      quality_level: state.hls ? state.hls.currentLevel : -1,
      stream_mode: v2Sample.stream_mode,
      device_type: v2Sample.device_type,
      device_os: v2Sample.device_os,
      browser: v2Sample.browser,
      delivery_method: v2Sample.delivery_method,
      resolution: v2Sample.resolution,
      cache_status: v2Sample.cache_status,
      cache_hits_delta: hitsDelta,
      cache_misses_delta: missesDelta,
    };

    try {
      const res = await fetch(`${aiServer}/metrics/ingest`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(legacyPayload),
        signal: AbortSignal.timeout(3000),
      });
      if (res.ok) {
        if (hitsDelta) state.pendingCacheHits = Math.max(0, state.pendingCacheHits - hitsDelta);
        if (missesDelta) state.pendingCacheMisses = Math.max(0, state.pendingCacheMisses - missesDelta);
        const data = await res.json();
        const score = typeof data.buffering_risk_score === "number" ? data.buffering_risk_score : 0;
        updateRiskUI(score, data.warning === true, v2Sample.is_paused, v2Sample.is_buffering);
      }
    } catch (_) {}
  }

  // Expose immediate critical event reporter to player.js (buffering_start, ice_failure, hls_fallback)
  if (window.edgeStream) {
    window.edgeStream.emitTelemetryEvent = async (eventType) => {
      try {
        const videoEl = document.getElementById("videoEl");
        const sample = await buildV2Sample(videoEl, eventType || "event");
        enqueueV2(sample);
        await flushV2Batch(false);
      } catch (_) {}
    };
  }

  function startTelemetryLoops() {
    if (liveSampleTimer) clearInterval(liveSampleTimer);
    if (liveFlushTimer) clearInterval(liveFlushTimer);
    if (vodTimer) clearInterval(vodTimer);

    if (state.mode === "live") {
      // Sample WebRTC every 1s locally, submit aggregated batches every 2s
      liveSampleTimer = setInterval(async () => {
        const videoEl = document.getElementById("videoEl");
        if (!videoEl || (!state.webrtc?.pc && videoEl.readyState < 1)) return;
        const s = await buildV2Sample(videoEl, "sample");
        enqueueV2(s);
      }, LIVE_SAMPLE_INTERVAL_MS);

      liveFlushTimer = setInterval(() => {
        flushV2Batch(false);
      }, LIVE_FLUSH_INTERVAL_MS);
    } else {
      // VOD reports every 5s (keeps v1 VOD model UI working + sends to v2)
      vodTimer = setInterval(async () => {
        const videoEl = document.getElementById("videoEl");
        if (!videoEl || videoEl.readyState < 1) return;
        const s = await buildV2Sample(videoEl, "sample");
        enqueueV2(s);
        await Promise.all([sendLegacyVodIngest(s), flushV2Batch(false)]);
      }, VOD_REPORT_INTERVAL_MS);
    }
  }

  function sendDisconnectBeacon() {
    flushV2Batch(true);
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
  setTimeout(startTelemetryLoops, 1000);
})();
