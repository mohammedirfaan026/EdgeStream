/**
 * Node.js unit tests for viewer transport selection, interval-delta WebRTC stats,
 * and WebRTC client tier/ICE helpers.
 *
 * Run:
 *   node --test experiments/network_tests/test_live_transport_and_metrics.mjs
 */
import test from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import vm from "node:vm";
import path from "node:path";
import { fileURLToPath } from "node:url";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const repoRoot = path.resolve(__dirname, "../..");

function createStubElement() {
  return {
    hidden: false,
    disabled: false,
    textContent: "",
    value: "",
    innerHTML: "",
    srcObject: null,
    style: {},
    classList: { toggle() {}, add() {}, remove() {} },
    setAttribute() {},
    getAttribute() { return "false"; },
    addEventListener() {},
    removeAttribute() {},
    querySelectorAll() { return []; },
    canPlayType() { return ""; },
  };
}

function loadScriptInSandbox(relPath, extraGlobals = {}) {
  const code = fs.readFileSync(path.join(repoRoot, relPath), "utf8");
  const windowObj = {
    location: {
      origin: "https://edgestream-viewer.vercel.app",
      hostname: "edgestream-viewer.vercel.app",
      protocol: "https:",
      search: "",
      pathname: "/player.html",
    },
    addEventListener() {},
    ...extraGlobals,
  };
  const ctx = vm.createContext({
    window: windowObj,
    global: windowObj,
    document: {
      documentElement: { getAttribute: () => "dark", setAttribute() {} },
      getElementById: () => createStubElement(),
      addEventListener() {},
      querySelectorAll: () => [],
      pictureInPictureEnabled: false,
    },
    navigator: { userAgent: "Mozilla/5.0 Chrome/126.0" },
    URL,
    URLSearchParams,
    AbortSignal,
    AbortController,
    crypto,
    console,
    setTimeout: (fn, ms, ...args) => {
      const t = setTimeout(fn, ms, ...args);
      if (typeof t.unref === "function") t.unref();
      return t;
    },
    clearTimeout,
    setInterval: (fn, ms, ...args) => {
      const t = setInterval(fn, ms, ...args);
      if (typeof t.unref === "function") t.unref();
      return t;
    },
    clearInterval,
    MediaStream: class {},
    RTCPeerConnection: class {},
    RTCRtpSender: { getCapabilities: () => ({ codecs: [] }) },
    Hls: { isSupported: () => true, Events: {}, ErrorTypes: {}, ErrorDetails: {} },
    fetch: async () => ({ ok: false, json: async () => ({}) }),
  });
  ctx.global = windowObj;
  ctx.window = windowObj;
  vm.runInContext(code, ctx, { filename: relPath });
  return windowObj;
}

test("Vercel-hosted viewer defaults to WebRTC primary and respects explicit overrides", () => {
  const win = loadScriptInSandbox("viewer-frontend/js/player.js", {
    location: {
      origin: "https://edgestream-viewer.vercel.app",
      hostname: "edgestream-viewer.vercel.app",
      protocol: "https:",
      search: "?mode=live",
      pathname: "/player.html",
    },
  });

  // Default on .vercel.app MUST be webrtc, NOT hls
  const vercelDefault = win.resolveLiveTransportPolicy({ serverTransport: "webrtc" });
  assert.equal(vercelDefault.primary, "webrtc");
  assert.equal(vercelDefault.allowFallback, true);

  // Explicit query ?transport=webrtc overrides server HLS default
  const explicitWebRtc = win.resolveLiveTransportPolicy({
    queryTransport: "webrtc",
    serverTransport: "hls",
  });
  assert.equal(explicitWebRtc.primary, "webrtc");
  assert.equal(explicitWebRtc.explicit, true);

  // Explicit ?transport=hls overrides EDGESTREAM_CONFIG.liveTransport
  const explicitHls = win.resolveLiveTransportPolicy({
    queryTransport: "hls",
    configTransport: "webrtc",
    serverTransport: "webrtc",
  });
  assert.equal(explicitHls.primary, "hls");
  assert.equal(explicitHls.explicit, true);

  // EDGESTREAM_CONFIG.liveTransport overrides server default
  const cfgHls = win.resolveLiveTransportPolicy({
    configTransport: "hls",
    serverTransport: "webrtc",
  });
  assert.equal(cfgHls.primary, "hls");
  assert.equal(cfgHls.explicit, true);
});

