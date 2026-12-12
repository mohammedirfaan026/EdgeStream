/**
 * player.js — Initialises hls.js, loads the video stream (Edge first with Origin fallback),
 * manages all player buttons/controls (play/pause, replay, seek, mute/volume, speed,
 * quality, loop, PiP, fullscreen), and exposes shared state for metrics.js.
 */

// ── Configuration ─────────────────────────────────────────────────────────────
const EDGE_URL   = "http://10.1.3.101";      // Laptop B — edge server (Nginx)
const ORIGIN_URL = "http://10.1.4.216:8000"; // Laptop A — origin server

// ── DOM references ────────────────────────────────────────────────────────────
const playerContainer  = document.getElementById("player-container");
const videoEl          = document.getElementById("videoEl");
const qualitySelect    = document.getElementById("quality-select");
const speedSelect      = document.getElementById("speed-select");
const statQuality      = document.getElementById("stat-quality");
const statBuffer       = document.getElementById("stat-buffer");
const statBitrate      = document.getElementById("stat-bitrate");
const statCache        = document.getElementById("stat-cache");
const titleEl          = document.getElementById("video-title");
const descCard         = document.getElementById("desc-card");
const descEl           = document.getElementById("video-description");
const bufferingSpinner = document.getElementById("buffering-spinner");
const replayOverlay    = document.getElementById("replay-overlay");
const overlayReplayBtn = document.getElementById("overlay-replay-btn");
const errorOverlay     = document.getElementById("error-overlay");
const errorOverlayMsg  = document.getElementById("error-overlay-msg");
const retryBtn         = document.getElementById("retry-btn");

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

// ── Read video ID from URL query string ───────────────────────────────────────
const params  = new URLSearchParams(window.location.search);
const videoId = params.get("id");

if (!videoId) {
  document.body.innerHTML = '<p style="color:#f87171;padding:2rem">No video ID specified. <a href="index.html" style="color:#3b82f6">Go back</a></p>';
  throw new Error("No video ID");
}

// ── Shared state (read by metrics.js) ─────────────────────────────────────────
window.edgeStream = {
  videoId,
  hls: null,
  sessionId: crypto.randomUUID(),
  lastFragDuration: 0,
  lastFragSpeed: 0,
};

let activeBaseUrl = EDGE_URL;
let statsInterval = null;

function getCandidateBases() {
  const bases = [EDGE_URL, ORIGIN_URL];
  if (window.location.protocol.startsWith("http") && !bases.includes(window.location.origin)) {
    bases.push(window.location.origin);
  }
  return bases;
}

async function resolveStreamBase() {
  for (const base of getCandidateBases()) {
    try {
      const res = await fetch(`${base}/hls/${encodeURIComponent(videoId)}/master.m3u8`, {
        method: "GET",
        signal: AbortSignal.timeout(2500),
      });
      if (res.ok) {
        return { base, label: base === EDGE_URL ? "Edge" : "Origin" };
      }
    } catch (_) {
      // Try next base
    }
  }
  const fallback = window.location.protocol.startsWith("http") ? window.location.origin : ORIGIN_URL;
  return { base: fallback, label: "Origin" };
}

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
  timeDisplay.textContent = `${formatTime(videoEl.currentTime)} / ${formatTime(videoEl.duration)}`;
}

function replayVideo() {
  replayOverlay.style.display = "none";
  errorOverlay.style.display = "none";
  videoEl.currentTime = 0;
  videoEl.play().catch(() => {});
}

// ── Load video metadata ───────────────────────────────────────────────────────
async function loadVideoMeta() {
  for (const base of getCandidateBases().slice().reverse()) {
    try {
      const res = await fetch(`${base}/videos/${encodeURIComponent(videoId)}`, {
        signal: AbortSignal.timeout(2500),
      });
      if (!res.ok) continue;
      const meta = await res.json();
      document.title = `${meta.title} — EdgeStream AI`;
      titleEl.textContent = meta.title;
      if (meta.description) {
        descEl.textContent = meta.description;
        descCard.style.display = "block";
      }
      return;
    } catch (_) {
      // Try next
    }
  }
  titleEl.textContent = "Video";
}

