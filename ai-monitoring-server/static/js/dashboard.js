/**
 * dashboard.js - Plain-English End-to-End Streaming & AI Monitor
 *
 * Works standalone on :8001/dashboard, behind Nginx (/ai/dashboard), or via Vercel rewrites.
 * Zero external CDN dependencies so closed LAN deployments load offline instantly.
 */

(function () {
  "use strict";

  const POLL_INTERVAL_MS = 5000;

  const pathname = window.location.pathname;
  const API_BASE = pathname.startsWith("/ai/") || pathname === "/ai" ? "/ai" : "";

  const state = {
    tab: "active",
    chartMode: "buffer",
    search: "",
    includeSynthetic: false,
    pausedPolling: false,
    expandedSessions: new Set(),
    lastData: null,
  };

  // DOM references
  const errorBanner = document.getElementById("error-banner");
  const errorTitle = document.getElementById("error-title");
  const errorDetail = document.getElementById("error-detail");
  const loadingBanner = document.getElementById("loading-banner");
  const syncStatus = document.getElementById("sync-status");

  const btnTestData = document.getElementById("btn-test-data");
  const btnPausePoll = document.getElementById("btn-pause-poll");
  const btnRefresh = document.getElementById("btn-refresh");
  const btnRetry = document.getElementById("btn-retry");
  const btnTheme = document.getElementById("btn-theme");

  const tabActive = document.getElementById("tab-active");
  const tabRecent = document.getElementById("tab-recent");
  const countActive = document.getElementById("count-active");
  const countRecent = document.getElementById("count-recent");
  const deviceSearch = document.getElementById("device-search");

  const chartButtons = Array.from(document.querySelectorAll("[data-chart-mode]"));
  const chartSubtitle = document.getElementById("chart-subtitle");
  const chartContainer = document.getElementById("chart-container");
  const chartReadout = document.getElementById("chart-readout");

  // ── Theme toggle ──────────────────────────────────────────────────────────
  function syncThemeButton() {
    const current = document.documentElement.getAttribute("data-theme") || "light";
    btnTheme.textContent = current === "dark" ? "Light mode" : "Dark mode";
  }

  btnTheme.addEventListener("click", () => {
    const current = document.documentElement.getAttribute("data-theme") || "light";
    const next = current === "dark" ? "light" : "dark";
    document.documentElement.setAttribute("data-theme", next);
    try {
      localStorage.setItem("edgestream_monitor_theme", next);
    } catch (_) {}
    syncThemeButton();
    if (state.lastData) renderChart(state.lastData);
  });
  syncThemeButton();

  // ── Helpers ───────────────────────────────────────────────────────────────
  function esc(val) {
    return String(val ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  function toneClass(tone) {
    if (tone === "smooth" || tone === "good" || tone === "online") return "tone-good";
    if (tone === "watch") return "tone-watch";
    if (tone === "trouble" || tone === "issue" || tone === "offline") return "tone-issue";
    return "tone-idle";
  }

  function statusMark(tone) {
    if (tone === "smooth" || tone === "good") return "OK";
    if (tone === "watch") return "Watch";
    if (tone === "trouble" || tone === "issue") return "Alert";
    return "Info";
  }

  function formatRelativeTime(isoStr) {
    if (!isoStr) return "Unknown";
    const dt = new Date(isoStr);
    if (Number.isNaN(dt.getTime())) return String(isoStr);
    const diffSec = Math.max(0, Math.round((Date.now() - dt.getTime()) / 1000));
    if (diffSec < 10) return "Just now";
    if (diffSec < 60) return `${diffSec}s ago`;
    const mins = Math.floor(diffSec / 60);
    if (mins < 60) return `${mins}m ago`;
    const hrs = Math.floor(mins / 60);
    if (hrs < 24) return `${hrs}h ago`;
    return dt.toLocaleDateString();
  }

  function formatClock(isoStr) {
    if (!isoStr) return "Unknown";
    const dt = new Date(isoStr);
    if (Number.isNaN(dt.getTime())) return String(isoStr);
    return dt.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", second: "2-digit" });
  }

  function formatDuration(sec) {
    const total = Math.max(0, Math.round(sec || 0));
    const m = Math.floor(total / 60);
    const s = total % 60;
    if (m >= 60) {
      const h = Math.floor(m / 60);
      return `${h}h ${m % 60}m`;
    }
    if (m > 0) return `${m}m ${s}s`;
    return `${s}s`;
  }

  function formatKbps(kbps) {
    if (!kbps || kbps <= 0) return "Auto";
    if (kbps >= 1000) return `${(kbps / 1000).toFixed(1)} Mbps`;
    return `${Math.round(kbps)} kbps`;
  }

  function deviceSvg(kind) {
    const k = String(kind || "").toLowerCase();
    if (k === "mobile") {
      return `<svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" aria-hidden="true"><rect x="7" y="2" width="10" height="20" rx="2"/><line x1="12" y1="18" x2="12" y2="18.01"/></svg>`;
    }
    if (k === "tablet") {
      return `<svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" aria-hidden="true"><rect x="4" y="2" width="16" height="20" rx="2"/><line x1="12" y1="18" x2="12" y2="18.01"/></svg>`;
    }
    return `<svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" aria-hidden="true"><rect x="2" y="3" width="20" height="14" rx="2"/><line x1="8" y1="21" x2="16" y2="21"/><line x1="12" y1="17" x2="12" y2="21"/></svg>`;
  }

  // ── Data fetching ─────────────────────────────────────────────────────────
  async function loadDashboard() {
    try {
      const qs = state.includeSynthetic ? "?include_synthetic=true" : "";
      const res = await fetch(`${API_BASE}/dashboard/data${qs}`, {
        cache: "no-store",
        signal: AbortSignal.timeout(4500),
      });
      if (!res.ok) throw new Error(`Server returned HTTP ${res.status}`);
      const data = await res.json();

      state.lastData = data;
      loadingBanner.hidden = true;
      errorBanner.hidden = true;

      renderAll(data);
      syncStatus.textContent = `Updated ${new Date().toLocaleTimeString()}`;
    } catch (err) {
      loadingBanner.hidden = true;
      errorTitle.textContent = "Could not reach the monitoring server";
      errorDetail.textContent = `${err.message}. Check that the AI monitoring service is running, then try again.`;
      errorBanner.hidden = false;
      syncStatus.textContent = "Connection error";
    }
  }

  // ── Renderers ─────────────────────────────────────────────────────────────
  function renderAll(data) {
    renderDataToggle(data.data_notes);
    renderVerdict(data.ai_summary);
    renderSummary(data);
    renderPipeline(data.pipeline);
    renderDevices(data);
    renderContentBreakdown(data.content_breakdown);
    renderChart(data);
    renderChecksTable(data.ai?.recent_predictions || []);
  }

  function renderDataToggle(notes) {
    if (!notes) return;
    const synthCount = notes.synthetic_sessions_count || 0;
    if (synthCount > 0) {
      btnTestData.hidden = false;
      btnTestData.setAttribute("aria-pressed", String(state.includeSynthetic));
      btnTestData.textContent = state.includeSynthetic
        ? `Showing ${synthCount} test sessions`
        : `Include ${synthCount} test sessions`;
    } else {
      btnTestData.hidden = true;
    }
  }

  function renderVerdict(ai) {
    if (!ai) return;
    const pill = document.getElementById("verdict-pill");
    const engine = document.getElementById("verdict-engine");
    const headline = document.getElementById("verdict-headline");
    const narrative = document.getElementById("verdict-narrative");
    const scoreEl = document.getElementById("verdict-score");
    const scoreFill = document.getElementById("verdict-score-fill");
    const insightsWrap = document.getElementById("verdict-insights");
    const findingsCol = document.getElementById("findings-col");
    const recsCol = document.getElementById("recs-col");
    const findingsList = document.getElementById("findings-list");
    const recsList = document.getElementById("recs-list");

    const tone = ai.status_tone || "idle";
    const pillLabels = {
      good: "Healthy",
      watch: "Needs attention",
      issue: "Playback trouble",
      idle: "Idle",
    };
    pill.className = `status-pill ${toneClass(tone)}`;
    pill.textContent = pillLabels[tone] || "Status";
    engine.textContent = ai.model_label || "AI Health Analysis";
    headline.textContent = ai.headline || "Streaming status unavailable";
    narrative.textContent = ai.narrative || "";

    if (typeof ai.health_score === "number") {
      scoreEl.textContent = `${ai.health_score} / 100`;
      scoreFill.style.width = `${Math.max(4, Math.min(100, ai.health_score))}%`;
    } else {
      scoreEl.textContent = "Idle";
      scoreFill.style.width = "0%";
    }

    const findings = Array.isArray(ai.findings) ? ai.findings : [];
    const recs = Array.isArray(ai.recommendations) ? ai.recommendations : [];

    if (findings.length === 0 && recs.length === 0) {
      insightsWrap.hidden = true;
      return;
    }

    insightsWrap.hidden = false;
    findingsCol.hidden = findings.length === 0;
    recsCol.hidden = recs.length === 0;

    findingsList.innerHTML = findings
      .map(
        (f) => `
          <li>
            <span class="insight-mark ${toneClass(f.tone)}">${esc(statusMark(f.tone))}</span>
            <span>${esc(f.text)}</span>
          </li>`
      )
      .join("");

    recsList.innerHTML = recs
      .map(
        (r) => `
          <li>
            <span class="insight-mark tone-idle">Tip</span>
            <span>${esc(r)}</span>
          </li>`
      )
      .join("");
  }

  function renderSummary(data) {
    const ov = data.overview || {};
    const cache = data.cache || {};
    const pipeAi = data.pipeline?.ai || {};

    const connected = ov.connected_now || 0;
    document.getElementById("kpi-connected").textContent = String(connected);
    if (connected > 0) {
      const parts = [];
      if (ov.live_viewers) parts.push(`${ov.live_viewers} live`);
      if (ov.vod_viewers) parts.push(`${ov.vod_viewers} on-demand`);
      document.getElementById("kpi-connected-note").textContent =
        `${parts.join(", ")} (${ov.total_sessions || 0} total recorded)`;
    } else {
      document.getElementById("kpi-connected-note").textContent =
        `${ov.total_sessions || 0} past sessions recorded`;
    }

    const expVal = document.getElementById("kpi-experience");
    const expNote = document.getElementById("kpi-experience-note");
    if (connected > 0) {
      const smooth = ov.smooth_now || 0;
      const risk = (ov.watch_now || 0) + (ov.trouble_now || 0);
      expVal.textContent = `${smooth} of ${connected} smooth`;
      expNote.textContent =
        risk > 0
          ? `${risk} needing attention, avg ${ov.avg_buffer_s ?? 0}s buffer`
          : `Avg ${ov.avg_buffer_s ?? 0}s saved ahead`;
    } else {
      expVal.textContent = "Idle";
      expNote.textContent =
        ov.total_buffering_events > 0
          ? `${ov.total_buffering_events} pauses in recorded sessions`
          : "No pauses recorded";
    }

    const cacheVal = document.getElementById("kpi-cache");
    const cacheNote = document.getElementById("kpi-cache-note");
    if (cache.total > 0) {
      const pct = Math.round((cache.hit_ratio || 0) * 100);
      cacheVal.textContent = `${pct}% from edge`;
      cacheNote.textContent = `${cache.hits} fast hits, ${cache.misses} from origin`;
    } else {
      cacheVal.textContent = "No data yet";
      cacheNote.textContent = "Populates during video playback";
    }

    document.getElementById("kpi-warnings").textContent = String(pipeAi.high_risk_count || 0);
    document.getElementById("kpi-warnings-note").textContent =
      `Out of ${pipeAi.total_predictions || 0} checks (${pipeAi.engine_name || "AI"})`;
  }

  function renderPipeline(pipe) {
    if (!pipe) return;
    const origin = pipe.origin || {};
    const edge = pipe.edge || {};
    const viewers = pipe.viewers || {};
    const ai = pipe.ai || {};
    const live = pipe.live_broadcast || {};

    const oBadge = document.getElementById("pipe-origin-badge");
    const oDetail = document.getElementById("pipe-origin-detail");
    if (origin.reachable) {
      oBadge.className = "status-pill tone-good";
      oBadge.textContent = "Online";
      const liveTxt = live.active ? `Live: ${live.title || "On air"}` : "No active live broadcast";
      oDetail.textContent = `${origin.video_count ?? 0} videos ready. ${liveTxt}.`;
    } else if (origin.configured) {
      oBadge.className = "status-pill tone-issue";
      oBadge.textContent = "Unreachable";
      oDetail.textContent = "Configured Origin server did not answer health check.";
    } else {
      oBadge.className = "status-pill tone-idle";
      oBadge.textContent = "Not linked";
      oDetail.textContent = "Set ORIGIN_SERVER_URL to check catalog and live status directly.";
    }

    const eBadge = document.getElementById("pipe-edge-badge");
    const eDetail = document.getElementById("pipe-edge-detail");
    if (edge.cache_total > 0) {
      const pct = edge.cache_hit_pct ?? 0;
      eBadge.className = `status-pill ${pct >= 70 ? "tone-good" : "tone-watch"}`;
      eBadge.textContent = `${pct}% cached`;
      eDetail.textContent = `${edge.cache_total} segment checks recorded.`;
    } else if (edge.reachable === true) {
      eBadge.className = "status-pill tone-good";
      eBadge.textContent = "Online";
      eDetail.textContent = "Edge proxy online; waiting for playback requests.";
    } else if (edge.reachable === false) {
      eBadge.className = "status-pill tone-issue";
      eBadge.textContent = "Unreachable";
      eDetail.textContent = edge.detail || "Edge server did not respond.";
    } else {
      eBadge.className = "status-pill tone-idle";
      eBadge.textContent = "Passive";
      eDetail.textContent = "Measures cache hits automatically as viewers play video.";
    }

    const vBadge = document.getElementById("pipe-viewers-badge");
    const vDetail = document.getElementById("pipe-viewers-detail");
    const conn = viewers.connected || 0;
    if (conn === 0) {
      vBadge.className = "status-pill tone-idle";
      vBadge.textContent = "0 connected";
      vDetail.textContent = "No active viewer screens right now.";
    } else {
      const issueN = (viewers.trouble || 0) + (viewers.watch || 0);
      vBadge.className = `status-pill ${viewers.trouble ? "tone-issue" : issueN ? "tone-watch" : "tone-good"}`;
      vBadge.textContent = `${conn} active`;
      vDetail.textContent = `${viewers.smooth || 0} smooth, ${viewers.watch || 0} watch, ${viewers.trouble || 0} trouble.`;
    }

    const aBadge = document.getElementById("pipe-ai-badge");
    const aDetail = document.getElementById("pipe-ai-detail");
    aBadge.className = `status-pill ${ai.model_loaded ? "tone-good" : "tone-watch"}`;
    aBadge.textContent = ai.model_loaded ? "ML active" : "Rule active";
    aDetail.textContent = `${ai.engine_name} (${ai.total_predictions || 0} checks run).`;
  }

  function renderDevices(data) {
    const active = data.devices || [];
    const recent = data.recent_devices || [];
    countActive.textContent = String(active.length);
    countRecent.textContent = String(recent.length);

    // Auto-switch to Recent tab on initial load if 0 active devices but recent exist
    if (state.tab === "active" && active.length === 0 && recent.length > 0 && !renderDevices._userSwitched) {
      // Keep active tab selected by default so user sees 0 live right away,
      // and offer a clear button in the empty box to view recent history!
    }

    const list = state.tab === "active" ? active : recent;
    const q = state.search.trim().toLowerCase();
    const filtered = list.filter((d) => {
      if (!q) return true;
      return (
        (d.device_label || "").toLowerCase().includes(q) ||
        (d.video_title || "").toLowerCase().includes(q) ||
        (d.status_label || "").toLowerCase().includes(q) ||
        (d.delivery_label || "").toLowerCase().includes(q)
      );
    });

    const container = document.getElementById("devices-list");
    if (filtered.length === 0) {
      if (state.tab === "active" && active.length === 0) {
        container.innerHTML = `
          <div class="empty-box">
            <p>No devices are watching right now.</p>
            ${
              recent.length > 0
                ? `<button type="button" class="ctrl-btn" id="btn-jump-recent" style="margin-top:0.75rem">View ${recent.length} recent ${recent.length === 1 ? "session" : "sessions"}</button>`
                : `<p style="margin-top:0.35rem">Start a video or live stream on the Viewer page to see live device health here.</p>`
            }
          </div>`;
        const jumpBtn = document.getElementById("btn-jump-recent");
        if (jumpBtn) {
          jumpBtn.addEventListener("click", () => setDevicesTab("recent", true));
        }
      } else {
        container.innerHTML = `<div class="empty-box">No sessions match "${esc(state.search)}".</div>`;
      }
      return;
    }

    container.innerHTML = filtered.map((d) => renderDeviceCard(d)).join("");

    container.querySelectorAll(".expand-btn").forEach((btn) => {
      btn.addEventListener("click", () => {
        const sid = btn.getAttribute("data-sid");
        if (state.expandedSessions.has(sid)) {
          state.expandedSessions.delete(sid);
        } else {
          state.expandedSessions.add(sid);
        }
        renderDevices(state.lastData);
      });
    });
  }

  function renderDeviceCard(d) {
    const expanded = state.expandedSessions.has(d.session_id);
    const bufferTxt =
      d.buffer_s !== null && d.buffer_s !== undefined
        ? `${d.buffer_s.toFixed(1)}s buffer ahead`
        : d.mode_label === "Live"
        ? "Real-time live stream"
        : "No buffer data";

    const extraSpeed =
      d.speed_label && d.speed_label !== "Not measured"
        ? `Speed: ${d.speed_label}`
        : `Bitrate: ${formatKbps(d.bitrate_kbps)}`;

    return `
      <article class="device-card">
        <div class="device-summary">
          <div class="device-identity">
            <div class="device-icon">${deviceSvg(d.device_type)}</div>
            <div style="min-width:0">
              <div class="device-name">${esc(d.device_label)}</div>
              <div class="device-sub">${esc(d.device_type)} · ${d.is_active ? "Active now" : formatRelativeTime(d.last_seen)}</div>
            </div>
          </div>

          <div class="device-watching">
            <div class="watch-title" title="${esc(d.video_title)}">${esc(d.video_title)}</div>
            <div class="watch-meta">${esc(d.mode_label)} · ${esc(d.resolution)} · ${esc(d.delivery_label)}</div>
          </div>

          <div>
            <span class="status-pill ${toneClass(d.status)}">${esc(d.status_label)}</span>
          </div>

          <div>
            <div class="device-metrics">${esc(bufferTxt)}</div>
            <div class="device-metrics-sub">${esc(extraSpeed)}</div>
          </div>

          <div>
            <button type="button" class="expand-btn" data-sid="${esc(d.session_id)}" aria-expanded="${expanded}">
              ${expanded ? "Hide details" : "Details"}
            </button>
          </div>
        </div>

        <div class="device-reason">${esc(d.explanation)}</div>

        <div class="device-details" ${expanded ? "" : "hidden"}>
          <div>
            <div class="detail-kv-label">Watch duration</div>
            <div class="detail-kv-val">${formatDuration(d.watch_duration_s)}</div>
          </div>
          <div>
            <div class="detail-kv-label">Playback pauses</div>
            <div class="detail-kv-val">${d.buffering_count}</div>
          </div>
          <div>
            <div class="detail-kv-label">Pause risk estimate</div>
            <div class="detail-kv-val">${d.risk_pct}%</div>
          </div>
          <div>
            <div class="detail-kv-label">Stream bitrate</div>
            <div class="detail-kv-val">${esc(d.bitrate_kbps ? formatKbps(d.bitrate_kbps) : "Unknown")}</div>
          </div>
          <div>
            <div class="detail-kv-label">Download speed</div>
            <div class="detail-kv-val">${esc(d.speed_label || "Not measured")}</div>
          </div>
          <div>
            <div class="detail-kv-label">Network (Loss / RTT / Jitter)</div>
            <div class="detail-kv-val">${esc(
              (d.packet_loss_pct !== null && d.packet_loss_pct !== undefined ? `${d.packet_loss_pct}%` : "—") +
              " / " +
              (d.rtt_ms !== null && d.rtt_ms !== undefined ? `${d.rtt_ms}ms` : "—") +
              " / " +
              (d.jitter_ms !== null && d.jitter_ms !== undefined ? `${d.jitter_ms}ms` : "—")
            )}</div>
          </div>
          <div>
            <div class="detail-kv-label">Jitter buffer / Latency</div>
            <div class="detail-kv-val">${esc(
              (d.jitter_buffer_delay_ms !== null && d.jitter_buffer_delay_ms !== undefined ? `${d.jitter_buffer_delay_ms}ms` : "—") +
              " / " +
              (d.playback_latency_ms !== null && d.playback_latency_ms !== undefined ? `${d.playback_latency_ms}ms` : "—")
            )}</div>
          </div>
          <div>
            <div class="detail-kv-label">Root cause</div>
            <div class="detail-kv-val">${esc(d.diagnosis_code || "healthy")}</div>
          </div>
          <div>
            <div class="detail-kv-label">Last update</div>
            <div class="detail-kv-val">${formatClock(d.last_seen)}</div>
          </div>
        </div>
      </article>
    `;
  }

  function renderContentBreakdown(items) {
    const container = document.getElementById("content-list");
    if (!items || items.length === 0) {
      container.innerHTML = `<div class="empty-box">No stream titles recorded in this view yet.</div>`;
      return;
    }

    container.innerHTML = items
      .map((item) => {
        const viewersText =
          item.active_viewers > 0
            ? `${item.active_viewers} watching now (${item.total_viewers} total)`
            : `${item.total_viewers} recorded ${item.total_viewers === 1 ? "session" : "sessions"}`;
        const bufText =
          item.avg_buffer_s !== null ? ` · Avg ${item.avg_buffer_s}s buffer` : "";
        return `
          <div class="content-row">
            <div>
              <div class="content-title">${esc(item.title)}</div>
              <div class="content-meta">${esc(item.mode_label)} · ${esc(viewersText)}${esc(bufText)}</div>
            </div>
            <div class="content-badges">
              ${item.active_viewers > 0 ? `<span class="status-pill tone-good">${item.active_viewers} live</span>` : ""}
              ${
                item.buffering_count > 0
                  ? `<span class="status-pill tone-watch">${item.buffering_count} ${item.buffering_count === 1 ? "pause" : "pauses"}</span>`
                  : `<span class="status-pill tone-idle">No pauses</span>`
              }
            </div>
          </div>
        `;
      })
      .join("");
  }

  function renderChart(data) {
    const mode = state.chartMode;
    const bufSeries = data.series?.buffer || [];
    const predSeries = data.series?.predictions || [];

    let points = [];
    let yLabel = "seconds";
    let thresholdVal = null;
    let thresholdText = "";
    let maxY = 10;

    if (mode === "buffer") {
      chartSubtitle.textContent = "Recent buffer ahead in seconds (below 2s increases pause risk)";
      points = bufSeries.map((pt) => ({ t: pt.t, val: pt.v, unit: "s" }));
      yLabel = "Buffer (s)";
      thresholdVal = 2.0;
      thresholdText = "2s warning level";
      maxY = Math.max(10, ...points.map((p) => p.val), 5);
    } else if (mode === "speed") {
      chartSubtitle.textContent = "Measured segment download speed in Mbps across recent checks";
      points = bufSeries.map((pt) => ({ t: pt.t, val: pt.speed_mbps || 0, unit: " Mbps" }));
      yLabel = "Speed (Mbps)";
      maxY = Math.max(5, ...points.map((p) => p.val));
    } else {
      chartSubtitle.textContent = "Estimated chance of playback pause (%) across recent AI checks";
      points = predSeries.map((pt) => ({ t: pt.t, val: pt.risk_pct, unit: "%" }));
      yLabel = "Risk (%)";
      thresholdVal = 45;
      thresholdText = "45% alert threshold";
      maxY = 100;
    }

    if (points.length < 2) {
      chartContainer.innerHTML = `<div class="empty-box">Need at least 2 telemetry readings to plot this trend.</div>`;
      chartReadout.textContent = "";
      return;
    }

    const W = 640;
    const H = 220;
    const padL = 46;
    const padR = 16;
    const padT = 18;
    const padB = 30;
    const plotW = W - padL - padR;
    const plotH = H - padT - padB;

    const xAt = (i) => padL + (i / (points.length - 1)) * plotW;
    const yAt = (v) => padT + plotH - (Math.min(maxY, Math.max(0, v)) / maxY) * plotH;

    const polyPoints = points.map((p, i) => `${xAt(i).toFixed(1)},${yAt(p.val).toFixed(1)}`).join(" ");
    const areaPath =
      `M ${xAt(0).toFixed(1)},${(padT + plotH).toFixed(1)} ` +
      points.map((p, i) => `L ${xAt(i).toFixed(1)},${yAt(p.val).toFixed(1)}`).join(" ") +
      ` L ${xAt(points.length - 1).toFixed(1)},${(padT + plotH).toFixed(1)} Z`;

    const gridTicks = [0, 0.5, 1].map((frac) => {
      const val = maxY * frac;
      const y = yAt(val);
      return `
        <line x1="${padL}" y1="${y.toFixed(1)}" x2="${W - padR}" y2="${y.toFixed(1)}" stroke="var(--border)" stroke-width="1" />
        <text x="${padL - 8}" y="${(y + 4).toFixed(1)}" text-anchor="end" fill="var(--muted)" font-size="11">${Math.round(val)}</text>
      `;
    }).join("");

    let thresholdSvg = "";
    if (thresholdVal !== null && thresholdVal <= maxY) {
      const ty = yAt(thresholdVal);
      thresholdSvg = `
        <line x1="${padL}" y1="${ty.toFixed(1)}" x2="${W - padR}" y2="${ty.toFixed(1)}" stroke="var(--watch-ink)" stroke-width="1.5" stroke-dasharray="5 4" />
        <text x="${W - padR - 4}" y="${(ty - 5).toFixed(1)}" text-anchor="end" fill="var(--watch-ink)" font-size="11" font-weight="600">${esc(thresholdText)}</text>
      `;
    }

    const firstTime = formatClock(points[0].t);
    const lastTime = formatClock(points[points.length - 1].t);

    const dots = points
      .map(
        (p, i) => `
          <circle class="chart-dot" data-idx="${i}" cx="${xAt(i).toFixed(1)}" cy="${yAt(p.val).toFixed(1)}" r="4"
                  fill="var(--accent)" fill-opacity="0" stroke="transparent" stroke-width="8" tabindex="0"
                  aria-label="${esc(formatClock(p.t))}: ${p.val}${p.unit}" />`
      )
      .join("");

    chartContainer.innerHTML = `
      <svg class="chart-svg" viewBox="0 0 ${W} ${H}" role="img" aria-label="${esc(yLabel)} over time">
        ${gridTicks}
        <path d="${areaPath}" fill="var(--accent)" fill-opacity="0.12" />
        <polyline fill="none" stroke="var(--accent)" stroke-width="2.5" stroke-linejoin="round" stroke-linecap="round" points="${polyPoints}" />
        ${thresholdSvg}
        <text x="${padL}" y="${H - 8}" fill="var(--muted)" font-size="11">${esc(firstTime)}</text>
        <text x="${W - padR}" y="${H - 8}" text-anchor="end" fill="var(--muted)" font-size="11">${esc(lastTime)}</text>
        ${dots}
      </svg>
    `;

    const latest = points[points.length - 1];
    chartReadout.textContent = `Latest reading at ${formatClock(latest.t)}: ${latest.val}${latest.unit}`;

    chartContainer.querySelectorAll(".chart-dot").forEach((dot) => {
      const showPoint = () => {
        const idx = Number(dot.getAttribute("data-idx"));
        const pt = points[idx];
        if (!pt) return;
        dot.setAttribute("fill-opacity", "1");
        chartReadout.textContent = `${formatClock(pt.t)} -> ${pt.val}${pt.unit}`;
      };
      const hidePoint = () => {
        dot.setAttribute("fill-opacity", "0");
      };
      dot.addEventListener("mouseenter", showPoint);
      dot.addEventListener("focus", showPoint);
      dot.addEventListener("mouseleave", hidePoint);
      dot.addEventListener("blur", hidePoint);
    });
  }

  function renderChecksTable(predictions) {
    const tbody = document.getElementById("checks-tbody");
    if (!predictions || predictions.length === 0) {
      tbody.innerHTML = `<tr><td colspan="6" class="empty-cell">No AI checks recorded yet. Play a video to see real-time predictions.</td></tr>`;
      return;
    }

    tbody.innerHTML = predictions
      .map((p) => {
        const isHigh = p.predicted_label === 1;
        const pct = Math.round((p.risk_score || 0) * 100);
        const engine =
          p.model_version === "live-monitor"
            ? "Live stream check"
            : p.model_version === "baseline"
            ? "2s buffer rule"
            : "Trained ML model";
        return `
          <tr>
            <td>${esc(formatClock(p.predicted_at))}</td>
            <td>${esc(p.device_label || "Web Browser")}</td>
            <td>${esc(p.video_title || "Stream")}</td>
            <td>${pct}%</td>
            <td>
              <span class="status-pill ${isHigh ? "tone-issue" : "tone-good"}">
                ${isHigh ? "May pause" : "Smooth"}
              </span>
            </td>
            <td>${esc(engine)}</td>
          </tr>
        `;
      })
      .join("");
  }

  // ── Event handlers ────────────────────────────────────────────────────────
  function setDevicesTab(nextTab, userTriggered) {
    if (userTriggered) renderDevices._userSwitched = true;
    state.tab = nextTab;
    tabActive.classList.toggle("active", nextTab === "active");
    tabActive.setAttribute("aria-selected", String(nextTab === "active"));
    tabRecent.classList.toggle("active", nextTab === "recent");
    tabRecent.setAttribute("aria-selected", String(nextTab === "recent"));
    if (state.lastData) renderDevices(state.lastData);
  }

  tabActive.addEventListener("click", () => setDevicesTab("active", true));
  tabRecent.addEventListener("click", () => setDevicesTab("recent", true));

  deviceSearch.addEventListener("input", () => {
    state.search = deviceSearch.value;
    if (state.lastData) renderDevices(state.lastData);
  });

  chartButtons.forEach((btn) => {
    btn.addEventListener("click", () => {
      const mode = btn.getAttribute("data-chart-mode");
      state.chartMode = mode;
      chartButtons.forEach((b) => b.classList.toggle("active", b === btn));
      if (state.lastData) renderChart(state.lastData);
    });
  });

  btnTestData.addEventListener("click", () => {
    state.includeSynthetic = !state.includeSynthetic;
    loadDashboard();
  });

  btnPausePoll.addEventListener("click", () => {
    state.pausedPolling = !state.pausedPolling;
    btnPausePoll.setAttribute("aria-pressed", String(state.pausedPolling));
    btnPausePoll.textContent = state.pausedPolling ? "Resume updates" : "Pause updates";
    syncStatus.textContent = state.pausedPolling ? "Updates paused" : "Resuming...";
    if (!state.pausedPolling) loadDashboard();
  });

  btnRefresh.addEventListener("click", async () => {
    btnRefresh.disabled = true;
    btnRefresh.textContent = "Refreshing...";
    await loadDashboard();
    btnRefresh.disabled = false;
    btnRefresh.textContent = "Refresh";
  });

  btnRetry.addEventListener("click", () => loadDashboard());

  // ── Boot ──────────────────────────────────────────────────────────────────
  loadDashboard();
  setInterval(() => {
    if (!state.pausedPolling) {
      loadDashboard();
    }
  }, POLL_INTERVAL_MS);
})();
