/**
 * player.js — Unified player for VOD HLS streams (?id=...) and Live WebRTC/WHEP (?mode=live).
 *
 * Uses same-origin HTTPS/HTTP endpoints so public HTTPS deployments never fail
 * due to mixed content. VOD playback continues to use hls.js through Nginx cache.
 */
// ── DOM references ────────────────────────────────────────────────────────────
const playerContainer  = document.getElementById("player-container");
const videoEl          = document.getElementById("videoEl");
const qualitySelect    = document.getElementById("quality-select");
const speedSelect      = document.getElementById("speed-select");
const vodSelectors     = document.getElementById("vod-selectors");
const statQuality      = document.getElementById("stat-quality");
const statBuffer       = document.getElementById("stat-buffer");
const statBitrate      = document.getElementById("stat-bitrate");
const statCache        = document.getElementById("stat-cache");
const titleEl          = document.getElementById("video-title");
const descCard         = document.getElementById("desc-card");
const descEl           = document.getElementById("video-description");
const bufferingSpinner = document.getElementById("buffering-spinner");
const spinnerLabel     = document.getElementById("spinner-label");
const replayOverlay    = document.getElementById("replay-overlay");
const overlayReplayBtn = document.getElementById("overlay-replay-btn");
const errorOverlay     = document.getElementById("error-overlay");
const errorOverlayMsg  = document.getElementById("error-overlay-msg");
const retryBtn         = document.getElementById("retry-btn");
const headerLivePill   = document.getElementById("header-live-pill");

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

// ── Read mode & ID from URL query string ──────────────────────────────────────
const params       = new URLSearchParams(window.location.search);
const mode         = params.get("mode") === "live" ? "live" : "vod";
const videoId      = params.get("id");
const liveSessionQ = params.get("session");

if (mode === "vod" && !videoId) {
  document.body.innerHTML = '<p style="color:#f87171;padding:2rem">No video ID specified. <a href="index.html" style="color:#3b82f6">Go back</a></p>';
  throw new Error("No video ID");
}

function getApiBase() {
  if (window.EDGESTREAM_CONFIG && window.EDGESTREAM_CONFIG.apiBase) {
    return window.EDGESTREAM_CONFIG.apiBase.replace(/\/+$/, "");
  }
  return window.location.origin;
}

// ── Shared state (read by metrics.js) ─────────────────────────────────────────
function createSessionId() {
  if (typeof crypto !== "undefined" && typeof crypto.randomUUID === "function") {
    return crypto.randomUUID();
  }
  return `session-${Date.now()}-${Math.random().toString(36).slice(2)}`;
}

window.edgeStream = {
  mode,
  videoId,
  hls: null,
  webrtc: null,
  sessionId: createSessionId(),
  lastFragDuration: 0,
  lastFragSpeed: 0,
};

const activeBaseUrl = getApiBase();
let statsInterval = null;
let livePollInterval = null;
let trackedLiveSessionId = liveSessionQ || null;
let connectedLiveSessionId = null;
let liveHlsActive = false;
let webrtcFallbackTimer = null;

// ── Helpers ───────────────────────────────────────────────────────────────────
function formatTime(sec) {
  if (!Number.isFinite(sec) || sec < 0) return "0:00";
  const s = Math.floor(sec);
  const m = Math.floor(s / 60);
  const rem = s % 60;
  return `${m}:${String(rem).padStart(2, "0")}`;
}

function updatePlayButton() {
  btnPlay.textContent = videoEl.paused ? "▶ Play" : "⏸ Pause";
}

function updateMuteButton() {
  btnMute.textContent = (videoEl.muted || videoEl.volume === 0) ? "🔇" : "🔊";
}

function updateTimeDisplay() {
  if (mode === "live") {
    timeDisplay.textContent = "LIVE";
    return;
  }
  timeDisplay.textContent = `${formatTime(videoEl.currentTime)} / ${formatTime(videoEl.duration)}`;
}

function showSpinner(label = "") {
  spinnerLabel.textContent = label;
  bufferingSpinner.style.display = "flex";
}

function hideSpinner() {
  spinnerLabel.textContent = "";
  bufferingSpinner.style.display = "none";
}

function showStateOverlay(message, isError = true) {
  hideSpinner();
  errorOverlayMsg.textContent = message;
  errorOverlayMsg.className = isError ? "overlay-msg" : "overlay-msg overlay-info";
  errorOverlay.style.display = "flex";
}

function replayVideo() {
  if (mode === "live") return;
  replayOverlay.style.display = "none";
  errorOverlay.style.display = "none";
  videoEl.currentTime = 0;
  videoEl.play().catch(() => {});
}