// ── Initialise hls.js ─────────────────────────────────────────────────────────
async function initPlayer() {
  errorOverlay.style.display = "none";
  replayOverlay.style.display = "none";
  bufferingSpinner.style.display = "flex";

  if (window.edgeStream.hls) {
    window.edgeStream.hls.destroy();
    window.edgeStream.hls = null;
  }

  const resolved = await resolveStreamBase();
  activeBaseUrl = resolved.base;
  statCache.textContent = `Source: ${resolved.label}`;

  const hlsUrl = `${activeBaseUrl}/hls/${encodeURIComponent(videoId)}/master.m3u8`;

  if (!Hls.isSupported()) {
    if (videoEl.canPlayType("application/vnd.apple.mpegurl")) {
      videoEl.src = hlsUrl;
      bufferingSpinner.style.display = "none";
      return;
    }
    bufferingSpinner.style.display = "none";
    errorOverlayMsg.textContent = "Your browser does not support HLS playback.";
    errorOverlay.style.display = "flex";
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
    bufferingSpinner.style.display = "none";
    const levels = hls.levels;
    qualitySelect.innerHTML = '<option value="-1">Auto (ABR)</option>';

    levels.forEach((level, idx) => {
      const label = level.name || (level.height ? `${level.height}p` : `${Math.round(level.bitrate / 1000)} kbps`);
      const opt   = document.createElement("option");
      opt.value   = idx;
      opt.textContent = label;
      qualitySelect.appendChild(opt);
    });

    document.getElementById("risk-indicator").style.display = "flex";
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
      bufferingSpinner.style.display = "flex";
    }
    if (data.fatal) {
      bufferingSpinner.style.display = "none";
      console.error("Fatal hls.js error:", data.type, data.details);
      errorOverlayMsg.textContent = `Playback error (${data.details}).`;
      errorOverlay.style.display = "flex";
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
  bufferingSpinner.style.display = "none";
  replayOverlay.style.display = "none";
  updatePlayButton();
});
videoEl.addEventListener("waiting", () => {
  bufferingSpinner.style.display = "flex";
});
videoEl.addEventListener("ended", () => {
  bufferingSpinner.style.display = "none";
  if (!videoEl.loop) {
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
  if (videoEl.ended) {
    replayVideo();
  } else if (videoEl.paused) {
    videoEl.play().catch(() => {});
  } else {
    videoEl.pause();
  }
});

btnReplay.addEventListener("click", replayVideo);
overlayReplayBtn.addEventListener("click", replayVideo);
retryBtn.addEventListener("click", initPlayer);

btnRew.addEventListener("click", () => {
  videoEl.currentTime = Math.max(0, videoEl.currentTime - 10);
});

btnFwd.addEventListener("click", () => {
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
  videoEl.playbackRate = parseFloat(speedSelect.value);
});

// Keyboard shortcuts
document.addEventListener("keydown", (e) => {
  if (["INPUT", "TEXTAREA", "SELECT"].includes(document.activeElement?.tagName)) return;
  const key = e.key.toLowerCase();
  if (key === " " || key === "k") {
    e.preventDefault();
    btnPlay.click();
  } else if (key === "r") {
    e.preventDefault();
    replayVideo();
  } else if (key === "m") {
    e.preventDefault();
    btnMute.click();
  } else if (key === "f") {
    e.preventDefault();
    btnFullscreen.click();
  } else if (e.key === "ArrowLeft") {
    e.preventDefault();
    videoEl.currentTime = Math.max(0, videoEl.currentTime - 5);
  } else if (e.key === "ArrowRight") {
    e.preventDefault();
    const max = Number.isFinite(videoEl.duration) ? videoEl.duration : videoEl.currentTime + 5;
    videoEl.currentTime = Math.min(max, videoEl.currentTime + 5);
  }
});

// ── Boot ─────────────────────────────────────────────────────────────────────
loadVideoMeta();
initPlayer();