test("WebRTC telemetry uses interval deltas, handles counter resets, and avoids zero division", () => {
  const win = loadScriptInSandbox("viewer-frontend/js/metrics.js", {
    edgeStream: {
      mode: "live",
      sessionId: "test-sess",
      accumulatedBufferingMs: 0,
      bufferingStartedAt: null,
    },
  });

  const { computeWebRtcIntervalStats } = win.EdgeStreamMetricsHelpers;

  // Sample 1: establishes baseline (deltas are null, jitter reported)
  const s1 = computeWebRtcIntervalStats(
    {
      timestamp: 1000,
      bytesReceived: 500_000,
      packetsReceived: 1000,
      packetsLost: 50,
      retransmittedPacketsReceived: 5,
      framesReceived: 150,
      framesDecoded: 150,
      framesDropped: 1,
      freezeCount: 0,
      totalFreezesDuration: 0,
      jitter: 0.015,
      jitterBufferDelay: 1.5,
      jitterBufferEmittedCount: 150,
    },
    null,
    { currentRoundTripTime: 0.04, availableOutgoingBitrate: 2_500_000 },
    null,
    null
  );
  assert.equal(s1.metrics.packetLossPct, null);
  assert.equal(s1.metrics.jitterMs, 15);
  assert.equal(s1.metrics.rttMs, 40);

  // Sample 2: burst loss of 10 out of 200 packets -> 5.0% interval loss
  const s2 = computeWebRtcIntervalStats(
    {
      timestamp: 6000,
      bytesReceived: 1_500_000,
      packetsReceived: 1190,
      packetsLost: 60,
      retransmittedPacketsReceived: 15,
      framesReceived: 300,
      framesDecoded: 298,
      framesDropped: 3,
      freezeCount: 1,
      totalFreezesDuration: 0.25,
      jitter: 0.02,
      jitterBufferDelay: 18.0,
      jitterBufferEmittedCount: 300,
    },
    null,
    { currentRoundTripTime: 0.05 },
    s1.nextInboundBaseline,
    s1.nextOutboundBaseline
  );
  assert.equal(Number(s2.metrics.packetLossPct.toFixed(2)), 5.0);
  assert.equal(s2.metrics.retransmissionsDelta, 10);
  assert.equal(s2.metrics.droppedFramesDelta, 2);
  assert.equal(s2.metrics.freezeCountDelta, 1);
  assert.equal(s2.metrics.freezeDurationMs, 250);
  // (18.0 - 1.5) / (300 - 150) * 1000 = 110ms
  assert.equal(Math.round(s2.metrics.jitterBufferDelayMs), 110);
  // 1,000,000 bytes * 8 / 5000ms = 1600 kbps
  assert.equal(Math.round(s2.metrics.bitrateKbps), 1600);

  // Sample 3: clean recovery (0 new lost packets out of 250) -> 0% (NOT lifetime cumulative!)
  const s3 = computeWebRtcIntervalStats(
    {
      timestamp: 11000,
      bytesReceived: 2_500_000,
      packetsReceived: 1440,
      packetsLost: 60,
      retransmittedPacketsReceived: 15,
      framesReceived: 450,
      framesDecoded: 448,
      framesDropped: 3,
      freezeCount: 1,
      totalFreezesDuration: 0.25,
      jitter: 0.008,
      jitterBufferDelay: 27.0,
      jitterBufferEmittedCount: 450,
    },
    null,
    { currentRoundTripTime: 0.03 },
    s2.nextInboundBaseline,
    s2.nextOutboundBaseline
  );
  assert.equal(s3.metrics.packetLossPct, 0);
  assert.equal(s3.metrics.droppedFramesDelta, 0);

  // Sample 4: counter reset after ICE reconnect + 0 packets emitted (division-by-zero guard)
  const s4 = computeWebRtcIntervalStats(
    {
      timestamp: 16000,
      bytesReceived: 1000,
      packetsReceived: 10,
      packetsLost: 0,
      jitterBufferDelay: 0,
      jitterBufferEmittedCount: 0,
    },
    null,
    null,
    s3.nextInboundBaseline,
    s3.nextOutboundBaseline
  );
  assert.equal(s4.metrics.bitrateKbps, null);
  assert.equal(s4.metrics.packetLossPct, null);
  assert.equal(s4.metrics.jitterBufferDelayMs, null);
});

test("EdgeStreamWebRtcClient exposes 720p-first ABR tiers with audio bitrate preserved", () => {
  const win = loadScriptInSandbox("viewer-frontend/js/webrtc_client.js");
  const tiers = win.EdgeStreamWebRtcClient.QUALITY_TIERS;
  assert.equal(tiers[0].name, "720p");
  assert.equal(tiers[0].maxWidth, 1280);
  assert.equal(tiers[0].maxHeight, 720);
  assert.equal(tiers[0].maxFramerate, 30);
  assert.ok(tiers[0].maxBitrate > tiers[tiers.length - 1].maxBitrate);
});

