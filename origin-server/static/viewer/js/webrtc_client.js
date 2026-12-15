/**
 * webrtc_client.js — Minimal MediaMTX-compatible WHIP (publish) & WHEP (playback) client.
 *
 * Implements WebRTC-HTTP Ingestion Protocol (WHIP) and WebRTC-HTTP Egress Protocol (WHEP)
 * compatible with bluenviron/mediamtx v1.12.0 (MIT License: https://github.com/bluenviron/mediamtx).
 */
(function (global) {
  "use strict";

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
    // Prioritize Constrained Baseline H.264 first for broad decode compatibility,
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

  class EdgeStreamWebRtcClient {
    /**
     * @param {Object} opts
     * @param {string} opts.url - WHIP or WHEP endpoint URL
     * @param {'publish'|'read'} opts.direction - publish (WHIP) or read (WHEP)
     * @param {string} [opts.token] - Optional Bearer token (for WHIP publish)
     * @param {Array} [opts.iceServers] - RTCIceServer list from origin API
     * @param {MediaStream} [opts.stream] - Local MediaStream when publishing
     * @param {HTMLVideoElement} [opts.videoEl] - Remote video element when reading
     * @param {Function} [opts.onStateChange] - Called with state string
     * @param {Function} [opts.onIcePath] - Called with candidate pair summary ('direct'|'stun'|'relay')
     * @param {Function} [opts.onError] - Called with Error
     */
    constructor(opts) {
      this.url = resolveSignalingUrl(opts.url);
      this.direction = opts.direction || "read";
      this.token = opts.token || "";
      this.iceServers = opts.iceServers || [];
      this.localStream = opts.stream || null;
      this.videoEl = opts.videoEl || null;
      this.onStateChange = opts.onStateChange || (() => {});
      this.onIcePath = opts.onIcePath || (() => {});
      this.onError = opts.onError || (() => {});

      this.pc = null;
      this.resourceUrl = null;
      this.etag = "*";
      this.remoteStream = null;
      this.closed = false;
      this._pendingCandidates = [];
      this._sentInitialOffer = false;
      this._iceTimer = null;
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
          signal: AbortSignal.timeout(1500),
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
          this.onIcePath("direct");
        }
      } catch (_) {
        // Ignore stats failures
      }
    }

    async start() {
      if (this.closed) return;
      this.onStateChange("connecting");

      const discovered = await this._discoverIceServers();
      const iceServers = mergeIceServers(this.iceServers, discovered);
      if (this.closed) return;

      const pc = new RTCPeerConnection({ iceServers });
      this.pc = pc;

      if (this.direction === "publish") {
        if (!this.localStream) {
          throw new Error("Local camera/microphone stream is required to publish.");
        }
        for (const track of this.localStream.getTracks()) {
          const transceiver = pc.addTransceiver(track, {
            direction: "sendonly",
            streams: [this.localStream],
          });
          if (track.kind === "video") {
            try {
              preferH264ForPublishing(transceiver);
            } catch (err) {
              console.warn("Could not prioritize H.264 for the live publisher:", err);
            }
          }
        }
      } else {
        this.remoteStream = new MediaStream();
        pc.addTransceiver("video", { direction: "recvonly" });
        pc.addTransceiver("audio", { direction: "recvonly" });
        pc.ontrack = (event) => {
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

      pc.onconnectionstatechange = () => {
        if (this.closed) return;
        const st = pc.connectionState;
        if (st === "connected") {
          this.onStateChange("connected");
          this._inspectSelectedIcePath();
        } else if (st === "failed") {
          this.onStateChange("failed");
          this.onError(new Error("WebRTC media connection failed. Check firewall/UDP or TURN relay."));
        } else if (st === "disconnected") {
          this.onStateChange("disconnected");
        } else if (st === "closed") {
          this.onStateChange("closed");
        }
      };

      pc.oniceconnectionstatechange = () => {
        if (this.closed) return;
        if (pc.iceConnectionState === "failed") {
          this.onStateChange("failed");
        } else if (pc.iceConnectionState === "connected" || pc.iceConnectionState === "completed") {
          this._inspectSelectedIcePath();
        }
      };

      const gatheringDone = new Promise((resolve) => {
        let resolved = false;
        const finish = () => {
          if (!resolved) {
            resolved = true;
            if (this._iceTimer) clearTimeout(this._iceTimer);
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
          }
        };

        pc.onicegatheringstatechange = () => {
          if (pc.iceGatheringState === "complete") finish();
        };

        this._iceTimer = setTimeout(finish, 1200);
      });

      const offer = await pc.createOffer();
      await pc.setLocalDescription(offer);
      await gatheringDone;
      if (this.closed) return;

      const sdpToSend = pc.localDescription ? pc.localDescription.sdp : offer.sdp;
      this._sentInitialOffer = true;

      const response = await fetch(this.url, {
        method: "POST",
        headers: this._authHeaders({
          "Content-Type": "application/sdp",
        }),
        body: sdpToSend,
        cache: "no-store",
      });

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

    stop(useBeacon = false) {
      if (this.closed) return;
      this.closed = true;
      if (this._iceTimer) {
        clearTimeout(this._iceTimer);
        this._iceTimer = null;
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
        } catch (_) {
          // Ignore teardown errors on unload
        }
      }

      if (this.pc) {
        try {
          this.pc.onconnectionstatechange = null;
          this.pc.oniceconnectionstatechange = null;
          this.pc.onicecandidate = null;
          this.pc.ontrack = null;
          this.pc.close();
        } catch (_) {}
        this.pc = null;
      }
    }
  }

  global.EdgeStreamWebRtcClient = EdgeStreamWebRtcClient;
})(window);
