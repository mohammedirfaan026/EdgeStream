/**
 * catalogue.js — Fetches the video list and renders the catalogue grid on index.html.
 *
 * Requests go through the EDGE server (Laptop B) first so the response is cached.
 * If the edge server is unreachable, falls back to origin (Laptop A / current origin).
 */

// ── Configuration ─────────────────────────────────────────────────────────────
const EDGE_URL   = "http://10.1.3.53";        // Laptop B — edge server (Nginx)
const ORIGIN_URL = "http://10.1.4.216:8000";  // Laptop A — origin server / direct fallback

const grid        = document.getElementById("video-grid");
const errorMsg    = document.getElementById("error-msg");
const searchInput = document.getElementById("search-input");
const refreshBtn  = document.getElementById("refresh-btn");

let allVideos = [];

function getCandidateBases() {
  const bases = [EDGE_URL, ORIGIN_URL];
  if (window.location.protocol.startsWith("http") && !bases.includes(window.location.origin)) {
    bases.push(window.location.origin);
  }
  return bases;
}

// ── Fetch and render video list ───────────────────────────────────────────────
async function loadCatalogue() {
  errorMsg.style.display = "none";
  grid.innerHTML = '<div class="loading-msg">Loading videos…</div>';

  let videos = null;

  for (const base of getCandidateBases()) {
    try {
      const res = await fetch(`${base}/videos`, { signal: AbortSignal.timeout(2500) });
      if (res.ok) {
        videos = await res.json();
        break;
      }
    } catch (_) {
      // Try next endpoint
    }
  }

  if (videos === null) {
    grid.innerHTML = "";
    errorMsg.textContent = "Could not reach the video server. Check that Origin/Edge servers are running.";
    errorMsg.style.display = "block";
    return;
  }

  allVideos = videos;
  renderCatalogue();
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
  await loadCatalogue();
  refreshBtn.disabled = false;
  refreshBtn.textContent = "Refresh";
});

// ── Start ─────────────────────────────────────────────────────────────────────
loadCatalogue();
