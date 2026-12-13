/**
 * catalogue.js — Fetches active live broadcast state and uploaded VOD list on index.html.
 *
 * Uses same-origin HTTPS/HTTP requests so public HTTPS deployments avoid
 * mixed-content errors. Live status is always fetched with cache: "no-store".
 */

const grid           = document.getElementById("video-grid");
const errorMsg       = document.getElementById("error-msg");
const searchInput    = document.getElementById("search-input");
const refreshBtn     = document.getElementById("refresh-btn");
const liveSlot       = document.getElementById("live-slot");
const liveStatusHint = document.getElementById("live-status-hint");

let allVideos = [];
let lastLiveSnapshot = "";

function getApiBase() {
  if (window.EDGESTREAM_CONFIG && window.EDGESTREAM_CONFIG.apiBase) {
    return window.EDGESTREAM_CONFIG.apiBase.replace(/\/+$/, "");
  }
  return window.location.origin;
}

// ── Live broadcast banner ─────────────────────────────────────────────────────
async function loadLiveStatus() {
  const base = getApiBase();
  try {
    const res = await fetch(`${base}/live/current`, {
      cache: "no-store",
      signal: AbortSignal.timeout(4000),
    });
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    const data = await res.json();
    const snap = JSON.stringify(data);
    if (snap === lastLiveSnapshot) return;
    lastLiveSnapshot = snap;
    renderLiveSlot(data);
  } catch (_) {
    liveStatusHint.textContent = "Unavailable";
    liveSlot.innerHTML = '<div class="live-empty-card">Could not check live broadcast status right now.</div>';
  }
}

function renderLiveSlot(data) {
  if (data && data.active && data.session) {
    const s = data.session;
    const isLive = data.status === "live";
    liveStatusHint.textContent = isLive ? "On Air" : "Starting";
    const href = `player.html?mode=live&session=${encodeURIComponent(s.session_id)}`;
    const startedText = s.started_at
      ? `Started ${escHtml(s.started_at.replace("T", " ").slice(0, 19))} UTC`
      : "Connecting publisher…";

    liveSlot.innerHTML = `
      <a class="live-banner-card ${isLive ? "is-live" : "is-starting"}" href="${href}">
        <div class="live-banner-badge-wrap">
          <span class="live-pill ${isLive ? "live-pill-on" : "live-pill-starting"}">
            ${isLive ? "● LIVE" : "◐ STARTING"}
          </span>
          <span class="live-proto-tag">WebRTC · Low Latency</span>
        </div>
        <div class="live-banner-body">
          <div class="live-banner-title">${escHtml(s.title)}</div>
          ${s.description ? `<div class="live-banner-desc">${escHtml(s.description)}</div>` : ""}
          <div class="live-banner-meta">${startedText} · Ephemeral (not recorded)</div>
        </div>
        <div class="live-banner-cta">
          <span class="ctrl-btn primary">${isLive ? "Watch Live →" : "Open Live Player →"}</span>
        </div>
      </a>`;
    return;
  }

  liveStatusHint.textContent = "Offline";
  liveSlot.innerHTML = `
    <div class="live-empty-card">
      <span class="live-pill live-pill-off">OFFLINE</span>
      <span>No live broadcast is active right now. Uploaded videos remain available below.</span>
    </div>`;
}

// ── Fetch and render VOD video list ───────────────────────────────────────────
async function loadCatalogue() {
  errorMsg.style.display = "none";
  const base = getApiBase();

  try {
    const res = await fetch(`${base}/videos`, {
      cache: "no-store",
      signal: AbortSignal.timeout(4000),
    });
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    allVideos = await res.json();
    renderCatalogue();
  } catch (_) {
    grid.innerHTML = "";
    errorMsg.textContent = "Could not reach the video server. Check that Origin/Edge servers are running.";
    errorMsg.style.display = "block";
  }
}

function renderCatalogue() {
  const query = searchInput.value.trim().toLowerCase();
  const filtered = allVideos.filter(v =>
    !query ||
    (v.title || "").toLowerCase().includes(query) ||
    (v.description || "").toLowerCase().includes(query)
  );

  if (allVideos.length === 0) {
    grid.innerHTML = '<p class="loading-msg">No videos available yet. Upload one via the admin interface.</p>';
    return;
  }

  if (filtered.length === 0) {
    grid.innerHTML = '<p class="loading-msg">No videos match your search.</p>';
    return;
  }

  grid.innerHTML = filtered.map(v => renderCard(v)).join("");
}

function renderCard(video) {
  const durationStr = video.duration_s ? formatDuration(video.duration_s) : "";
  const resList = Array.isArray(video.resolutions) ? video.resolutions : [];

  return `
    <a class="video-card" href="player.html?id=${encodeURIComponent(video.video_id)}">
      <div class="video-thumb">
        🎬
        ${durationStr ? `<span class="thumb-duration">${durationStr}</span>` : ""}
      </div>
      <div class="video-card-body">
        <div class="video-card-title">${escHtml(video.title)}</div>
        ${video.description ? `<div class="video-card-desc">${escHtml(video.description)}</div>` : ""}
        <div class="video-card-meta">
          ${resList.map(r => `<span class="res-badge">${escHtml(r)}</span>`).join("")}
        </div>
      </div>
    </a>`;
}

function formatDuration(seconds) {
  const m = Math.floor(seconds / 60);
  const s = Math.floor(seconds % 60);
  return `${m}:${s.toString().padStart(2, "0")}`;
}

function escHtml(str) {
  return String(str)
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
}

// ── Event listeners ───────────────────────────────────────────────────────────
searchInput.addEventListener("input", renderCatalogue);
refreshBtn.addEventListener("click", async () => {
  refreshBtn.disabled = true;
  refreshBtn.textContent = "Refreshing…";
  await Promise.all([loadLiveStatus(), loadCatalogue()]);
  refreshBtn.disabled = false;
  refreshBtn.textContent = "Refresh";
});

// ── Start ─────────────────────────────────────────────────────────────────────
loadLiveStatus();
loadCatalogue();
setInterval(loadLiveStatus, 5000);
