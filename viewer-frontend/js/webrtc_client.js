/**
 * webrtc_client.js — Resilient MediaMTX-compatible WHIP (publish) & WHEP (playback) client.
 *
 * Implements WebRTC-HTTP Ingestion Protocol (WHIP) and WebRTC-HTTP Egress Protocol (WHEP)
 * compatible with bluenviron/mediamtx v1.x (MIT License: https://github.com/bluenviron/mediamtx).
 *
 * Includes:
 * - Fast bounded ICE gathering + trickle-ICE PATCH support
 * - RTCRtpSender encoding parameters & hysteresis-based adaptive bitrate (ABR) for publishers
 * - Jitter-buffer target tuning (jitterBufferTarget / playoutDelayHint) for low-latency playback
 * - Graceful disconnection detection, bounded reconnect/ICE-recovery, and clean teardown
 */
(function (global) {
  "use strict";

  // Quality tiers ordered from highest to lowest for broadcaster adaptive bitrate.
  const PUBLISH_QUALITY_TIERS = [
    { name: "720p", maxWidth: 1280, maxHeight: 720, maxBitrate: 1_800_000, maxFramerate: 30, scaleDown: 1.0 },
    { name: "540p", maxWidth: 960,  maxHeight: 540, maxBitrate: 1_100_000, maxFramerate: 30, scaleDown: 1.333 },
    { name: "480p", maxWidth: 854,  maxHeight: 480, maxBitrate: 750_000,   maxFramerate: 24, scaleDown: 1.5 },
    { name: "360p", maxWidth: 640,  maxHeight: 360, maxBitrate: 450_000,   maxFramerate: 20, scaleDown: 2.0 },
  ];

  const AUDIO_TARGET_BPS = 48_000;
  const DEFAULT_JITTER_BUFFER_MS = 120;
  const DISCONNECT_GRACE_MS = 2500;
  const MAX_AUTO_RECONNECTS = 2;

  function parseIceCredentials(sdp) {
    const ufragMatch = sdp.match(/a=ice-ufrag:([^\r\n]+)/);
    const pwdMatch = sdp.match(/a=ice-pwd:([^\r\n]+)/);
    return {
      ufrag: ufragMatch ? ufragMatch[1].trim() : "",
      pwd: pwdMatch ? pwdMatch[1].trim() : "",
    };
  }

  function resolveSignalingUrl(rawUrl) {
    const resolved = new URL(rawUrl, global.location.origin);
    if (global.location.protocol === "https:" && resolved.protocol === "http:") {
      resolved.protocol = "https:";
    }
    return resolved.toString();
  }

  function resolveResourceUrl(locationHeader, requestUrl) {
    if (!locationHeader) return null;
    if (/^https?:\/\//i.test(locationHeader)) {
      return resolveSignalingUrl(locationHeader);
    }
    const req = new URL(requestUrl, global.location.origin);
    // Preserve reverse-proxy prefix (e.g., /webrtc) if upstream returned an unprefixed root path.
    const prefixMatch = req.pathname.match(/^(\/[^/]+)\/live-/);
    if (prefixMatch && locationHeader.startsWith("/") && !locationHeader.startsWith(prefixMatch[1] + "/")) {
      return `${req.origin}${prefixMatch[1]}${locationHeader}`;
    }
    return new URL(locationHeader, req.origin).toString();
  }

  function parseLinkIceServers(linkHeader) {
    if (!linkHeader) return [];
    const servers = [];
    const entries = linkHeader.split(",");
    for (const entry of entries) {
      if (!/rel=["']?ice-server["']?/i.test(entry)) continue;
      const urlMatch = entry.match(/<([^>]+)>/);
      if (!urlMatch) continue;
      const item = { urls: [urlMatch[1].trim()] };
      const userMatch = entry.match(/username=["']([^"']+)["']/i);
      const credMatch = entry.match(/credential=["']([^"']+)["']/i);
      if (userMatch) item.username = userMatch[1];
      if (credMatch) item.credential = credMatch[1];
      servers.push(item);
    }
    return servers;
  }

  function preferH264ForPublishing(transceiver) {
    const codecs = global.RTCRtpSender?.getCapabilities?.("video")?.codecs || [];
    if (!codecs.length || typeof transceiver.setCodecPreferences !== "function") return;

    // MediaMTX fMP4 HLS muxer supports H.264, VP9, and AV1 (not VP8).
    // Prioritize Constrained Baseline H.264 first for broad decode/hardware support,
    // then remaining H.264, then VP9/AV1, keeping VP8 last.
    const scoreCodec = (codec) => {
      const mime = (codec.mimeType || "").toLowerCase();
      if (mime === "video/h264") {
        const fmtp = (codec.sdpFmtpLine || "").toLowerCase();
        return fmtp.includes("42e0") || fmtp.includes("4200") ? 0 : 1;
      }
      if (mime === "video/vp9") return 2;
      if (mime === "video/av1") return 3;
      if (mime === "video/vp8") return 4;
      return 5;
    };

    const ordered = [...codecs].sort((a, b) => scoreCodec(a) - scoreCodec(b));
    transceiver.setCodecPreferences(ordered);
  }

  function mergeIceServers(primaryList, secondaryList) {
    const merged = [];
    const seen = new Set();
    for (const entry of [...(primaryList || []), ...(secondaryList || [])]) {
      if (!entry || !entry.urls) continue;
      const urls = Array.isArray(entry.urls) ? entry.urls : [entry.urls];
      const key = `${urls.join("|")}|${entry.username || ""}`;
      if (seen.has(key)) continue;
      seen.add(key);
      merged.push({
        urls,
        ...(entry.username ? { username: entry.username } : {}),
        ...(entry.credential ? { credential: entry.credential } : {}),
      });
    }
    return merged;
  }

  function isUsableIceCandidate(cand) {
    const str = cand?.candidate || "";
    if (!str) return false;
    // Link-local 169.254.x.x or mDNS .local candidates often fail cross-network
    if (str.includes("169.254.") || str.includes(".local ")) return false;
    return (
      str.includes(" typ srflx") ||
      str.includes(" typ relay") ||
      str.includes(" typ host")
    );
  }

  function getTierIndexForProfile(profileName, sourceHeight) {
    const map = { "720p": 0, "540p": 1, "480p": 2, "360p": 3 };
    if (profileName && Object.prototype.hasOwnProperty.call(map, profileName)) {
      return map[profileName];
    }
    if (sourceHeight && sourceHeight <= 360) return 3;
    if (sourceHeight && sourceHeight <= 480) return 2;
    if (sourceHeight && sourceHeight <= 540) return 1;
    return 0;
  }

  class EdgeStreamWebRtcClient {
    /**
     * @param {Object} opts
     * @param {string} opts.url - WHIP or WHEP endpoint URL
     * @param {'publish'|'read'} opts.direction - publish (WHIP) or read (WHEP)
     * @param {string} [opts.token] - Optional Bearer token (for WHIP publish)
     * @param {Array} [opts.iceServers] - RTCIceServer list from origin API
     * @param {MediaStream} [opts.stream] - Local MediaStream when publishing
     * @param {HTMLVideoElement} [opts.videoEl] - Remote video element when reading
     * @param {string} [opts.qualityProfile] - Initial publish tier ('auto'|'720p'|'540p'|'480p'|'360p')
     * @param {boolean} [opts.adaptiveBitrate] - Enable hysteresis ABR for publisher (default true)
     * @param {number} [opts.jitterBufferTargetMs] - Target WebRTC receiver jitter buffer in ms
     * @param {number} [opts.maxReconnects] - Max automatic reconnect attempts on transient drops
     * @param {Function} [opts.onStateChange] - Called with state string
     * @param {Function} [opts.onIcePath] - Called with candidate pair summary ('direct'|'stun'|'relay')
     * @param {Function} [opts.onPublishStats] - Called periodically with publisher quality/ABR info
     * @param {Function} [opts.onError] - Called with Error
     */
    constructor(opts) {
      this.url = resolveSignalingUrl(opts.url);
      this.direction = opts.direction || "read";
      this.token = opts.token || "";
      this.iceServers = opts.iceServers || [];
      this.localStream = opts.stream || null;
      this.videoEl = opts.videoEl || null;
      this.qualityProfile = opts.qualityProfile || "auto";
      this.adaptiveBitrate = opts.adaptiveBitrate !== false;
      this.jitterBufferTargetMs = Number.isFinite(opts.jitterBufferTargetMs)
        ? opts.jitterBufferTargetMs
        : DEFAULT_JITTER_BUFFER_MS;
      this.maxReconnects = Number.isFinite(opts.maxReconnects)
        ? Math.max(0, opts.maxReconnects)
        : MAX_AUTO_RECONNECTS;

      this.onStateChange = opts.onStateChange || (() => {});
      this.onIcePath = opts.onIcePath || (() => {});
      this.onPublishStats = opts.onPublishStats || (() => {});
      this.onError = opts.onError || (() => {});

      this.pc = null;
      this.resourceUrl = null;
      this.etag = "*";
      this.remoteStream = null;
      this.closed = false;

      this._pendingCandidates = [];
      this._sentInitialOffer = false;
      this._iceTimer = null;
      this._iceSettleTimer = null;
      this._disconnectTimer = null;
      this._reconnectTimer = null;
      this._abrTimer = null;
      this._abortController = null;
      this._reconnectAttempts = 0;
      this._reconnecting = false;
      this._hasConnectedOnce = false;
      this._terminalFailureNotified = false;

      this._videoSender = null;
      this._audioSender = null;
      this._tierIndex = getTierIndexForProfile(
        this.qualityProfile === "auto" ? "720p" : this.qualityProfile,
        null
      );
      this._minTierIndex = this._tierIndex;
      this._prevOutStats = null;
      this._badHealthStreak = 0;
      this._goodHealthStreak = 0;
      this._lastTierChangeAt = 0;
    }

    _authHeaders(extra = {}) {
      const headers = { ...extra };
      if (this.token) {
        headers["Authorization"] = `Bearer ${this.token}`;
      }
      return headers;
    }

    async _discoverIceServers() {
      try {
        const res = await fetch(this.url, {
          method: "OPTIONS",
          headers: this._authHeaders(),
          credentials: "omit",
          cache: "no-store",
          signal: AbortSignal.timeout(1200),
        });
        if (!res.ok) return [];
        const link = res.headers.get("Link");
        return parseLinkIceServers(link);
      } catch (_) {
        return [];
      }
    }

    async _sendTrickleCandidates(candidates) {
      if (!this.resourceUrl || !candidates.length || this.closed) return;
      const localSdp = this.pc?.localDescription?.sdp || "";
      const { ufrag, pwd } = parseIceCredentials(localSdp);
      if (!ufrag || !pwd) return;

      const byMid = new Map();
      for (const c of candidates) {
        const mid = c.sdpMid || "0";
        if (!byMid.has(mid)) byMid.set(mid, []);
        byMid.get(mid).push(c.candidate);
      }

      const lines = [`a=ice-ufrag:${ufrag}`, `a=ice-pwd:${pwd}`];
      for (const [mid, list] of byMid.entries()) {
        lines.push(`a=mid:${mid}`);
        for (const cand of list) {
          lines.push(`a=${cand}`);
        }
      }

      try {
        await fetch(this.resourceUrl, {
          method: "PATCH",
          headers: this._authHeaders({
            "Content-Type": "application/trickle-ice-sdpfrag",
            "If-Match": this.etag || "*",
          }),
          body: lines.join("\r\n") + "\r\n",
          cache: "no-store",
        });
      } catch (_) {
        // Non-fatal if server already received candidates in the initial SDP offer.
      }
    }

    async _inspectSelectedIcePath() {
      if (!this.pc || this.closed) return;
      try {
        const stats = await this.pc.getStats();
        let activePair = null;
        const candidates = new Map();
        stats.forEach((report) => {
          if (report.type === "local-candidate" || report.type === "remote-candidate") {
            candidates.set(report.id, report);
          } else if (report.type === "transport" && report.selectedCandidatePairId) {
            activePair = stats.get(report.selectedCandidatePairId) || activePair;
          } else if (report.type === "candidate-pair" && report.nominated && report.state === "succeeded") {
            activePair = activePair || report;
          }
        });
        if (!activePair) return;
        const local = candidates.get(activePair.localCandidateId);
        const remote = candidates.get(activePair.remoteCandidateId);
        const types = [local?.candidateType, remote?.candidateType];
        if (types.includes("relay")) {
          this.onIcePath("relay");
        } else if (types.includes("srflx") || types.includes("prflx")) {
          this.onIcePath("stun");
        } else if (types.includes("host")) {
          this.onIcePath("host");
        }
      } catch (_) {
        // Ignore stats failures
      }
    }

    async _applyPublisherEncodingParams(tierIdx) {
      const tier = PUBLISH_QUALITY_TIERS[tierIdx] || PUBLISH_QUALITY_TIERS[0];
      if (this._videoSender && typeof this._videoSender.getParameters === "function") {
        try {
          const params = this._videoSender.getParameters() || {};
          if (!Array.isArray(params.encodings) || params.encodings.length === 0) {
            params.encodings = [{}];
          }
          params.degradationPreference = "balanced";
          params.encodings[0] = {
            ...params.encodings[0],
            maxBitrate: tier.maxBitrate,
            maxFramerate: tier.maxFramerate,
            scaleResolutionDownBy: tier.scaleDown,
            priority: "medium",
            networkPriority: "medium",
          };
          await this._videoSender.setParameters(params);
        } catch (err) {
          console.warn("Could not apply video RTCRtpSender parameters:", err);
        }
      }

      if (this._audioSender && typeof this._audioSender.getParameters === "function") {
        try {
          const aparams = this._audioSender.getParameters() || {};
          if (!Array.isArray(aparams.encodings) || aparams.encodings.length === 0) {
            aparams.encodings = [{}];
          }
          // Preserve crisp audio even when video adapts down
          aparams.encodings[0] = {
            ...aparams.encodings[0],
            maxBitrate: AUDIO_TARGET_BPS,
            priority: "high",
            networkPriority: "high",
          };
          await this._audioSender.setParameters(aparams);
        } catch (_) {
          // Audio parameter tuning is best-effort across browsers
        }
      }
    }

    _startPublisherAbrLoop() {
      this._stopPublisherAbrLoop();
      if (this.direction !== "publish") return;

      this._abrTimer = setInterval(async () => {
        if (this.closed || !this.pc || this.pc.connectionState !== "connected") return;
        try {
          const stats = await this.pc.getStats();
          let outVideo = null;
          let remoteInVideo = null;
          let activePair = null;

          stats.forEach((report) => {
            if (report.type === "outbound-rtp" && report.kind === "video") {
              outVideo = report;
            } else if (report.type === "remote-inbound-rtp" && report.kind === "video") {
              remoteInVideo = report;
            } else if (report.type === "transport" && report.selectedCandidatePairId) {
              activePair = stats.get(report.selectedCandidatePairId) || activePair;
            } else if (report.type === "candidate-pair" && report.nominated && report.state === "succeeded") {
              activePair = activePair || report;
            }
          });

          if (!outVideo) return;

          const now = outVideo.timestamp || performance.now();
          let sendKbps = 0;
          let retransmitPct = 0;
          if (this._prevOutStats && now > this._prevOutStats.ts) {
            const dtMs = now - this._prevOutStats.ts;
            const dBytes = Math.max(0, (outVideo.bytesSent || 0) - this._prevOutStats.bytes);
            const dPkts = Math.max(0, (outVideo.packetsSent || 0) - this._prevOutStats.pkts);
            const dRetx = Math.max(0, (outVideo.retransmittedPacketsSent || 0) - this._prevOutStats.retx);
            sendKbps = (dBytes * 8) / dtMs;
            if (dPkts > 0) retransmitPct = (dRetx / dPkts) * 100;
          }
          this._prevOutStats = {
            ts: now,
            bytes: outVideo.bytesSent || 0,
            pkts: outVideo.packetsSent || 0,
            retx: outVideo.retransmittedPacketsSent || 0,
          };

          const availOutKbps =
            typeof activePair?.availableOutgoingBitrate === "number"
              ? activePair.availableOutgoingBitrate / 1000
              : null;
          const rttMs =
            typeof remoteInVideo?.roundTripTime === "number"
              ? remoteInVideo.roundTripTime * 1000
              : (typeof activePair?.currentRoundTripTime === "number"
                  ? activePair.currentRoundTripTime * 1000
                  : null);
          const lossFrac =
            typeof remoteInVideo?.fractionLost === "number"
              ? remoteInVideo.fractionLost * 100
              : 0;
          const limitation = outVideo.qualityLimitationReason || "none";
          const currentTier = PUBLISH_QUALITY_TIERS[this._tierIndex];

          this.onPublishStats({
            tier: currentTier.name,
            maxBitrateKbps: Math.round(currentTier.maxBitrate / 1000),
            sendBitrateKbps: Math.round(sendKbps),
            availableBitrateKbps: availOutKbps !== null ? Math.round(availOutKbps) : null,
            rttMs: rttMs !== null ? Math.round(rttMs) : null,
            lossPct: Number(lossFrac.toFixed(2)),
            retransmitPct: Number(retransmitPct.toFixed(2)),
            limitation,
            fps: outVideo.framesPerSecond ? Math.round(outVideo.framesPerSecond) : null,
          });

          if (!this.adaptiveBitrate || this.qualityProfile !== "auto") return;

          const nowMs = Date.now();
          const tierMaxKbps = currentTier.maxBitrate / 1000;
          const isBandwidthStarved =
            (availOutKbps !== null && availOutKbps > 0 && availOutKbps < tierMaxKbps * 0.72) ||
            limitation === "bandwidth";
          const isCpuLimited = limitation === "cpu";
          const isLossHigh = lossFrac >= 4.0 || retransmitPct >= 6.0;
          const isRttHigh = rttMs !== null && rttMs >= 350;

          if (isBandwidthStarved || isCpuLimited || isLossHigh || isRttHigh) {
            this._badHealthStreak += 1;
            this._goodHealthStreak = 0;
            // Step down after 2 consecutive degraded windows (4s) with >=8s cooldown
            if (
              this._badHealthStreak >= 2 &&
              this._tierIndex < PUBLISH_QUALITY_TIERS.length - 1 &&
              nowMs - this._lastTierChangeAt >= 8000
            ) {
              this._tierIndex += 1;
              this._badHealthStreak = 0;
              this._lastTierChangeAt = nowMs;
              await this._applyPublisherEncodingParams(this._tierIndex);
            }
          } else {
            this._badHealthStreak = 0;
            const nextTier = PUBLISH_QUALITY_TIERS[this._tierIndex - 1];
            const hasHeadroom =
              nextTier &&
              (availOutKbps === null || availOutKbps >= (nextTier.maxBitrate / 1000) * 1.25) &&
              lossFrac < 1.0 &&
              (rttMs === null || rttMs < 180) &&
              limitation === "none";

            if (hasHeadroom) {
              this._goodHealthStreak += 1;
              // Gradual recovery after 10 consecutive healthy windows (~20s) + 25s cooldown
              if (
                this._goodHealthStreak >= 10 &&
                this._tierIndex > this._minTierIndex &&
                nowMs - this._lastTierChangeAt >= 25000
              ) {
                this._tierIndex -= 1;
                this._goodHealthStreak = 0;
                this._lastTierChangeAt = nowMs;
                await this._applyPublisherEncodingParams(this._tierIndex);
              }
            } else {
              this._goodHealthStreak = 0;
            }
          }
        } catch (_) {
          // Ignore transient stats errors
        }
      }, 2000);
    }

    _stopPublisherAbrLoop() {
      if (this._abrTimer) {
        clearInterval(this._abrTimer);
        this._abrTimer = null;
      }
      this._prevOutStats = null;
    }

    _clearTimers() {
      if (this._iceTimer) {
        clearTimeout(this._iceTimer);
        this._iceTimer = null;
      }
      if (this._iceSettleTimer) {
        clearTimeout(this._iceSettleTimer);
        this._iceSettleTimer = null;
      }
      if (this._disconnectTimer) {
        clearTimeout(this._disconnectTimer);
        this._disconnectTimer = null;
      }
      if (this._reconnectTimer) {
        clearTimeout(this._reconnectTimer);
        this._reconnectTimer = null;
      }
      this._stopPublisherAbrLoop();
    }

    _teardownPeerOnly(useBeacon = false) {
      if (this._abortController) {
        try { this._abortController.abort(); } catch (_) {}
        this._abortController = null;
      }

      if (this.resourceUrl) {
        const url = this.resourceUrl;
        this.resourceUrl = null;
        try {
          fetch(url, {
            method: "DELETE",
            headers: this._authHeaders(),
            keepalive: Boolean(useBeacon),
            cache: "no-store",
          }).catch(() => {});
        } catch (_) {}
      }

      if (this.pc) {
        try {
          this.pc.onconnectionstatechange = null;
          this.pc.oniceconnectionstatechange = null;
          this.pc.onicegatheringstatechange = null;
          this.pc.onicecandidate = null;
          this.pc.ontrack = null;
          this.pc.close();
        } catch (_) {}
        this.pc = null;
      }
      this._videoSender = null;
      this._audioSender = null;
      this._pendingCandidates = [];
      this._sentInitialOffer = false;
    }

    async _attemptReconnect(reason) {
      if (this.closed || this._reconnecting) return;
      if (!this._hasConnectedOnce || this._reconnectAttempts >= this.maxReconnects) {
        this._notifyTerminalFailure(reason);
        return;
      }

      this._reconnecting = true;
      this._reconnectAttempts += 1;
      const delayMs = this._reconnectAttempts === 1 ? 800 : 2000;
      this.onStateChange("reconnecting");

      this._clearTimers();
      this._teardownPeerOnly(false);

      this._reconnectTimer = setTimeout(async () => {
        if (this.closed) return;
        try {
          await this._connectSession();
          this._reconnecting = false;
        } catch (err) {
          this._reconnecting = false;
          if (this._reconnectAttempts < this.maxReconnects) {
            this._attemptReconnect(err?.message || reason);
          } else {
            this._notifyTerminalFailure(err?.message || reason);
          }
        }
      }, delayMs);
    }

    _notifyTerminalFailure(reason) {
      if (this.closed || this._terminalFailureNotified) return;
      this._terminalFailureNotified = true;
      this._clearTimers();
      this.onStateChange("failed");
      this.onError(new Error(reason || "WebRTC media connection failed. Check firewall/UDP or TURN relay."));
    }

    _applyReceiverJitterTarget(receiver) {
      if (!receiver || !Number.isFinite(this.jitterBufferTargetMs)) return;
      try {
        if ("jitterBufferTarget" in receiver) {
          receiver.jitterBufferTarget = this.jitterBufferTargetMs;
        } else if ("playoutDelayHint" in receiver) {
          receiver.playoutDelayHint = Math.max(0.05, this.jitterBufferTargetMs / 1000);
        }
      } catch (_) {}
    }

    async _connectSession() {
      if (this.closed) return;

      const discovered = await this._discoverIceServers();
      const iceServers = mergeIceServers(this.iceServers, discovered);
      if (this.closed) return;

      const pc = new RTCPeerConnection({
        iceServers,
        iceCandidatePoolSize: 2,
      });
      this.pc = pc;
      this._pendingCandidates = [];
      this._sentInitialOffer = false;

      if (this.direction === "publish") {
        if (!this.localStream) {
          throw new Error("Local camera/microphone stream is required to publish.");
        }
        const videoTrack = this.localStream.getVideoTracks()[0];
        const trackHeight = videoTrack?.getSettings?.()?.height || null;
        if (this.qualityProfile === "auto") {
          this._tierIndex = getTierIndexForProfile("720p", trackHeight);
          this._minTierIndex = this._tierIndex;
        }

        for (const track of this.localStream.getTracks()) {
          const transceiver = pc.addTransceiver(track, {
            direction: "sendonly",
            streams: [this.localStream],
          });
          if (track.kind === "video") {
            this._videoSender = transceiver.sender;
            try {
              preferH264ForPublishing(transceiver);
            } catch (err) {
              console.warn("Could not prioritize H.264 for the live publisher:", err);
            }
          } else if (track.kind === "audio") {
            this._audioSender = transceiver.sender;
          }
        }
        await this._applyPublisherEncodingParams(this._tierIndex);
      } else {
        this.remoteStream = new MediaStream();
        pc.addTransceiver("video", { direction: "recvonly" });
        pc.addTransceiver("audio", { direction: "recvonly" });
        pc.ontrack = (event) => {
          this._applyReceiverJitterTarget(event.receiver);
          if (event.track) {
            const exists = this.remoteStream.getTracks().some((t) => t.id === event.track.id);
            if (!exists) {
              this.remoteStream.addTrack(event.track);
            }
          }
          if (event.streams && event.streams[0]) {
            for (const track of event.streams[0].getTracks()) {
              if (!this.remoteStream.getTracks().some((t) => t.id === track.id)) {
                this.remoteStream.addTrack(track);
              }
            }
          }
          if (this.videoEl && this.videoEl.srcObject !== this.remoteStream) {
            this.videoEl.srcObject = this.remoteStream;
          }
        };
      }

      const handleDisconnect = () => {
        if (this.closed || this._reconnecting) return;
        this.onStateChange("disconnected");
        if (!this._disconnectTimer) {
          this._disconnectTimer = setTimeout(() => {
            this._disconnectTimer = null;
            if (!this.closed && this.pc && ["disconnected", "failed"].includes(this.pc.connectionState)) {
              this._attemptReconnect("WebRTC connection interrupted.");
            }
          }, DISCONNECT_GRACE_MS);
        }
      };

      const handleConnected = () => {
        if (this.closed) return;
        if (this._disconnectTimer) {
          clearTimeout(this._disconnectTimer);
          this._disconnectTimer = null;
        }
        this._hasConnectedOnce = true;
        this._reconnectAttempts = 0;
        this._terminalFailureNotified = false;
        this.onStateChange("connected");
        this._inspectSelectedIcePath();
        if (this.direction === "publish") {
          this._startPublisherAbrLoop();
        }
      };

      pc.onconnectionstatechange = () => {
        if (this.closed) return;
        const st = pc.connectionState;
        if (st === "connected") {
          handleConnected();
        } else if (st === "failed") {
          this._attemptReconnect("WebRTC media connection failed. Check firewall/UDP or TURN relay.");
        } else if (st === "disconnected") {
          handleDisconnect();
        } else if (st === "closed" && !this._reconnecting) {
          this.onStateChange("closed");
        }
      };

      pc.oniceconnectionstatechange = () => {
        if (this.closed) return;
        const ist = pc.iceConnectionState;
        if (ist === "connected" || ist === "completed") {
          handleConnected();
        } else if (ist === "disconnected") {
          handleDisconnect();
        } else if (ist === "failed") {
          this._attemptReconnect("WebRTC ICE connection failed.");
        }
      };

      const gatheringDone = new Promise((resolve) => {
        let resolved = false;
        let sawUsable = false;
        const finish = () => {
          if (!resolved) {
            resolved = true;
            if (this._iceTimer) {
              clearTimeout(this._iceTimer);
              this._iceTimer = null;
            }
            if (this._iceSettleTimer) {
              clearTimeout(this._iceSettleTimer);
              this._iceSettleTimer = null;
            }
            resolve();
          }
        };

        pc.onicecandidate = (ev) => {
          if (this.closed) return;
          if (!ev.candidate) {
            finish();
            return;
          }
          if (this._sentInitialOffer) {
            this._sendTrickleCandidates([ev.candidate]);
          } else {
            this._pendingCandidates.push(ev.candidate);
            if (!sawUsable && isUsableIceCandidate(ev.candidate)) {
              sawUsable = true;
              // Allow a short 300ms settle window for additional reflexive/relay candidates
              this._iceSettleTimer = setTimeout(finish, 300);
            }
          }
        };

        pc.onicegatheringstatechange = () => {
          if (pc.iceGatheringState === "complete") finish();
        };

        this._iceTimer = setTimeout(finish, 800);
      });

      const offer = await pc.createOffer();
      await pc.setLocalDescription(offer);
      await gatheringDone;
      if (this.closed) return;

      const sdpToSend = pc.localDescription ? pc.localDescription.sdp : offer.sdp;
      this._sentInitialOffer = true;

      this._abortController = new AbortController();
      const timeoutId = setTimeout(() => {
        try { this._abortController?.abort(); } catch (_) {}
      }, 6000);

      let response;
      try {
        response = await fetch(this.url, {
          method: "POST",
          headers: this._authHeaders({
            "Content-Type": "application/sdp",
          }),
          body: sdpToSend,
          cache: "no-store",
          signal: this._abortController.signal,
        });
      } finally {
        clearTimeout(timeoutId);
        this._abortController = null;
      }

      if (!response.ok) {
        const errBody = await response.text().catch(() => "");
        const msg = errBody.trim() || `Signaling rejected (${response.status})`;
        throw new Error(msg);
      }

      this.resourceUrl = resolveResourceUrl(response.headers.get("Location"), this.url);
      this.etag = response.headers.get("ETag") || "*";
      const answerSdp = await response.text();
      if (this.closed) return;

      await pc.setRemoteDescription({ type: "answer", sdp: answerSdp });

      if (this._pendingCandidates.length) {
        const queued = this._pendingCandidates.splice(0, this._pendingCandidates.length);
        this._sendTrickleCandidates(queued);
      }
    }

    async start() {
      if (this.closed) return;
      this._terminalFailureNotified = false;
      this.onStateChange("connecting");
      await this._connectSession();
    }

    stop(useBeacon = false) {
      if (this.closed) return;
      this.closed = true;
      this._clearTimers();
      this._teardownPeerOnly(useBeacon);
    }
  }

  EdgeStreamWebRtcClient.QUALITY_TIERS = PUBLISH_QUALITY_TIERS;
  global.EdgeStreamWebRtcClient = EdgeStreamWebRtcClient;
})(window);
