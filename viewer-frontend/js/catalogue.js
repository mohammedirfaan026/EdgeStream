/**
 * catalogue.js - Fetches active live broadcast state and uploaded VOD list on index.html.
 *
 * Uses same-origin HTTPS/HTTP requests so public HTTPS deployments avoid
 * mixed-content errors. Live status is always fetched with cache: "no-store".
 */

(function () {
  "use strict";

  const grid = document.getElementById("video-grid");
  const errorBox = document.getElementById("error-box");
  const errorMsg = document.getElementById("error-msg");
  const retryBtn = document.getElementById("retry-btn");
  const searchInput = document.getElementById("search-input");
  const sortSelect = document.getElementById("sort-select");
  const refreshBtn = document.getElementById("refresh-btn");
  const videoCount = document.getElementById("video-count");
  const liveSlot = document.getElementById("live-slot");
  const liveStatusHint = document.getElementById("live-status-hint");
  const headerLiveStatus = document.getElementById("header-live-status");
  const btnTheme = document.getElementById("btn-theme");

  let allVideos = [];
  let lastLiveSnapshot = "";

  // ── Theme toggle ──────────────────────────────────────────────────────────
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

  function getApiBase() {
    const qsServer = (new URLSearchParams(window.location.search).get("server") || "").trim().replace(/\/+$/, "");
    if (qsServer && (/^https:\/\//i.test(qsServer) || (window.location.protocol !== "https:" && /^http:\/\//i.test(qsServer)))) {
      return qsServer;
    }
    if (window.EDGESTREAM_CONFIG && window.EDGESTREAM_CONFIG.apiBase) {
      return window.EDGESTREAM_CONFIG.apiBase.replace(/\/+$/, "");
    }
    return window.location.origin;
  }

  function playerUrl(queryStr) {
    const base = getApiBase();
    const extra = base !== window.location.origin ? `&server=${encodeURIComponent(base)}` : "";
    return `player.html?${queryStr}${extra}`;
  }

  function escHtml(str) {
    return String(str ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  function formatDuration(seconds) {
    const m = Math.floor(seconds / 60);
    const s = Math.floor(seconds % 60);
    return `${m}:${String(s).padStart(2, "0")}`;
  }

  function formatRelativeStart(startedAt) {
    if (!startedAt) return "Starting stream...";
    const raw = String(startedAt).replace(" ", "T");
    const iso = raw.endsWith("Z") || raw.includes("+") ? raw : `${raw}Z`;
    const dt = new Date(iso);
    if (Number.isNaN(dt.getTime())) return "Started recently";
    const diffMin = Math.max(0, Math.round((Date.now() - dt.getTime()) / 60000));
    if (diffMin < 1) return "Started just now";
    if (diffMin < 60) return `Started ${diffMin}m ago`;
    const hrs = Math.floor(diffMin / 60);
    return `Started ${hrs}h ago`;
  }

  // ── Live broadcast banner ─────────────────────────────────────────────────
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
      liveStatusHint.textContent = "Live status unavailable";
      headerLiveStatus.hidden = true;
      liveSlot.innerHTML =
        '<div class="live-quiet-bar">Could not check live broadcast status right now.</div>';
    }
  }

  function renderLiveSlot(data) {
    if (data && data.active && data.session) {
      const s = data.session;
      const isLive = data.status === "live";
      liveStatusHint.textContent = isLive ? "On air now" : "Preparing broadcast";
      headerLiveStatus.hidden = false;
      headerLiveStatus.className = isLive ? "live-badge" : "status-chip chip-watch";
      headerLiveStatus.textContent = isLive ? "LIVE" : "STARTING";

      const href = playerUrl(`mode=live&session=${encodeURIComponent(s.session_id)}`);
      const startedText = formatRelativeStart(s.started_at);

      liveSlot.innerHTML = `
        <a class="live-spotlight" href="${href}">
          <div class="live-spotlight-left">
            <div class="live-spotlight-meta-row">
              <span class="${isLive ? "live-badge" : "status-chip chip-watch"}">
                ${isLive ? "LIVE" : "STARTING"}
              </span>
              <span class="status-chip chip-idle">Low-delay live video</span>
            </div>
            <div class="live-spotlight-title">${escHtml(s.title)}</div>
            ${s.description ? `<div class="live-spotlight-desc">${escHtml(s.description)}</div>` : ""}
            <div class="live-spotlight-time">${escHtml(startedText)}</div>
          </div>
          <div>
            <span class="ctrl-btn primary">${isLive ? "Watch live" : "Open player"}</span>
          </div>
        </a>`;
      return;
    }

    liveStatusHint.textContent = "No live broadcast";
    headerLiveStatus.hidden = true;
    liveSlot.innerHTML = `
      <div class="live-quiet-bar">
        <span class="status-chip chip-idle">Offline</span>
        <span>No live stream right now. Recorded videos are ready below.</span>
      </div>`;
  }

  // ── Fetch and render VOD library ──────────────────────────────────────────
  async function loadCatalogue() {
    errorBox.hidden = true;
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
      videoCount.textContent = "";
      errorMsg.textContent = "Could not reach the video server. Check that Origin/Edge servers are running.";
      errorBox.hidden = false;
    }
  }

  function renderCatalogue() {
    const query = searchInput.value.trim().toLowerCase();
    const sortBy = sortSelect.value;

    const filtered = allVideos.filter((v) =>
      !query ||
      (v.title || "").toLowerCase().includes(query) ||
      (v.description || "").toLowerCase().includes(query)
    );

    if (sortBy === "title") {
      filtered.sort((a, b) => (a.title || "").localeCompare(b.title || ""));
    } else if (sortBy === "shortest") {
      filtered.sort((a, b) => (a.duration_s || 0) - (b.duration_s || 0));
    }

    if (allVideos.length === 0) {
      videoCount.textContent = "0 videos";
      grid.innerHTML = `
        <div class="state-box">
          <p>No videos have been uploaded yet. Upload a video from the Admin page to show it here.</p>
        </div>`;
      return;
    }

    videoCount.textContent =
      filtered.length === allVideos.length
        ? `${allVideos.length} ${allVideos.length === 1 ? "video" : "videos"}`
        : `${filtered.length} of ${allVideos.length}`;

    if (filtered.length === 0) {
      grid.innerHTML = `
        <div class="state-box">
          <p>No videos match "${escHtml(searchInput.value.trim())}".</p>
          <button type="button" id="clear-search-btn" class="ctrl-btn">Clear search</button>
        </div>`;
      const clearBtn = document.getElementById("clear-search-btn");
      if (clearBtn) {
        clearBtn.addEventListener("click", () => {
          searchInput.value = "";
          renderCatalogue();
        });
      }
      return;
    }

    grid.innerHTML = filtered.map((v) => renderCard(v)).join("");

    grid.querySelectorAll(".video-thumb-img").forEach((img) => {
      img.addEventListener("error", () => {
        img.hidden = true;
      });
    });
  }

  function renderCard(video) {
    const durationStr = video.duration_s ? formatDuration(video.duration_s) : "";
    const resList = Array.isArray(video.resolutions) ? video.resolutions : [];
    const maxRes = resList.length ? resList[resList.length - 1] : "Auto";
    const base = getApiBase();
    const thumbPath = video.thumbnail_url || `/hls/${encodeURIComponent(video.video_id)}/thumbnail.jpg`;
    const thumbUrl = /^https?:\/\//i.test(thumbPath) ? thumbPath : `${base}${thumbPath}`;

    return `
      <a class="video-card" href="${playerUrl(`id=${encodeURIComponent(video.video_id)}`)}">
        <div class="video-thumb">
          <img class="video-thumb-img" src="${escHtml(thumbUrl)}" alt="" loading="lazy" decoding="async" />
          <span class="thumb-play-circle" aria-hidden="true">
            <svg width="20" height="20" viewBox="0 0 24 24" fill="currentColor">
              <polygon points="7,4 20,12 7,20"/>
            </svg>
          </span>
          ${durationStr ? `<span class="thumb-duration">${durationStr}</span>` : ""}
        </div>
        <div class="video-card-body">
          <div class="video-card-title">${escHtml(video.title)}</div>
          ${video.description ? `<div class="video-card-desc">${escHtml(video.description)}</div>` : ""}
          <div class="video-card-meta">
            <span class="quality-note">Up to ${escHtml(maxRes)}</span>
            <div class="res-list">
              ${resList.map((r) => `<span class="res-badge">${escHtml(r)}</span>`).join("")}
            </div>
          </div>
        </div>
      </a>`;
  }

  // ── Event listeners ───────────────────────────────────────────────────────
  searchInput.addEventListener("input", renderCatalogue);
  sortSelect.addEventListener("change", renderCatalogue);

  refreshBtn.addEventListener("click", async () => {
    refreshBtn.disabled = true;
    refreshBtn.textContent = "Refreshing...";
    await Promise.all([loadLiveStatus(), loadCatalogue()]);
    refreshBtn.disabled = false;
    refreshBtn.textContent = "Refresh";
  });

  retryBtn.addEventListener("click", () => {
    loadLiveStatus();
    loadCatalogue();
  });

  // ── Boot ──────────────────────────────────────────────────────────────────
  loadLiveStatus();
  loadCatalogue();
  setInterval(loadLiveStatus, 5000);
})();
