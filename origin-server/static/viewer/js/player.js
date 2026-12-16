/**
 * player.js - Unified player for VOD HLS streams (?id=...) and Live WebRTC/WHEP (?mode=live).
 *
 * Uses same-origin HTTPS/HTTP endpoints so public HTTPS deployments never fail
 * due to mixed content. Preserves WebRTC WHIP/WHEP + Live HLS fallback.
 */

const playerContainer  = document.getElementById("player-container");
const videoEl          = document.getElementById("videoEl");
const qualitySelect    = document.getElementById("quality-select");
const speedSelect      = document.getElementById("speed-select");
const vodSelectors     = document.getElementById("vod-selectors");
const statQuality      = document.getElementById("stat-quality");
const statHealth       = document.getElementById("stat-health");
const statBuffer       = document.getElementById("stat-buffer");
const statBufferLabel  = document.getElementById("stat-buffer-label");
const statBitrate      = document.getElementById("stat-bitrate");
const statBitrateLabel = document.getElementById("stat-bitrate-label");
const statCache        = document.getElementById("stat-cache");
const titleEl          = document.getElementById("video-title");
const descEl           = document.getElementById("video-description");
const bufferingSpinner = document.getElementById("buffering-spinner");
const spinnerLabel     = document.getElementById("spinner-label");
const replayOverlay    = document.getElementById("replay-overlay");
const overlayReplayBtn = document.getElementById("overlay-replay-btn");
const autoplayOverlay  = document.getElementById("autoplay-overlay");
const overlayPlayBtn   = document.getElementById("overlay-play-btn");
const unmuteBanner     = document.getElementById("unmute-banner");
const errorOverlay     = document.getElementById("error-overlay");
const errorOverlayMsg  = document.getElementById("error-overlay-msg");
const retryBtn         = document.getElementById("retry-btn");
const headerLivePill   = document.getElementById("header-live-pill");
const btnTheme         = document.getElementById("btn-theme");

const btnToggleDetails = document.getElementById("btn-toggle-details");
const techDetails      = document.getElementById("tech-details");
const btnStepDown      = document.getElementById("btn-step-down");
const btnDismissWarn   = document.getElementById("btn-dismiss-warn");
const bufferingWarn    = document.getElementById("buffering-warning");

const seekRow       = document.getElementById("seek-row");
const seekSlider    = document.getElementById("seek-slider");
const seekBuffered  = document.getElementById("seek-buffered");
const btnPlay       = document.getElementById("btn-play");
const btnReplay     = document.getElementById("btn-replay");
const btnRew        = document.getElementById("btn-rew");
const btnFwd        = document.getElementById("btn-fwd");
const btnMute       = document.getElementById("btn-mute");
const volumeSlider  = document.getElementById("volume-slider");
const btnLoop       = document.getElementById("btn-loop");
const btnPip        = document.getElementById("btn-pip");
const btnFullscreen = document.getElementById("btn-fullscreen");
const timeDisplay   = document.getElementById("time-display");

// ── Theme toggle ─────────────────────────────────────────────────────────────
function syncThemeButton() {
  const current = document.documentElement.getAttribute("data-theme") || "dark";
  btnTheme.textContent = current === "dark" ? "Light mode" : "Dark mode";
}
btnTheme.addEventListener("click", () => {
  const current = document.documentElement.getAttribute("data-theme") || "dark";
  const next = current === "dark" ? "light" : "dark";
  document.documentElement.setAttribute("data-theme", next);
  try {
    localStorage.setItem("edgestream_viewer_theme", next);
  } catch (_) {}
  syncThemeButton();
});
syncThemeButton();

// Use custom unified bar instead of duplicating native browser controls
videoEl.controls = false;

// ── Read mode & ID from URL query string ─────────────────────────────────────
const params       = new URLSearchParams(window.location.search);
const mode         = params.get("mode") === "live" ? "live" : "vod";
const videoId      = params.get("id");
const liveSessionQ = params.get("session");

if (mode === "vod" && !videoId) {
  document.body.innerHTML =
    '<p style="color:#FECACA;padding:2rem">No video ID specified. <a href="index.html" style="color:#93C5FD">Return to library</a></p>';
  throw new Error("No video ID");
}