// ── Live WebRTC/WHEP mode ─────────────────────────────────────────────────────
function configureLiveUi() {
  headerLivePill.style.display = "inline-flex";
  btnReplay.style.display = "none";
  btnRew.style.display = "none";
  btnFwd.style.display = "none";
  btnLoop.style.display = "none";
  vodSelectors.style.display = "none";
  timeDisplay.textContent = "LIVE";
  statQuality.textContent = "Stream: Live";
  statBuffer.textContent = "Mode: WebRTC";
  statBitrate.textContent = "Latency: Real-time";
  statCache.textContent = "Source: WHEP";
}

function teardownWebRtc() {
  connectedLiveSessionId = null;
  liveHlsActive = false;
  if (webrtcFallbackTimer) {
    clearTimeout(webrtcFallbackTimer);
    webrtcFallbackTimer = null;
  }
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
}

function connectLiveHlsFallback(liveData) {
  const streamPath = liveData?.session?.stream_path;
  if (!streamPath) {
    showStateOverlay("WebRTC playback failed and no live HLS stream path is available.", true);
    return;
  }

  teardownWebRtc();
  connectedLiveSessionId = liveData.session?.session_id || null;
  liveHlsActive = true;

  const hlsUrl = `${activeBaseUrl}/live-hls/${encodeURIComponent(streamPath)}/index.m3u8`;
  errorOverlay.style.display = "none";
  showSpinner("Switching to HTTPS live stream…");
  statBuffer.textContent = "Mode: HLS (Live)";
  statBitrate.textContent = "Latency: ~3–6s";
  statCache.textContent = "Source: Live HTTPS";

  const tryPlay = async () => {
    hideSpinner();
    errorOverlay.style.display = "none";
    try {
      await videoEl.play();
    } catch (_) {
      videoEl.muted = true;
      updateMuteButton();
      videoEl.play().catch(() => {});
    }
  };

  if (typeof Hls !== "undefined" && Hls.isSupported()) {
    const hls = new Hls({
      lowLatencyMode: true,
      liveSyncDurationCount: 3,
      enableWorker: true,
    });
    window.edgeStream.hls = hls;
    hls.loadSource(hlsUrl);
    hls.attachMedia(videoEl);
    hls.on(Hls.Events.MANIFEST_PARSED, tryPlay);
    hls.on(Hls.Events.ERROR, (_ev, data) => {
      if (data.fatal) {
        liveHlsActive = false;
        statBuffer.textContent = "State: Failed";
        showStateOverlay("Live stream playback failed over both WebRTC and HTTPS HLS.", true);
      }
    });
  } else if (videoEl.canPlayType("application/vnd.apple.mpegurl")) {
    videoEl.src = hlsUrl;
    videoEl.addEventListener("loadedmetadata", tryPlay, { once: true });
    videoEl.addEventListener("error", () => {
      liveHlsActive = false;
      showStateOverlay("Live stream playback failed over both WebRTC and HTTPS HLS.", true);
    }, { once: true });
  } else {
    liveHlsActive = false;
    showStateOverlay("WebRTC failed and HLS is not supported in this browser.", true);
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
  document.title = `${session.title} (LIVE) — EdgeStream AI`;
  titleEl.textContent = session.title;
  if (session.description) {
    descEl.textContent = session.description;
    descCard.style.display = "block";
  } else {
    descCard.style.display = "none";
  }
}

async function connectWebRtcViewer(liveData) {
  teardownWebRtc();
  errorOverlay.style.display = "none";
  showSpinner("Connecting to live stream…");
  statCache.textContent = "Source: Connecting…";

  const client = new window.EdgeStreamWebRtcClient({
    url: liveData.whep_url,
    direction: "read",
    iceServers: liveData.ice_servers || [],
    videoEl,
    onStateChange: async (state) => {
      if (state === "connected") {
        if (webrtcFallbackTimer) {
          clearTimeout(webrtcFallbackTimer);
          webrtcFallbackTimer = null;
        }
        hideSpinner();
        errorOverlay.style.display = "none";
        statBuffer.textContent = "State: Connected";
        try {
          await videoEl.play();
        } catch (_) {
          // Autoplay with audio may be blocked; fall back to muted playback so video starts immediately.
          videoEl.muted = true;
          updateMuteButton();
          videoEl.play().catch(() => {});
        }
      } else if (state === "failed") {
        if (!liveHlsActive) {
          connectLiveHlsFallback(liveData);
        }
      } else if (state === "disconnected") {
        statBuffer.textContent = "State: Reconnecting…";
        showSpinner("Live connection interrupted…");
      }
    },
    onIcePath: (kind) => {
      const label = kind === "relay" ? "TURN Relay" : (kind === "stun" ? "STUN" : "Direct");
      statCache.textContent = `Source: WebRTC (${label})`;
    },
    onError: () => {
      if (!liveHlsActive && (!window.edgeStream.webrtc || window.edgeStream.webrtc.pc?.connectionState === "failed")) {
        connectLiveHlsFallback(liveData);
      }
    },
  });

  window.edgeStream.webrtc = client;
  connectedLiveSessionId = liveData.session?.session_id || null;
  webrtcFallbackTimer = setTimeout(() => {
    if (!liveHlsActive && window.edgeStream.webrtc === client && client.pc?.connectionState !== "connected") {
      connectLiveHlsFallback(liveData);
    }
  }, 8000);
  try {
    await client.start();
  } catch (_) {
    connectLiveHlsFallback(liveData);
  }
}

async function initLivePlayer() {
  configureLiveUi();
  errorOverlay.style.display = "none";
  showSpinner("Checking live broadcast status…");

  if (livePollInterval) clearInterval(livePollInterval);

  let state;
  try {
    state = await fetchLiveState();
  } catch (_) {
    showStateOverlay("Could not reach the server to check live broadcast status.", true);
    return;
  }

  if (state.active && state.session) {
    applyLiveMetadata(state.session);
    if (state.status === "live") {
      await connectWebRtcViewer(state);
    } else if (state.status === "starting") {
      showSpinner("Broadcast is starting — waiting for broadcaster camera…");
      statBuffer.textContent = "State: Starting";
    }
  } else if (state.status === "ended") {
    applyLiveMetadata(state.session);
    headerLivePill.style.display = "none";
    statBuffer.textContent = "State: Ended";
    showStateOverlay("This live broadcast has ended.", false);
    return;
  } else if (state.status === "failed") {
    applyLiveMetadata(state.session);
    headerLivePill.style.display = "none";
    statBuffer.textContent = "State: Failed";
    showStateOverlay(state.session?.error_msg || "This live broadcast failed to start.", true);
    return;
  } else {
    headerLivePill.style.display = "none";
    titleEl.textContent = "No Live Broadcast";
    statBuffer.textContent = "State: Offline";
    showStateOverlay("No live broadcast is currently active.", false);
    if (liveSessionQ) return;
  }

  // Keep viewer synchronized with broadcaster start/end/disconnect states.
  livePollInterval = setInterval(async () => {
    try {
      const latest = await fetchLiveState();
      if (latest.active && latest.session) {
        applyLiveMetadata(latest.session);
        headerLivePill.style.display = "inline-flex";
        if (
          latest.status === "live" &&
          ((!window.edgeStream.webrtc && !liveHlsActive) || connectedLiveSessionId !== latest.session.session_id)
        ) {
          await connectWebRtcViewer(latest);
        } else if (latest.status === "starting" && !window.edgeStream.webrtc) {
          errorOverlay.style.display = "none";
          showSpinner("Broadcast is starting — waiting for broadcaster camera…");
          statBuffer.textContent = "State: Starting";
        }
      } else {
        teardownWebRtc();
        headerLivePill.style.display = "none";
        if (latest.status === "failed") {
          clearInterval(livePollInterval);
          livePollInterval = null;
          statBuffer.textContent = "State: Failed";
          showStateOverlay(latest.session?.error_msg || "Live broadcast failed.", true);
        } else if (latest.status === "ended") {
          clearInterval(livePollInterval);
          livePollInterval = null;
          statBuffer.textContent = "State: Ended";
          showStateOverlay("This live broadcast has ended.", false);
        }
      }
    } catch (_) {
      // Poll silently; WebRTC connection stays active unless signaling/media fails.
    }
  }, 3000);
}

// ── VOD HLS mode (existing behavior preserved) ────────────────────────────────
async function loadVideoMeta() {
  try {
    const res = await fetch(`${activeBaseUrl}/videos/${encodeURIComponent(videoId)}`, {
      cache: "no-store",
      signal: AbortSignal.timeout(3000),
    });
    if (res.ok) {
      const meta = await res.json();
      document.title = `${meta.title} — EdgeStream AI`;
      titleEl.textContent = meta.title;
      if (meta.description) {
        descEl.textContent = meta.description;
        descCard.style.display = "block";
      }
      return;
    }
  } catch (_) {}
  titleEl.textContent = "Video";
}

async function initVodPlayer() {
  errorOverlay.style.display = "none";
  replayOverlay.style.display = "none";
  showSpinner("Loading video…");

  if (window.edgeStream.hls) {
    window.edgeStream.hls.destroy();
    window.edgeStream.hls = null;
  }

  statCache.textContent = "Source: Edge/Origin";
  const hlsUrl = `${activeBaseUrl}/hls/${encodeURIComponent(videoId)}/master.m3u8`;

  if (!Hls.isSupported()) {
    if (videoEl.canPlayType("application/vnd.apple.mpegurl")) {
      videoEl.src = hlsUrl;
      hideSpinner();
      return;
    }
    showStateOverlay("Your browser does not support HLS playback.", true);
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
    const levels = hls.levels;
    qualitySelect.innerHTML = '<option value="-1">Auto (ABR)</option>';

    levels.forEach((level, idx) => {
      const label = level.name || (level.height ? `${level.height}p` : `${Math.round(level.bitrate / 1000)} kbps`);
      const opt   = document.createElement("option");
      opt.value   = idx;
      opt.textContent = label;
      qualitySelect.appendChild(opt);
    });
  });

  hls.on(Hls.Events.LEVEL_SWITCHED, (event, data) => {
    const level = hls.levels[data.level];
    if (level) {
      const qLabel = level.name || (level.height ? `${level.height}p` : `Level ${data.level}`);
      statQuality.textContent = `Quality: ${qLabel}`;
      statBitrate.textContent = `Bitrate: ${Math.round(level.bitrate / 1000)} kbps`;
    }
  });

  hls.on(Hls.Events.FRAG_LOADED, (event, data) => {
    const stats = data.frag.stats;
    if (stats && stats.loaded && stats.tload > stats.tfirst) {
      const durationMs = stats.tload - stats.tfirst;
      const bytes      = stats.loaded;
      window.edgeStream.lastFragDuration = durationMs;
      window.edgeStream.lastFragSpeed    = (bytes * 8) / durationMs;
    }
  });

  hls.on(Hls.Events.ERROR, (event, data) => {
    if (data.details === Hls.ErrorDetails.BUFFER_STALLED_ERROR ||
        data.details === Hls.ErrorDetails.BUFFER_NUDGE_ON_STALL) {
      showSpinner();
    }
    if (data.fatal) {
      console.error("Fatal hls.js error:", data.type, data.details);
      showStateOverlay(`Playback error (${data.details}).`, true);
    }
  });

  if (statsInterval) clearInterval(statsInterval);
  statsInterval = setInterval(() => {
    if (!videoEl.duration) return;

    let bufferAhead = 0;
    for (let i = 0; i < videoEl.buffered.length; i++) {
      if (videoEl.buffered.start(i) <= videoEl.currentTime &&
          videoEl.currentTime  <= videoEl.buffered.end(i)) {
        bufferAhead = videoEl.buffered.end(i) - videoEl.currentTime;
        break;
      }
    }

    statBuffer.textContent = `Buffer: ${bufferAhead.toFixed(1)}s`;

    const bw = hls.bandwidthEstimate;
    if (bw) statBitrate.textContent = `Bitrate: ${Math.round(bw / 1000)} kbps`;
  }, 1000);
}

