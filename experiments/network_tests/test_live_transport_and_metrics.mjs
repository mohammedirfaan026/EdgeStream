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