function getApiBase() {
  const qsServer = (params.get("server") || "").trim().replace(/\/+$/, "");
  if (qsServer && (/^https:\/\//i.test(qsServer) || (window.location.protocol !== "https:" && /^http:\/\//i.test(qsServer)))) {
    return qsServer;
  }
  if (window.EDGESTREAM_CONFIG && window.EDGESTREAM_CONFIG.apiBase) {
    return window.EDGESTREAM_CONFIG.apiBase.replace(/\/+$/, "");
  }
  return window.location.origin;
}

function normalizeTransportName(raw) {
  const val = String(raw || "").trim().toLowerCase();
  if (val === "webrtc" || val === "hls" || val === "auto") return val;
  return "";
}

/**
 * Explicit transport selection policy:
 *  - Priority: query (?transport=) > EDGESTREAM_CONFIG.liveTransport > server config > default ('webrtc')
 *  - Never chooses HLS solely based on hostname (e.g. .vercel.app)
 *  - Prevents WebRTC <-> HLS oscillation loops via per-session fallback tracking
 */
function resolveLiveTransportPolicy(opts = {}) {
  const queryTransport = normalizeTransportName(
    opts.queryTransport !== undefined ? opts.queryTransport : params.get("transport")
  );
  const configTransport = normalizeTransportName(
    opts.configTransport !== undefined ? opts.configTransport : window.EDGESTREAM_CONFIG?.liveTransport
  );
  const serverTransport = normalizeTransportName(opts.serverTransport);
  const explicit = queryTransport || configTransport || "";
  const chosen = explicit || serverTransport || "webrtc";
  const primary = chosen === "hls" ? "hls" : "webrtc";
  const allowFallback = opts.allowFallback !== undefined ? Boolean(opts.allowFallback) : true;
  return { primary, explicit: Boolean(explicit), allowFallback };
}

window.resolveLiveTransportPolicy = resolveLiveTransportPolicy;

let clientConfigCache = null;

async function loadClientConfig() {
  if (clientConfigCache) return clientConfigCache;
  try {
    const res = await fetch(`${activeBaseUrl}/config/client`, {
      cache: "no-store",
      signal: AbortSignal.timeout(1500),
    });
    if (res.ok) {
      clientConfigCache = await res.json();
      return clientConfigCache;
    }
  } catch (_) {}
  return {};
}

function resolveLiveSignalingBase(cfg) {
  const edgeUrl = String(cfg?.edge_url || "").trim().replace(/\/+$/, "");
  if (edgeUrl && (window.location.protocol !== "https:" || edgeUrl.startsWith("https://"))) {
    return edgeUrl;
  }
  return activeBaseUrl;
}

const sessionTransportState = {
  sessionId: null,
  triedWebRtc: false,
  triedHls: false,
  locked: null,
};

function resetSessionTransportState(sessionId = null) {
  sessionTransportState.sessionId = sessionId;
  sessionTransportState.triedWebRtc = false;
  sessionTransportState.triedHls = false;
  sessionTransportState.locked = null;
}

function recordFragThroughput(data) {
  const stats = data.frag?.stats;
  if (!stats) return;
  const bytes = stats.loaded || stats.total || 0;
  let durationMs = 0;
  if (stats.loading && typeof stats.loading.end === "number") {
    const startRef =
      typeof stats.loading.first === "number" && stats.loading.first > 0
        ? stats.loading.first
        : stats.loading.start;
    if (typeof startRef === "number" && stats.loading.end > startRef) {
      durationMs = stats.loading.end - startRef;
    }
  } else if (typeof stats.tload === "number" && typeof stats.tfirst === "number" && stats.tload > stats.tfirst) {
    durationMs = stats.tload - stats.tfirst;
  }
  if (bytes > 0 && durationMs > 0) {
    window.edgeStream.lastFragDuration = durationMs;
    window.edgeStream.lastFragSpeed = (bytes * 8) / durationMs;
  }
}

function createSessionId() {
  if (typeof crypto !== "undefined" && typeof crypto.randomUUID === "function") {
    return crypto.randomUUID();
  }
  return `session-${Date.now()}-${Math.random().toString(36).slice(2)}`;
}

// ── Shared state (read by metrics.js) ────────────────────────────────────────
window.edgeStream = {
  mode,
  videoId,
  videoTitle: "",
  hls: null,
  webrtc: null,
  liveHlsActive: false,
  trackedLiveSessionId: liveSessionQ || null,
  icePath: null,
  currentResolution: null,
  sessionId: createSessionId(),
  lastFragDuration: 0,
  lastFragSpeed: 0,
  lastCacheStatus: null,
  pendingCacheHits: 0,
  pendingCacheMisses: 0,
  liveLatencyMs: null,
  playbackStartedAtMs: Date.now(),
  startupTimeMs: null,
  bufferingStartedAt: null,
  accumulatedBufferingMs: 0,
  emitTelemetryEvent: null,
  warnDismissed: false,
};

const activeBaseUrl = getApiBase();
let statsInterval = null;
let livePollInterval = null;
let trackedLiveSessionId = liveSessionQ || null;
let connectedLiveSessionId = null;
let failedLiveSessionId = null;
let liveHlsActive = false;
let webrtcFallbackTimer = null;
let liveRetryTimer = null;
let liveFrameTimer = null;
let isSeeking = false;

// ── Helpers ──────────────────────────────────────────────────────────────────
function formatTime(sec) {
  if (!Number.isFinite(sec) || sec < 0) return "0:00";
  const s = Math.floor(sec);
  const m = Math.floor(s / 60);
  const rem = s % 60;
  return `${m}:${String(rem).padStart(2, "0")}`;
}

function formatMbps(kbps) {
  if (!kbps || kbps <= 0) return "Measuring...";
  if (kbps >= 1000) return `${(kbps / 1000).toFixed(1)} Mbps`;
  return `${Math.round(kbps)} kbps`;
}

function setHealthChip(tone, text) {
  statHealth.className = `status-chip chip-${tone}`;
  statHealth.textContent = text;
}

function updatePlayButton() {
  btnPlay.textContent = videoEl.paused ? "Play" : "Pause";
}

function updateMuteButton() {
  btnMute.textContent = (videoEl.muted || videoEl.volume === 0) ? "Unmute" : "Mute";
}

function updateTimeDisplay() {
  if (mode === "live") {
    timeDisplay.textContent = "LIVE";
    return;
  }
  const dur = Number.isFinite(videoEl.duration) ? videoEl.duration : 0;
  timeDisplay.textContent = `${formatTime(videoEl.currentTime)} / ${formatTime(dur)}`;

  if (!isSeeking && dur > 0) {
    seekSlider.max = dur.toFixed(1);
    seekSlider.value = videoEl.currentTime.toFixed(1);
  }
  if (dur > 0 && videoEl.buffered.length > 0) {
    for (let i = 0; i < videoEl.buffered.length; i++) {
      if (videoEl.buffered.start(i) <= videoEl.currentTime && videoEl.currentTime <= videoEl.buffered.end(i)) {
        const pct = Math.min(100, (videoEl.buffered.end(i) / dur) * 100);
        seekBuffered.style.width = `${pct.toFixed(1)}%`;
        break;
      }
    }
  }
}

function showSpinner(label = "Loading video...") {
  spinnerLabel.textContent = label;
  bufferingSpinner.hidden = false;
}

function hideSpinner() {
  spinnerLabel.textContent = "";
  bufferingSpinner.hidden = true;
}

function showStateOverlay(message) {
  hideSpinner();
  errorOverlayMsg.textContent = message;
  errorOverlay.hidden = false;
}

function replayVideo() {
  if (mode === "live") return;
  replayOverlay.hidden = true;
  errorOverlay.hidden = true;
  videoEl.currentTime = 0;
  videoEl.play().catch(() => {});
}

// ── Details & Warning Controls ───────────────────────────────────────────────
btnToggleDetails.addEventListener("click", () => {
  const expanded = btnToggleDetails.getAttribute("aria-expanded") === "true";
  btnToggleDetails.setAttribute("aria-expanded", String(!expanded));
  techDetails.hidden = expanded;
  btnToggleDetails.textContent = expanded ? "Stream details" : "Hide details";
});

btnDismissWarn.addEventListener("click", () => {
  window.edgeStream.warnDismissed = true;
  bufferingWarn.hidden = true;
});

btnStepDown.addEventListener("click", () => {
  const hls = window.edgeStream.hls;
  if (!hls || !hls.levels || hls.levels.length === 0) return;
  const activeIdx = hls.currentLevel >= 0 ? hls.currentLevel : hls.loadLevel;
  const targetIdx = Math.max(0, activeIdx - 1);
  hls.currentLevel = targetIdx;
  qualitySelect.value = String(targetIdx);
  const lvl = hls.levels[targetIdx];
  const label = lvl?.name || (lvl?.height ? `${lvl.height}p` : `Level ${targetIdx}`);
  window.edgeStream.currentResolution = label;
  statQuality.textContent = `Quality: ${label}`;
  bufferingWarn.hidden = true;
});

// ── Live WebRTC/WHEP mode ────────────────────────────────────────────────────
function configureLiveUi() {
  headerLivePill.hidden = false;
  seekRow.hidden = true;
  btnReplay.hidden = true;
  btnRew.hidden = true;
  btnFwd.hidden = true;
  btnLoop.hidden = true;
  vodSelectors.hidden = true;
  timeDisplay.textContent = "LIVE";

  statQuality.textContent = "Live stream";
  setHealthChip("idle", "Connecting");
  statBufferLabel.textContent = "Stream mode";
  statBuffer.textContent = "Low-delay live";
  statBitrateLabel.textContent = "Incoming speed";
  statBitrate.textContent = "Measuring...";
  statCache.textContent = "Direct live";
}

function teardownWebRtc() {
  connectedLiveSessionId = null;
  liveHlsActive = false;
  window.edgeStream.liveHlsActive = false;
  if (webrtcFallbackTimer) {
    clearTimeout(webrtcFallbackTimer);
    webrtcFallbackTimer = null;
  }
  if (liveRetryTimer) {
    clearTimeout(liveRetryTimer);
    liveRetryTimer = null;
  }
  if (liveFrameTimer) {
    clearTimeout(liveFrameTimer);
    liveFrameTimer = null;
  }
  if (autoplayOverlay) autoplayOverlay.hidden = true;
  if (unmuteBanner) unmuteBanner.hidden = true;
  if (window.edgeStream.webrtc) {
    window.edgeStream.webrtc.stop(false);
    window.edgeStream.webrtc = null;
  }
  if (window.edgeStream.hls) {
    window.edgeStream.hls.destroy();
    window.edgeStream.hls = null;
  }
  if (videoEl.srcObject) {
    videoEl.srcObject = null;
  }
  videoEl.removeAttribute("src");
}

async function attemptLivePlay() {
  errorOverlay.hidden = true;
  autoplayOverlay.hidden = true;
  try {
    await videoEl.play();
    unmuteBanner.hidden = !videoEl.muted;
  } catch (_) {
    videoEl.muted = true;
    updateMuteButton();
    try {
      await videoEl.play();
      unmuteBanner.hidden = false;
    } catch (_err2) {
      hideSpinner();
      autoplayOverlay.hidden = false;
    }
  }
}

function connectLiveHlsFallback(liveData, opts = {}) {
  const sid = liveData?.session?.session_id || trackedLiveSessionId || null;
  if (sessionTransportState.sessionId !== sid) {
    resetSessionTransportState(sid);
  }
  sessionTransportState.triedHls = true;
  const allowWebRtcFallback = Boolean(opts.allowWebRtcFallback) && !sessionTransportState.triedWebRtc;

  const streamPath = liveData?.session?.stream_path;
  if (!streamPath) {
    failedLiveSessionId = sid || "missing";
    showStateOverlay("Live stream connection failed and no live stream path is available.");
    return;
  }

  teardownWebRtc();
  connectedLiveSessionId = sid;
  liveHlsActive = true;
  window.edgeStream.liveHlsActive = true;
  window.edgeStream.icePath = null;

  const hlsBase = resolveLiveSignalingBase(clientConfigCache);
  const hlsUrl = `${hlsBase}/live-hls/${encodeURIComponent(streamPath)}/index.m3u8`;

  errorOverlay.hidden = true;
  showSpinner("Loading live video (HLS fallback)...");
  setHealthChip("idle", "Connecting");
  statBufferLabel.textContent = "Stream mode";
  statBuffer.textContent = "Live HLS Fallback";
  statCache.textContent = "Live HLS (Edge)";

  let hlsRetryCount = 0;
  let mediaRecovered = false;
  const maxRetries = 4;

  const failLiveHls = () => {
    if (!liveHlsActive) return;
    liveHlsActive = false;
    window.edgeStream.liveHlsActive = false;
    if (liveFrameTimer) {
      clearTimeout(liveFrameTimer);
      liveFrameTimer = null;
    }
    if (allowWebRtcFallback && liveData.whep_url && !sessionTransportState.triedWebRtc) {
      sessionTransportState.locked = "webrtc";
      connectWebRtcViewer(liveData, { allowHlsFallback: false });
      return;
    }
    sessionTransportState.locked = "failed";
    failedLiveSessionId = connectedLiveSessionId;
    setHealthChip("issue", "Disconnected");
    showStateOverlay("Live stream playback failed. Please confirm the broadcaster camera is active and try again.");
  };

  // Avoid hanging forever on a black screen if frames never decode
  liveFrameTimer = setTimeout(() => {
    if (!liveHlsActive) return;
    if (videoEl.readyState < 2 && autoplayOverlay.hidden) {
      if (allowWebRtcFallback && liveData.whep_url && !sessionTransportState.triedWebRtc) {
        connectWebRtcViewer(liveData, { allowHlsFallback: false });
      } else {
        failLiveHls();
      }
    }
  }, 14000);

  if (typeof Hls !== "undefined" && Hls.isSupported()) {
    // MediaMTX uses fMP4 1s segments with a 7-segment playlist window (no LL-HLS parts).
    // Keep sync target and max buffer strictly inside the 7s window to avoid 404 stalls.
    const hls = new Hls({
      lowLatencyMode: false,
      liveSyncDurationCount: 2,
      liveMaxLatencyDurationCount: 5,
      liveDurationInfinity: true,
      maxBufferLength: 6,
      maxMaxBufferLength: 10,
      backBufferLength: 4,
      maxBufferHole: 0.5,
      nudgeOffset: 0.15,
      nudgeMaxRetry: 5,
      enableWorker: true,
      manifestLoadingMaxRetry: 4,
      manifestLoadingRetryDelay: 800,
      manifestLoadingMaxRetryTimeout: 8000,
      levelLoadingMaxRetry: 4,
      levelLoadingRetryDelay: 800,
      fragLoadingMaxRetry: 4,
      fragLoadingRetryDelay: 800,
      fragLoadingMaxRetryTimeout: 10000,
    });
    window.edgeStream.hls = hls;
    hls.loadSource(hlsUrl);
    hls.attachMedia(videoEl);

    hls.on(Hls.Events.MANIFEST_PARSED, () => {
      showSpinner("Starting live video...");
      attemptLivePlay();
    });

    hls.on(Hls.Events.FRAG_LOADED, (_ev, data) => {
      recordFragThroughput(data);
      if (typeof hls.latency === "number" && Number.isFinite(hls.latency)) {
        window.edgeStream.liveLatencyMs = Math.round(hls.latency * 1000);
      } else if (typeof hls.liveSyncPosition === "number" && Number.isFinite(videoEl.currentTime)) {
        window.edgeStream.liveLatencyMs = Math.max(0, Math.round((hls.liveSyncPosition - videoEl.currentTime) * 1000));
      }
    });

    hls.on(Hls.Events.ERROR, (_ev, data) => {
      if (!liveHlsActive || !data.fatal) return;

      if (data.type === Hls.ErrorTypes.MEDIA_ERROR && !mediaRecovered) {
        mediaRecovered = true;
        hls.recoverMediaError();
        return;
      }

      if (data.type === Hls.ErrorTypes.NETWORK_ERROR && hlsRetryCount < maxRetries) {
        hlsRetryCount += 1;
        const backoffMs = Math.min(5000, 1000 * Math.pow(2, hlsRetryCount - 1));
        showSpinner(`Preparing live stream (${hlsRetryCount}/${maxRetries})...`);
        liveRetryTimer = setTimeout(() => {
          if (!liveHlsActive || window.edgeStream.hls !== hls) return;
          hls.loadSource(hlsUrl);
          hls.startLoad();
        }, backoffMs);
        return;
      }

      console.warn("Fatal live HLS playback error:", {
        type: data.type,
        details: data.details,
        status: data.response?.code,
        url: data.context?.url,
      });
      failLiveHls();
    });
  } else if (videoEl.canPlayType("application/vnd.apple.mpegurl")) {
    let nativeRetries = 0;
    const startNative = () => {
      videoEl.src = `${hlsUrl}?t=${Date.now()}`;
      attemptLivePlay();
    };
    const onNativeError = () => {
      if (!liveHlsActive) return;
      if (nativeRetries < 4) {
        nativeRetries += 1;
        const backoffMs = Math.min(5000, 1000 * Math.pow(2, nativeRetries - 1));
        showSpinner(`Preparing live stream (${nativeRetries}/4)...`);
        liveRetryTimer = setTimeout(startNative, backoffMs);
        return;
      }
      failLiveHls();
    };
    videoEl.addEventListener("error", onNativeError, { once: false });
    startNative();
  } else {
    failLiveHls();
  }
}

async function fetchLiveState() {
  const qs = trackedLiveSessionId ? `?session_id=${encodeURIComponent(trackedLiveSessionId)}` : "";
  const res = await fetch(`${activeBaseUrl}/live/current${qs}`, {
    cache: "no-store",
    signal: AbortSignal.timeout(4000),
  });
  if (!res.ok) throw new Error(`HTTP ${res.status}`);
  return res.json();
}

function applyLiveMetadata(session) {
  if (!session) return;
  trackedLiveSessionId = session.session_id;
  window.edgeStream.trackedLiveSessionId = session.session_id;
  window.edgeStream.videoTitle = session.title || "Live Broadcast";
  document.title = `${session.title} (LIVE) - EdgeStream`;
  titleEl.textContent = session.title;
  if (session.description) {
    descEl.textContent = session.description;
    descEl.hidden = false;
  } else {
    descEl.hidden = true;
  }
}

async function connectWebRtcViewer(liveData, opts = {}) {
  const sid = liveData?.session?.session_id || trackedLiveSessionId || null;
  if (sessionTransportState.sessionId !== sid) {
    resetSessionTransportState(sid);
  }
  sessionTransportState.triedWebRtc = true;
  const allowHlsFallback = opts.allowHlsFallback !== false && !sessionTransportState.triedHls;

  teardownWebRtc();
  errorOverlay.hidden = true;
  showSpinner("Connecting to live stream (WebRTC)...");
  setHealthChip("idle", "Connecting");
  statCache.textContent = "Connecting...";

  const handleFailure = () => {
    window.edgeStream.emitTelemetryEvent?.("ice_failure");
    if (allowHlsFallback && !liveHlsActive && !sessionTransportState.triedHls) {
      sessionTransportState.locked = "hls";
      window.edgeStream.emitTelemetryEvent?.("hls_fallback");
      connectLiveHlsFallback(liveData, { allowWebRtcFallback: false });
      return;
    }
    teardownWebRtc();
    sessionTransportState.locked = "failed";
    failedLiveSessionId = sid;
    setHealthChip("issue", "Disconnected");
    showStateOverlay("Could not connect to the live stream. Check network connectivity and try again.");
  };

  const signalingBase = resolveLiveSignalingBase(clientConfigCache);
  const client = new window.EdgeStreamWebRtcClient({
    url: new URL(liveData.whep_url, signalingBase).toString(),
    direction: "read",
    iceServers: liveData.ice_servers || [],
    videoEl,
    jitterBufferTargetMs: 120,
    onStateChange: async (state) => {
      if (state === "connected") {
        if (webrtcFallbackTimer) {
          clearTimeout(webrtcFallbackTimer);
          webrtcFallbackTimer = null;
        }
        errorOverlay.hidden = true;
        statBuffer.textContent = "Low-delay live";
        attemptLivePlay();
      } else if (state === "failed") {
        handleFailure();
      } else if (state === "disconnected" || state === "reconnecting") {
        setHealthChip("watch", "Reconnecting");
        showSpinner(state === "reconnecting" ? "Reconnecting WebRTC stream..." : "Live connection interrupted...");
      }
    },
    onIcePath: (kind) => {
      const label = kind === "relay" ? "TURN Relay" : (kind === "stun" ? "STUN Peer" : "Direct Peer");
      window.edgeStream.icePath = label;
      statCache.textContent = `WebRTC (${label})`;
    },
    onError: () => {
      if (!liveHlsActive && (!window.edgeStream.webrtc || window.edgeStream.webrtc.pc?.connectionState === "failed")) {
        handleFailure();
      }
    },
  });

  window.edgeStream.webrtc = client;
  connectedLiveSessionId = sid;
  webrtcFallbackTimer = setTimeout(() => {
    if (!liveHlsActive && window.edgeStream.webrtc === client && client.pc?.connectionState !== "connected") {
      handleFailure();
    }
  }, 8000);
  try {
    await client.start();
  } catch (_) {
    handleFailure();
  }
}

async function startSelectedLiveTransport(liveData) {
  const sid = liveData?.session?.session_id || trackedLiveSessionId || null;
  if (sessionTransportState.sessionId !== sid) {
    resetSessionTransportState(sid);
  }
  if (sessionTransportState.locked === "hls") {
    connectLiveHlsFallback(liveData, { allowWebRtcFallback: false });
    return;
  }
  if (sessionTransportState.locked === "webrtc") {
    await connectWebRtcViewer(liveData, { allowHlsFallback: false });
    return;
  }

  const cfg = await loadClientConfig();
  const policy = resolveLiveTransportPolicy({
    serverTransport: cfg?.live_transport,
  });

  if (policy.primary === "hls" && (typeof Hls !== "undefined" && Hls.isSupported() || videoEl.canPlayType("application/vnd.apple.mpegurl"))) {
    connectLiveHlsFallback(liveData, { allowWebRtcFallback: policy.allowFallback && !policy.explicit });
  } else {
    await connectWebRtcViewer(liveData, { allowHlsFallback: policy.allowFallback });
  }
}

async function initLivePlayer() {
  failedLiveSessionId = null;
  resetSessionTransportState(trackedLiveSessionId);
  configureLiveUi();
  errorOverlay.hidden = true;
  showSpinner("Checking live stream...");

  if (livePollInterval) clearInterval(livePollInterval);

  const [state] = await Promise.all([
    fetchLiveState().catch(() => null),
    loadClientConfig().catch(() => ({})),
  ]);

  if (!state) {
    setHealthChip("issue", "Offline");
    showStateOverlay("Could not reach the server to check live broadcast status.");
    return;
  }

  if (state.active && state.session) {
    applyLiveMetadata(state.session);
    if (state.status === "live") {
      await startSelectedLiveTransport(state);
    } else if (state.status === "starting") {
      showSpinner("Waiting for broadcaster camera...");
      setHealthChip("watch", "Starting");
    }
  } else if (state.status === "ended") {
    applyLiveMetadata(state.session);
    headerLivePill.hidden = true;
    setHealthChip("idle", "Ended");
    showStateOverlay("This live broadcast has ended.");
    return;
  } else if (state.status === "failed") {
    applyLiveMetadata(state.session);
    headerLivePill.hidden = true;
    setHealthChip("issue", "Failed");
    showStateOverlay(state.session?.error_msg || "This live broadcast failed to start.");
    return;
  } else {
    headerLivePill.hidden = true;
    titleEl.textContent = "No Live Broadcast";
    setHealthChip("idle", "Offline");
    showStateOverlay("No live broadcast is active right now.");
    if (liveSessionQ) return;
  }

  livePollInterval = setInterval(async () => {
    try {
      const latest = await fetchLiveState();
      if (latest.active && latest.session) {
        applyLiveMetadata(latest.session);
        headerLivePill.hidden = false;
        const sid = latest.session.session_id;
        if (
          latest.status === "live" &&
          failedLiveSessionId !== sid &&
          ((!window.edgeStream.webrtc && !liveHlsActive) || connectedLiveSessionId !== sid)
        ) {
          await startSelectedLiveTransport(latest);
        } else if (latest.status === "starting" && !window.edgeStream.webrtc && !liveHlsActive) {
          errorOverlay.hidden = true;
          showSpinner("Waiting for broadcaster camera...");
          setHealthChip("watch", "Starting");
        }
      } else {
        teardownWebRtc();
        headerLivePill.hidden = true;
        if (latest.status === "failed") {
          clearInterval(livePollInterval);
          livePollInterval = null;
          setHealthChip("issue", "Failed");
          showStateOverlay(latest.session?.error_msg || "Live broadcast failed.");
        } else if (latest.status === "ended") {
          clearInterval(livePollInterval);
          livePollInterval = null;
          setHealthChip("idle", "Ended");
          showStateOverlay("This live broadcast has ended.");
        }
      }
    } catch (_) {}
  }, 3000);
}

// ── VOD HLS mode ─────────────────────────────────────────────────────────────
async function loadVideoMeta() {
  try {
    const res = await fetch(`${activeBaseUrl}/videos/${encodeURIComponent(videoId)}`, {
      cache: "no-store",
      signal: AbortSignal.timeout(3000),
    });
    if (res.ok) {
      const meta = await res.json();
      window.edgeStream.videoTitle = meta.title || "Video";
      document.title = `${meta.title} - EdgeStream`;
      titleEl.textContent = meta.title;
      if (meta.description) {
        descEl.textContent = meta.description;
        descEl.hidden = false;
      }
      return;
    }
  } catch (_) {}
  titleEl.textContent = "Video";
}

async function initVodPlayer() {
  errorOverlay.hidden = true;
  replayOverlay.hidden = true;
  showSpinner("Loading video...");
  setHealthChip("idle", "Loading");

  if (window.edgeStream.hls) {
    window.edgeStream.hls.destroy();
    window.edgeStream.hls = null;
  }

  statCache.textContent = "Edge / Origin";
  const hlsUrl = `${activeBaseUrl}/hls/${encodeURIComponent(videoId)}/master.m3u8`;

  if (!Hls.isSupported()) {
    if (videoEl.canPlayType("application/vnd.apple.mpegurl")) {
      videoEl.src = hlsUrl;
      hideSpinner();
      setHealthChip("good", "Ready");
      return;
    }
    showStateOverlay("Your browser does not support video streaming here.");
    return;
  }

  const hls = new Hls({
    startLevel: 0,
    autoLevelEnabled: true,
    maxBufferLength: 30,
    maxMaxBufferLength: 60,
    abrEwmaDefaultEstimate: 500000,
  });

  window.edgeStream.hls = hls;
  hls.loadSource(hlsUrl);
  hls.attachMedia(videoEl);

  hls.on(Hls.Events.MANIFEST_PARSED, () => {
    hideSpinner();
    setHealthChip("good", "Ready");
    const levels = hls.levels;
    qualitySelect.innerHTML = '<option value="-1">Auto quality</option>';

    levels.forEach((level, idx) => {
      const label = level.name || (level.height ? `${level.height}p` : `${Math.round(level.bitrate / 1000)} kbps`);
      const opt = document.createElement("option");
      opt.value = idx;
      opt.textContent = label;
      qualitySelect.appendChild(opt);
    });
  });

  hls.on(Hls.Events.LEVEL_SWITCHED, (_event, data) => {
    const level = hls.levels[data.level];
    if (level) {
      const qLabel = level.name || (level.height ? `${level.height}p` : `Level ${data.level}`);
      window.edgeStream.currentResolution = qLabel;
      statQuality.textContent = hls.autoLevelEnabled ? `Auto (${qLabel})` : qLabel;
    }
  });

  hls.on(Hls.Events.FRAG_LOADED, (_event, data) => {
    recordFragThroughput(data);

    try {
      const xhr = data.networkDetails;
      if (xhr && typeof xhr.getResponseHeader === "function") {
        const cacheHdr = (xhr.getResponseHeader("X-Cache-Status") || "").trim().toUpperCase();
        if (cacheHdr) {
          window.edgeStream.lastCacheStatus = cacheHdr;
          if (cacheHdr === "HIT") {
            window.edgeStream.pendingCacheHits += 1;
            statCache.textContent = "Edge Cache (Fast)";
          } else if (cacheHdr === "MISS" || cacheHdr === "EXPIRED") {
            window.edgeStream.pendingCacheMisses += 1;
            statCache.textContent = "Origin (Caching)";
          }
        }
      }
    } catch (_) {}
  });

  hls.on(Hls.Events.ERROR, (_event, data) => {
    if (data.details === Hls.ErrorDetails.BUFFER_STALLED_ERROR ||
        data.details === Hls.ErrorDetails.BUFFER_NUDGE_ON_STALL) {
      showSpinner("Buffering...");
      setHealthChip("issue", "Buffering");
    }
    if (data.fatal) {
      setHealthChip("issue", "Playback error");
      showStateOverlay("Playback error. Please try again.");
    }
  });

  if (statsInterval) clearInterval(statsInterval);
  statsInterval = setInterval(() => {
    if (!videoEl.duration) return;

    let bufferAhead = 0;
    for (let i = 0; i < videoEl.buffered.length; i++) {
      if (videoEl.buffered.start(i) <= videoEl.currentTime &&
          videoEl.currentTime <= videoEl.buffered.end(i)) {
        bufferAhead = videoEl.buffered.end(i) - videoEl.currentTime;
        break;
      }
    }

    statBuffer.textContent = `${bufferAhead.toFixed(1)}s ahead`;

    const speedKbps = window.edgeStream.lastFragSpeed || (hls.bandwidthEstimate ? hls.bandwidthEstimate / 1000 : 0);
    statBitrate.textContent = formatMbps(speedKbps);

    // Update quality step-down option visibility
    const activeIdx = hls.currentLevel >= 0 ? hls.currentLevel : hls.loadLevel;
    btnStepDown.hidden = !(hls.levels && hls.levels.length > 1 && activeIdx > 0);
  }, 1000);
}

// ── Video element events ─────────────────────────────────────────────────────
videoEl.addEventListener("click", () => btnPlay.click());
videoEl.addEventListener("dblclick", () => btnFullscreen.click());

videoEl.addEventListener("loadeddata", () => {
  if (window.edgeStream.startupTimeMs === null && window.edgeStream.playbackStartedAtMs) {
    window.edgeStream.startupTimeMs = Math.max(0, Date.now() - window.edgeStream.playbackStartedAtMs);
  }
  if (mode === "live") {
    if (liveFrameTimer) {
      clearTimeout(liveFrameTimer);
      liveFrameTimer = null;
    }
    hideSpinner();
    autoplayOverlay.hidden = true;
    setHealthChip("good", "Smooth");
  }
});

videoEl.addEventListener("play", () => {
  replayOverlay.hidden = true;
  autoplayOverlay.hidden = true;
  updatePlayButton();
});
videoEl.addEventListener("pause", updatePlayButton);
videoEl.addEventListener("playing", () => {
  if (window.edgeStream.startupTimeMs === null && window.edgeStream.playbackStartedAtMs) {
    window.edgeStream.startupTimeMs = Math.max(0, Date.now() - window.edgeStream.playbackStartedAtMs);
  }
  if (liveFrameTimer) {
    clearTimeout(liveFrameTimer);
    liveFrameTimer = null;
  }
  if (window.edgeStream.bufferingStartedAt !== null) {
    window.edgeStream.accumulatedBufferingMs += Math.max(0, Date.now() - window.edgeStream.bufferingStartedAt);
    window.edgeStream.bufferingStartedAt = null;
  }
  hideSpinner();
  replayOverlay.hidden = true;
  autoplayOverlay.hidden = true;
  setHealthChip("good", "Smooth");
  updatePlayButton();
});
videoEl.addEventListener("waiting", () => {
  if (window.edgeStream.bufferingStartedAt === null && !videoEl.paused) {
    window.edgeStream.bufferingStartedAt = Date.now();
    window.edgeStream.emitTelemetryEvent?.("buffering_start");
  }
  if (mode === "vod") {
    showSpinner("Buffering...");
    setHealthChip("watch", "Buffering");
  }
});
videoEl.addEventListener("ended", () => {
  hideSpinner();
  if (mode === "vod" && !videoEl.loop) {
    replayOverlay.hidden = false;
  }
  updatePlayButton();
});
videoEl.addEventListener("timeupdate", updateTimeDisplay);
videoEl.addEventListener("progress", updateTimeDisplay);
videoEl.addEventListener("loadedmetadata", updateTimeDisplay);
videoEl.addEventListener("volumechange", () => {
  volumeSlider.value = videoEl.muted ? 0 : videoEl.volume;
  updateMuteButton();
  if (!videoEl.muted && videoEl.volume > 0 && unmuteBanner) {
    unmuteBanner.hidden = true;
  }
});

if (overlayPlayBtn) {
  overlayPlayBtn.addEventListener("click", async () => {
    autoplayOverlay.hidden = true;
    try {
      await videoEl.play();
    } catch (_) {
      videoEl.muted = true;
      updateMuteButton();
      videoEl.play().catch(() => {});
    }
  });
}

if (unmuteBanner) {
  unmuteBanner.addEventListener("click", () => {
    videoEl.muted = false;
    if (videoEl.volume === 0) videoEl.volume = 0.7;
    updateMuteButton();
    unmuteBanner.hidden = true;
  });
}

// ── Seek & Control Handlers ──────────────────────────────────────────────────
seekSlider.addEventListener("input", () => {
  isSeeking = true;
  const val = parseFloat(seekSlider.value);
  const dur = Number.isFinite(videoEl.duration) ? videoEl.duration : 0;
  timeDisplay.textContent = `${formatTime(val)} / ${formatTime(dur)}`;
});

seekSlider.addEventListener("change", () => {
  if (mode === "vod") {
    videoEl.currentTime = parseFloat(seekSlider.value);
  }
  isSeeking = false;
});

btnPlay.addEventListener("click", () => {
  if (mode === "vod" && videoEl.ended) {
    replayVideo();
  } else if (videoEl.paused) {
    videoEl.play().catch(() => {});
  } else {
    videoEl.pause();
  }
});

btnReplay.addEventListener("click", replayVideo);
overlayReplayBtn.addEventListener("click", replayVideo);
retryBtn.addEventListener("click", () => {
  if (mode === "live") {
    initLivePlayer();
  } else {
    initVodPlayer();
  }
});

btnRew.addEventListener("click", () => {
  if (mode === "live") return;
  videoEl.currentTime = Math.max(0, videoEl.currentTime - 10);
});

btnFwd.addEventListener("click", () => {
  if (mode === "live") return;
  const max = Number.isFinite(videoEl.duration) ? videoEl.duration : videoEl.currentTime + 10;
  videoEl.currentTime = Math.min(max, videoEl.currentTime + 10);
});

btnMute.addEventListener("click", () => {
  videoEl.muted = !videoEl.muted;
  if (!videoEl.muted && videoEl.volume === 0) videoEl.volume = 0.5;
  updateMuteButton();
});

volumeSlider.addEventListener("input", () => {
  const val = parseFloat(volumeSlider.value);
  videoEl.volume = val;
  videoEl.muted = val === 0;
  updateMuteButton();
});

btnLoop.addEventListener("click", () => {
  if (mode === "live") return;
  videoEl.loop = !videoEl.loop;
  btnLoop.classList.toggle("active", videoEl.loop);
});

if (!document.pictureInPictureEnabled || typeof videoEl.requestPictureInPicture !== "function") {
  btnPip.disabled = true;
  btnPip.title = "Picture-in-Picture not supported";
} else {
  btnPip.addEventListener("click", async () => {
    try {
      if (document.pictureInPictureElement) {
        await document.exitPictureInPicture();
      } else {
        await videoEl.requestPictureInPicture();
      }
    } catch (_) {}
  });
}

btnFullscreen.addEventListener("click", async () => {
  try {
    if (document.fullscreenElement) {
      await document.exitFullscreen();
    } else if (playerContainer.requestFullscreen) {
      await playerContainer.requestFullscreen();
    } else if (typeof videoEl.webkitEnterFullscreen === "function") {
      videoEl.webkitEnterFullscreen();
    }
  } catch (_) {}
});

document.addEventListener("fullscreenchange", () => {
  const isFs = Boolean(document.fullscreenElement);
  btnFullscreen.classList.toggle("active", isFs);
  btnFullscreen.textContent = isFs ? "Exit fullscreen" : "Fullscreen";
});

qualitySelect.addEventListener("change", () => {
  const hls = window.edgeStream.hls;
  if (!hls) return;
  const val = parseInt(qualitySelect.value, 10);
  hls.currentLevel = val;
  statQuality.textContent =
    val === -1
      ? "Auto quality"
      : (qualitySelect.options[qualitySelect.selectedIndex]?.textContent || `Level ${val}`);
});

speedSelect.addEventListener("change", () => {
  if (mode === "live") return;
  videoEl.playbackRate = parseFloat(speedSelect.value);
});

// Keyboard shortcuts
document.addEventListener("keydown", (e) => {
  const tag = document.activeElement?.tagName;
  if (["INPUT", "TEXTAREA", "SELECT"].includes(tag)) return;
  const key = e.key.toLowerCase();
  if ((key === " " && !["BUTTON", "A"].includes(tag)) || key === "k") {
    e.preventDefault();
    btnPlay.click();
  } else if (key === "r" && mode === "vod") {
    e.preventDefault();
    replayVideo();
  } else if (key === "m") {
    e.preventDefault();
    btnMute.click();
  } else if (key === "f") {
    e.preventDefault();
    btnFullscreen.click();
  } else if (e.key === "ArrowLeft" && mode === "vod") {
    e.preventDefault();
    videoEl.currentTime = Math.max(0, videoEl.currentTime - 5);
  } else if (e.key === "ArrowRight" && mode === "vod") {
    e.preventDefault();
    const max = Number.isFinite(videoEl.duration) ? videoEl.duration : videoEl.currentTime + 5;
    videoEl.currentTime = Math.min(max, videoEl.currentTime + 5);
  }
});

// Cleanup WebRTC WHEP session when viewer leaves page
window.addEventListener("pagehide", () => {
  if (window.edgeStream.webrtc) {
    window.edgeStream.webrtc.stop(true);
    window.edgeStream.webrtc = null;
  }
});

// Preserve optional ?server= on Back to library links
const qsServerRaw = (params.get("server") || "").trim();
if (qsServerRaw && activeBaseUrl !== window.location.origin) {
  document.querySelectorAll('a[href="index.html"]').forEach((a) => {
    a.href = `index.html?server=${encodeURIComponent(activeBaseUrl)}`;
  });
}

// ── Boot ─────────────────────────────────────────────────────────────────────
if (mode === "live") {
  initLivePlayer();
} else {
  loadVideoMeta();
  initVodPlayer();
}