// ── Video element events ──────────────────────────────────────────────────────
videoEl.addEventListener("play", () => {
  replayOverlay.style.display = "none";
  updatePlayButton();
});
videoEl.addEventListener("pause", updatePlayButton);
videoEl.addEventListener("playing", () => {
  hideSpinner();
  replayOverlay.style.display = "none";
  updatePlayButton();
});
videoEl.addEventListener("waiting", () => {
  if (mode === "vod") showSpinner();
});
videoEl.addEventListener("ended", () => {
  hideSpinner();
  if (mode === "vod" && !videoEl.loop) {
    replayOverlay.style.display = "flex";
  }
  updatePlayButton();
});
videoEl.addEventListener("timeupdate", updateTimeDisplay);
videoEl.addEventListener("loadedmetadata", updateTimeDisplay);
videoEl.addEventListener("volumechange", () => {
  volumeSlider.value = videoEl.muted ? 0 : videoEl.volume;
  updateMuteButton();
});

// ── Button & Control handlers ─────────────────────────────────────────────────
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
    } else {
      await playerContainer.requestFullscreen();
    }
  } catch (_) {}
});

document.addEventListener("fullscreenchange", () => {
  const isFs = Boolean(document.fullscreenElement);
  btnFullscreen.classList.toggle("active", isFs);
  btnFullscreen.textContent = isFs ? "Exit Fullscreen" : "Fullscreen";
});

qualitySelect.addEventListener("change", () => {
  const hls = window.edgeStream.hls;
  if (!hls) return;
  const val = parseInt(qualitySelect.value, 10);
  hls.currentLevel = val;
  statQuality.textContent = val === -1 ? "Quality: Auto" : `Quality: ${qualitySelect.options[qualitySelect.selectedIndex]?.textContent || val}`;
});

speedSelect.addEventListener("change", () => {
  if (mode === "live") return;
  videoEl.playbackRate = parseFloat(speedSelect.value);
});

// Keyboard shortcuts
document.addEventListener("keydown", (e) => {
  if (["INPUT", "TEXTAREA", "SELECT"].includes(document.activeElement?.tagName)) return;
  const key = e.key.toLowerCase();
  if (key === " " || key === "k") {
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

// ── Boot ─────────────────────────────────────────────────────────────────────
if (mode === "live") {
  initLivePlayer();
} else {
  loadVideoMeta();
  initVodPlayer();
}