test("Per-SSRC telemetry Map isolates streams, computes audio concealment/nacks, and keeps missing stats null", () => {
  const win = loadScriptInSandbox("viewer-frontend/js/metrics.js", {
    edgeStream: {
      mode: "live",
      sessionId: "sess-ssrc",
      accumulatedBufferingMs: 0,
      bufferingStartedAt: null,
    },
  });

  const { collectPerSsrcStats } = win.EdgeStreamMetricsHelpers;
  const ssrcMap = new Map();

  // First snapshot across video SSRC 101 + audio SSRC 202 + relay candidate pair
  const first = collectPerSsrcStats(
    [
      {
        id: "in-v-101",
        type: "inbound-rtp",
        kind: "video",
        ssrc: 101,
        timestamp: 1000,
        bytesReceived: 100_000,
        packetsReceived: 200,
        packetsLost: 2,
        nackCount: 4,
        packetsDiscarded: 1,
        framesReceived: 30,
        framesDecoded: 30,
        framesRendered: 29,
        framesDropped: 1,
        freezeCount: 0,
        totalFreezesDuration: 0,
        jitter: 0.01,
        jitterBufferDelay: 1.2,
        jitterBufferEmittedCount: 30,
        jitterBufferTargetDelay: 1.2,
        frameHeight: 720,
      },
      {
        id: "in-a-202",
        type: "inbound-rtp",
        kind: "audio",
        ssrc: 202,
        timestamp: 1000,
        bytesReceived: 20_000,
        concealedSamples: 100,
        totalSamplesReceived: 48_000,
      },
      { id: "lc-1", type: "local-candidate", candidateType: "relay" },
      { id: "rc-1", type: "remote-candidate", candidateType: "host" },
      {
        id: "cp-1",
        type: "candidate-pair",
        nominated: true,
        state: "succeeded",
        localCandidateId: "lc-1",
        remoteCandidateId: "rc-1",
        currentRoundTripTime: 0.065,
      },
    ],
    ssrcMap
  );

  assert.equal(first.iceCandidateType, "relay");
  assert.equal(first.icePath, "TURN Relay");
  // Missing availableOutgoingBitrate must remain strictly null, never 0
  assert.equal(first.availableOutgoingBitrateKbps, null);
  assert.equal(first.bitrateKbps, null);

  // Second snapshot (+2000ms) verifying independent video & audio SSRC deltas
  const second = collectPerSsrcStats(
    [
      {
        id: "in-v-101",
        type: "inbound-rtp",
        kind: "video",
        ssrc: 101,
        timestamp: 3000,
        bytesReceived: 450_000,
        packetsReceived: 495,
        packetsLost: 7,
        nackCount: 11,
        packetsDiscarded: 3,
        framesReceived: 90,
        framesDecoded: 89,
        framesRendered: 88,
        framesDropped: 2,
        freezeCount: 0,
        totalFreezesDuration: 0,
        jitter: 0.014,
        jitterBufferDelay: 5.4,
        jitterBufferEmittedCount: 90,
        jitterBufferTargetDelay: 4.8,
        frameHeight: 720,
      },
      {
        id: "in-a-202",
        type: "inbound-rtp",
        kind: "audio",
        ssrc: 202,
        timestamp: 3000,
        bytesReceived: 36_000,
        concealedSamples: 1060,
        totalSamplesReceived: 144_000,
      },
    ],
    ssrcMap
  );

  assert.equal(Math.round(second.bitrateKbps), 1400);
  assert.equal(Math.round(second.audioBitrateKbps), 64);
  assert.equal(Number(second.packetLossPct.toFixed(2)), 1.67);
  assert.equal(second.nackDelta, 7);
  assert.equal(second.packetsDiscardedDelta, 2);
  assert.equal(second.framesRenderedDelta, 59);
  assert.equal(Math.round(second.jitterBufferTargetMs), 60);
  assert.equal(Number(second.audioConcealmentPct.toFixed(2)), 1.0);
  // Absent outgoingBitrate stays strictly null
  assert.equal(second.outgoingBitrateKbps, null);

  // Switch to new SSRC=102 (simulcast/reconnect): isolated baseline yields null deltas cleanly
  const r3 = collectPerSsrcStats(
    [{ id: "in-v-102", type: "inbound-rtp", kind: "video", ssrc: 102, timestamp: 4000, bytesReceived: 12000, packetsReceived: 20, packetsLost: 0 }],
    ssrcMap
  );
  assert.equal(r3.bitrateKbps, null);
  assert.equal(r3.packetLossPct, null);
});
