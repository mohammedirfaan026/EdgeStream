/**
 * dashboard.js — EdgeStream AI Monitoring 2.0 NOC Console controller.
 *
 * Connects via SSE /v2/stream (with automatic /v2/overview polling fallback),
 * renders all 10 required NOC panels, 10 SVG time-series charts with p50/p95/p99
 * & explicit missing-data gaps (`null` never plotted as 0), and interactive
 * Incident -> Viewer Session Timeline drill-down.
 */

(function () {
  "use strict";

  const ssePill = document.getElementById("sse-pill");
  const lastUpdatedEl = document.getElementById("last-updated");
  const windowSelect = document.getElementById("window-select");
  const btnRefresh = document.getElementById("btn-refresh");
  const btnReconcile = document.getElementById("btn-reconcile");
  const drawer = document.getElementById("drilldown-drawer");
  const drawerClose = document.getElementById("drawer-close");

  let currentOverview = null;
  let sseSource = null;
  let pollTimer = null;

  function esc(val) {
    return String(val ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  function fmt(val, unit = "", decimals = 1) {
    if (val === null || val === undefined || Number.isNaN(Number(val))) return "N/A";
    const num = Number(val);
    const rounded = decimals === 0 ? Math.round(num) : Number(num.toFixed(decimals));
    return unit ? `${rounded} ${unit}` : String(rounded);
  }

  function fmtTime(iso) {
    if (!iso) return "—";
    try {
      const normalized = iso.includes("T") ? iso : iso.replace(" ", "T") + "Z";
      const d = new Date(normalized);
      if (Number.isNaN(d.getTime())) return String(iso);
      return d.toLocaleTimeString([], { hour12: false });
    } catch (_) {
      return String(iso);
    }
  }

  function diagPillClass(code) {
    if (!code || code === "healthy" || code === "smooth") return "pill-good";
    if (["paused", "starting", "idle"].includes(code)) return "pill-idle";
    if (["network_packet_loss", "disconnection", "mediamtx", "origin", "infrastructure", "encoder", "decoder"].includes(code)) {
      return "pill-issue";
    }
    return "pill-watch";
  }

  // Build SVG polyline breaking on null values (so missing browser metrics NEVER drop to 0)
  function renderSvgSeries(points, accessor, title, unit, statsObj, color = "#38bdf8", provenance = "v2") {
    const clean = (points || []).map((p) => {
      const raw = typeof accessor === "function" ? accessor(p) : p?.[accessor];
      return {
        t: p?.recorded_at || p?.ts || "",
        v: raw === null || raw === undefined || Number.isNaN(Number(raw)) ? null : Number(raw),
      };
    });
    const nonNull = clean.filter((x) => x.v !== null);
    const W = 280;
    const H = 82;
    const PAD = 6;

    let pathsHtml = "";
    if (nonNull.length >= 1) {
      const vals = nonNull.map((x) => x.v);
      const minV = Math.min(...vals);
      const maxV = Math.max(...vals);
      const span = Math.max(1e-6, maxV - minV);
      const xStep = clean.length > 1 ? (W - PAD * 2) / (clean.length - 1) : 0;

      let curSegment = [];
      const flushSeg = () => {
        if (curSegment.length === 1) {
          pathsHtml += `<circle cx="${curSegment[0][0].toFixed(1)}" cy="${curSegment[0][1].toFixed(1)}" r="2.3" fill="${color}" />`;
        } else if (curSegment.length > 1) {
          const ptsStr = curSegment.map((pt) => `${pt[0].toFixed(1)},${pt[1].toFixed(1)}`).join(" ");
          pathsHtml += `<polyline fill="none" stroke="${color}" stroke-width="1.8" points="${ptsStr}" />`;
        }
        curSegment = [];
      };

      clean.forEach((pt, idx) => {
        if (pt.v === null) {
          flushSeg();
          return;
        }
        const x = PAD + idx * xStep;
        const normY = (pt.v - minV) / span;
        const y = H - PAD - normY * (H - PAD * 2);
        curSegment.push([x, y]);
      });
      flushSeg();
    } else {
      pathsHtml = `<text x="50%" y="52%" text-anchor="middle" fill="#64748b" font-size="11">No data (${nonNull.length}/${clean.length} intervals)</text>`;
    }

    const latestVal = nonNull.length ? nonNull[nonNull.length - 1].v : null;
    const p50 = statsObj?.p50;
    const p95 = statsObj?.p95;
    const p99 = statsObj?.p99;
    const tFirst = clean.length ? fmtTime(clean[0].t) : "—";
    const tLast = clean.length ? fmtTime(clean[clean.length - 1].t) : "—";

    return `
      <div class="chart-card" title="Provenance: ${esc(provenance)}">
        <div class="chart-head">
          <span class="chart-title">${esc(title)} <span class="muted-text">(${esc(unit)})</span></span>
          <span class="chart-stats">${latestVal !== null ? fmt(latestVal, unit, 1) : "N/A"}</span>
        </div>
        <svg class="chart-svg" viewBox="0 0 ${W} ${H}" preserveAspectRatio="none">
          <line x1="0" y1="${H - 1}" x2="${W}" y2="${H - 1}" stroke="#1f2c42" stroke-width="1" />
          ${pathsHtml}
        </svg>
        <div class="chart-foot mono">
          <span>p50:${fmt(p50, "", 1)} p95:${fmt(p95, "", 1)} p99:${fmt(p99, "", 1)}</span>
          <span>${esc(tFirst)}→${esc(tLast)}</span>
        </div>
      </div>
    `;
  }

  function computeLocalPercentiles(vals) {
    const arr = vals.filter((x) => x !== null && x !== undefined && !Number.isNaN(Number(x))).map(Number).sort((a, b) => a - b);
    if (!arr.length) return { p50: null, p95: null, p99: null };
    const at = (p) => {
      if (arr.length === 1) return arr[0];
      const idx = (p / 100) * (arr.length - 1);
      const lo = Math.floor(idx);
      const hi = Math.ceil(idx);
      return arr[lo] + (arr[hi] - arr[lo]) * (idx - lo);
    };
    return { p50: at(50), p95: at(95), p99: at(99) };
  }

  // ── Render Sections ──────────────────────────────────────────────────────────

  function renderOverview(data) {
    const broadcasters = data.broadcasters || [];
    const devices = data.devices || [];
    const pctV = data.percentiles?.viewer || {};
    const sys = data.system_health?.pipeline || {};
    const v1 = data.v1_summary || {};
    const activeInc = data.active_incidents_count || 0;

    document.getElementById("kpi-broadcasters").textContent = broadcasters.length;
    document.getElementById("kpi-broadcaster-sub").textContent =
      broadcasters.length
        ? `${broadcasters[0].capture_resolution || "—"} · ${broadcasters[0].ice_path || "WebRTC"}`
        : "No active WHIP stream";

    document.getElementById("kpi-viewers").textContent = devices.length;
    document.getElementById("kpi-viewers-sub").textContent =
      `${v1.smooth || 0} smooth · ${v1.watch || 0} watch · ${v1.issue || 0} issue`;

    const incEl = document.getElementById("kpi-incidents");
    incEl.textContent = activeInc;
    incEl.style.color = activeInc > 0 ? "var(--issue)" : "var(--good)";

    const lossP = pctV.packet_loss_pct || {};
    document.getElementById("kpi-loss-p95").textContent = fmt(lossP.p95, "%", 2);
    document.getElementById("kpi-loss-sub").textContent = `p50: ${fmt(lossP.p50, "%", 2)} · p99: ${fmt(lossP.p99, "%", 2)}`;

    const rttP = pctV.rtt_ms || {};
    const jitP = pctV.jitter_ms || {};
    document.getElementById("kpi-rtt-p95").textContent = fmt(rttP.p95, "ms", 1);
    document.getElementById("kpi-rtt-sub").textContent = `Jitter p95: ${fmt(jitP.p95, "ms", 1)}`;

    document.getElementById("kpi-eps").textContent = `${fmt(sys.events_per_sec ?? 0, "", 1)}/s`;
    document.getElementById("kpi-eps-sub").textContent =
      `Queue: ${sys.queue_depth ?? 0} / ${sys.queue_capacity ?? 4096} · Drop: ${sys.dropped_events ?? 0}`;

    const aiSum = data.ai_summary || {};
    const banner = document.getElementById("ai-banner");
    const statusTone = aiSum.status === "issue" || activeInc > 0 ? "tone-issue" : (aiSum.status === "watch" ? "tone-watch" : "tone-good");
    banner.className = `ai-banner ${statusTone}`;
    document.getElementById("ai-banner-title").textContent = aiSum.headline || (activeInc > 0 ? `${activeInc} Active Incident(s)` : "All Systems Healthy");
    document.getElementById("ai-banner-detail").textContent = aiSum.detail || "Cross-layer telemetry nominal.";

    const modes = v1.modes || {};
    const modeContainer = document.getElementById("mode-breakdown");
    modeContainer.innerHTML = Object.entries(modes)
      .filter(([, count]) => count > 0)
      .map(([k, count]) => `<span class="pill pill-idle">${esc(k)}: ${count}</span>`)
      .join("");
  }

  function renderBroadcasters(data) {
    const el = document.getElementById("broadcasters-container");
    const list = data.broadcasters || [];
    if (!list.length) {
      el.innerHTML = '<div class="empty-state">No active live broadcaster session detected.</div>';
      return;
    }
    el.innerHTML = list.map((b) => `
      <div class="card-item">
        <div class="card-title-row">
          <button class="session-link mono" data-sid="${esc(b.session_id)}">${esc(b.session_id.slice(0, 14))}…</button>
          <span class="pill ${b.connection_state === 'connected' ? 'pill-good' : 'pill-watch'}">${esc(b.connection_state || 'active')}</span>
        </div>
        <div class="kv-grid">
          <div class="kv-row"><span>Title</span><strong>${esc(b.title || "Live")}</strong></div>
          <div class="kv-row"><span>Capture</span><strong>${esc(b.capture_resolution || "N/A")} @ ${fmt(b.capture_fps, "fps", 1)}</strong></div>
          <div class="kv-row"><span>Outbound BR</span><strong>${fmt(b.latest_outgoing_kbps ?? b.latest_bitrate_kbps, "kbps", 0)}</strong></div>
          <div class="kv-row"><span>RTT / Loss</span><strong>${fmt(b.latest_rtt_ms, "ms", 0)} / ${fmt(b.latest_packet_loss_pct, "%", 2)}</strong></div>
          <div class="kv-row"><span>Enc Delay</span><strong>${fmt(b.latest_encoding_delay_ms, "ms", 1)}</strong></div>
          <div class="kv-row"><span>Quality Limit</span><strong>${esc(b.latest_quality_limitation || "none")}</strong></div>
          <div class="kv-row"><span>ICE Path</span><strong>${esc(b.ice_path || b.ice_candidate_type || "N/A")}</strong></div>
          <div class="kv-row"><span>Conn / ICE Restarts</span><strong>${fmt(b.conn_estab_ms, "ms", 0)} / ${b.ice_restarts ?? 0}</strong></div>
        </div>
      </div>
    `).join("");
  }

  function renderViewers(data) {
    const tbody = document.getElementById("viewers-tbody");
    const devices = data.devices || [];
    const latestV2BySid = {};
    for (const s of data.viewer_series || []) {
      latestV2BySid[s.session_id] = s;
    }

    if (!devices.length) {
      tbody.innerHTML = '<tr><td colspan="10" class="empty-cell">No active viewer sessions.</td></tr>';
      return;
    }

    tbody.innerHTML = devices.map((d) => {
      const v2 = latestV2BySid[d.session_id] || {};
      const diag = d.diagnosis_code || v2.diagnosis_code || d.status_label || "healthy";
      const fpsVal = v2.fps ?? null;
      const lossVal = v2.packet_loss_pct ?? d.packet_loss_pct;
      const rttVal = v2.rtt_ms ?? d.rtt_ms;
      const jitVal = v2.jitter_ms ?? d.jitter_ms;
      const drops = v2.dropped_frames_delta ?? d.dropped_frames;
      const freezes = v2.freeze_count_delta ?? 0;
      const br = v2.bitrate_kbps ?? d.bitrate_kbps;
      return `
        <tr>
          <td>
            <button class="session-link mono" data-sid="${esc(d.session_id)}">${esc(d.session_id.slice(0, 12))}…</button>
            <div class="muted-text">${esc(d.device_type || "")} · ${esc(d.browser || "")}</div>
          </td>
          <td>${esc(d.video_title || d.video_id || "—")}<div class="muted-text">${esc(d.stream_mode || "—")}</div></td>
          <td>${esc(d.delivery_method || v2.transport || "—")}<div class="muted-text">${esc(d.ice_path || v2.ice_candidate_type || "N/A")}</div></td>
          <td class="mono">${esc(d.resolution || v2.resolution || "N/A")} / ${fmt(fpsVal, "fps", 0)}</td>
          <td class="mono">${fmt(br, "kbps", 0)}</td>
          <td class="mono">${fmt(lossVal, "%", 2)}</td>
          <td class="mono">${fmt(rttVal, "ms", 0)} / ${fmt(jitVal, "ms", 1)}</td>
          <td class="mono">${drops !== null && drops !== undefined ? drops : "N/A"} / ${freezes ?? "N/A"}</td>
          <td><span class="pill ${diagPillClass(diag)}">${esc(diag)}</span></td>
          <td class="mono">${d.risk_pct !== null && d.risk_pct !== undefined ? d.risk_pct + "%" : fmt((v2.risk_score || 0) * 100, "%", 0)}</td>
        </tr>
      `;
    }).join("");
  }

  function renderIceAndEdgeInfra(data) {
    const dist = data.ice_intelligence?.path_distribution || {};
    const total = Math.max(1, Object.values(dist).reduce((a, b) => a + b, 0));
    const labels = [
      ["direct", "Direct Host"],
      ["stun", "STUN Peer"],
      ["turn_relay", "TURN Relay"],
      ["hls", "Live HLS"],
      ["unknown", "Unknown"],
    ];
    document.getElementById("ice-distribution").innerHTML = labels.map(([k, lbl]) => {
      const cnt = dist[k] || 0;
      const pct = Math.round((cnt / total) * 100);
      return `
        <div class="ice-bar-row">
          <span>${lbl}</span>
          <div class="bar-track"><div class="bar-fill" style="width:${pct}%"></div></div>
          <span class="mono">${cnt} (${pct}%)</span>
        </div>
      `;
    }).join("");

    const pv = data.percentiles?.viewer || {};
    document.getElementById("ice-percentiles").innerHTML = [
      ["RTT p50 / p95", `${fmt(pv.rtt_ms?.p50, "ms", 0)} / ${fmt(pv.rtt_ms?.p95, "ms", 0)}`],
      ["Jitter p95", fmt(pv.jitter_ms?.p95, "ms", 1)],
      ["JB Delay p95", fmt(pv.jitter_buffer_delay_ms?.p95, "ms", 1)],
      ["Loss p95 / p99", `${fmt(pv.packet_loss_pct?.p95, "%", 2)} / ${fmt(pv.packet_loss_pct?.p99, "%", 2)}`],
    ].map(([k, v]) => `<div class="mini-stat"><div class="label">${k}</div><div class="val mono">${v}</div></div>`).join("");

    const infra = data.infrastructure || {};
    const mtx = infra.mediamtx?.latest;
    const turn = infra.coturn?.latest;
    const ngx = infra.nginx?.latest;

    document.getElementById("edge-infra-cards").innerHTML = `
      <div class="card-item">
        <div class="card-title-row">
          <strong>MediaMTX SFU</strong>
          <span class="pill ${mtx ? (mtx.reachable ? 'pill-good' : 'pill-issue') : 'pill-idle'}">${mtx ? (mtx.reachable ? 'Reachable' : 'Unreachable') : 'Not polled'}</span>
        </div>
        <div class="kv-grid">
          <div class="kv-row"><span>Paths / Pubs</span><strong>${mtx ? `${mtx.active_paths} / ${mtx.publishers}` : 'N/A'}</strong></div>
          <div class="kv-row"><span>WebRTC Sess</span><strong>${mtx ? mtx.webrtc_sessions : 'N/A'}</strong></div>
          <div class="kv-row"><span>RTP Lost Δ</span><strong>${mtx ? fmt(mtx.rtp_lost_delta, "", 0) : 'N/A'}</strong></div>
          <div class="kv-row"><span>Discards / Err</span><strong>${mtx ? `${fmt(mtx.discarded_frames_delta, "", 0)} / ${mtx.media_errors_delta ?? 0}` : 'N/A'}</strong></div>
        </div>
      </div>
      <div class="card-item">
        <div class="card-title-row">
          <strong>Coturn STUN/TURN</strong>
          <span class="pill ${turn ? (turn.reachable ? 'pill-good' : 'pill-issue') : 'pill-idle'}">${turn ? (turn.reachable ? 'UP' : 'DOWN') : 'Not polled'}</span>
        </div>
        <div class="kv-grid">
          <div class="kv-row"><span>STUN RTT</span><strong>${turn ? fmt(turn.stun_rtt_ms, "ms", 1) : 'N/A'}</strong></div>
          <div class="kv-row"><span>Allocations / Relays</span><strong>${turn ? `${turn.active_allocations} / ${turn.active_relays}` : 'N/A'}</strong></div>
          <div class="kv-row"><span>Auth Fail Δ</span><strong>${turn ? turn.auth_failures_delta : 'N/A'}</strong></div>
          <div class="kv-row"><span>Relay Bytes Δ</span><strong>${turn ? fmt(turn.relay_bytes_delta, "B", 0) : 'N/A'}</strong></div>
        </div>
      </div>
      <div class="card-item">
        <div class="card-title-row">
          <strong>Nginx Edge Proxy</strong>
          <span class="pill ${ngx ? (ngx.status_5xx > 0 || ngx.upstream_errors > 0 ? 'pill-issue' : 'pill-good') : 'pill-idle'}">${ngx ? `${ngx.request_count} req` : 'No logs'}</span>
        </div>
        <div class="kv-grid">
          <div class="kv-row"><span>p50 / p95</span><strong>${ngx ? `${fmt(ngx.p50_ms, "ms", 1)} / ${fmt(ngx.p95_ms, "ms", 1)}` : 'N/A'}</strong></div>
          <div class="kv-row"><span>p99 / Up p95</span><strong>${ngx ? `${fmt(ngx.p99_ms, "ms", 1)} / ${fmt(ngx.upstream_p95_ms, "ms", 1)}` : 'N/A'}</strong></div>
          <div class="kv-row"><span>2xx / 4xx</span><strong>${ngx ? `${ngx.status_2xx} / ${ngx.status_4xx}` : 'N/A'}</strong></div>
          <div class="kv-row"><span>5xx / Up Err</span><strong>${ngx ? `${ngx.status_5xx} / ${ngx.upstream_errors}` : 'N/A'}</strong></div>
        </div>
      </div>
    `;
  }

  function renderHosts(data) {
    const el = document.getElementById("hosts-container");
    const hosts = Object.values(data.infrastructure?.hosts || {});
    if (!hosts.length) {
      el.innerHTML = '<div class="empty-state">Awaiting host resource metrics…</div>';
      return;
    }
    el.innerHTML = hosts.map((h) => {
      const containers = (h.docker_containers || []).map((c) =>
        `<span class="pill ${c.state === 'running' ? 'pill-good' : 'pill-issue'}">${esc(c.name)}: ${esc(c.state)}</span>`
      ).join(" ");
      return `
        <div class="card-item">
          <div class="card-title-row">
            <strong>${esc(h.host_id)} <span class="muted-text">(${esc(h.role)})</span></strong>
            <span class="pill pill-idle">${esc(h.os_name || "OS")}</span>
          </div>
          <div class="kv-grid">
            <div class="kv-row"><span>CPU / RAM</span><strong>${fmt(h.cpu_pct, "%", 1)} / ${fmt(h.ram_pct, "%", 1)}</strong></div>
            <div class="kv-row"><span>RAM Used</span><strong>${fmt(h.ram_used_mb, "MB", 0)} / ${fmt(h.ram_total_mb, "MB", 0)}</strong></div>
            <div class="kv-row"><span>Disk Used</span><strong>${fmt(h.disk_used_pct, "%", 1)}</strong></div>
            <div class="kv-row"><span>Net RX / TX</span><strong>${fmt(h.net_rx_kbps, "kbps", 0)} / ${fmt(h.net_tx_kbps, "kbps", 0)}</strong></div>
            <div class="kv-row"><span>NIC Err / Drop</span><strong>${h.net_err_delta ?? "N/A"} / ${h.net_drop_delta ?? "N/A"}</strong></div>
            <div class="kv-row"><span>Uptime</span><strong>${h.uptime_s ? Math.round(h.uptime_s / 60) + " min" : "N/A"}</strong></div>
          </div>
          ${containers ? `<div style="margin-top:0.5rem;display:flex;gap:0.35rem;flex-wrap:wrap">${containers}</div>` : ""}
        </div>
      `;
    }).join("");
  }

  function renderIncidents(data) {
    const diagEl = document.getElementById("diagnostics-live");
    const snap = data.diagnostics || {};
    const anomalies = snap.anomalies || [];
    diagEl.innerHTML = anomalies.length
      ? anomalies.slice(0, 8).map((a) => `<span class="pill ${a.severity === 'critical' ? 'pill-issue' : 'pill-watch'}">${esc(a.code)}: ${esc(a.message)}</span>`).join("")
      : '<span class="pill pill-good">0 live statistical anomalies in sliding windows</span>';

    const el = document.getElementById("incidents-container");
    const list = data.incidents || [];
    if (!list.length) {
      el.innerHTML = '<div class="empty-state">No incidents recorded.</div>';
      return;
    }

    el.innerHTML = list.map((inc) => {
      const sidsHtml = (inc.affected_sessions || []).map((sid) =>
        `<button class="session-link mono" data-sid="${esc(sid)}">${esc(sid.slice(0, 12))}…</button>`
      ).join(", ");
      const evList = (inc.evidence || []).slice(0, 4).map((e) =>
        `<li>${esc(typeof e === "string" ? e : JSON.stringify(e))}</li>`
      ).join("");
      const actions = inc.status !== "resolved"
        ? `
          <button class="btn btn-xs btn-inc-action" data-id="${esc(inc.incident_id)}" data-status="investigating">Investigate</button>
          <button class="btn btn-xs btn-inc-action" data-id="${esc(inc.incident_id)}" data-status="resolved">Resolve</button>
        `
        : "";
      return `
        <div class="incident-card sev-${esc(inc.severity)} status-${esc(inc.status)}">
          <div class="incident-top">
            <div>
              <strong>[${esc(inc.severity).toUpperCase()}] ${esc(inc.component)} — Root Cause: ${esc(inc.probable_root_cause)}</strong>
              <div class="muted-text mono">${esc(inc.incident_id)} · First: ${fmtTime(inc.first_seen_at)} · Last: ${fmtTime(inc.last_seen_at)}${inc.recovered_at ? ` · Recovered: ${fmtTime(inc.recovered_at)}` : ""}</div>
            </div>
            <div style="display:flex;gap:0.4rem;align-items:center">
              <span class="pill ${inc.status === 'resolved' ? 'pill-good' : (inc.severity === 'critical' ? 'pill-issue' : 'pill-watch')}">${esc(inc.status)}</span>
              <span class="pill pill-idle">Conf: ${Math.round((inc.confidence || 0) * 100)}%</span>
              ${actions}
            </div>
          </div>
          ${evList ? `<ul class="evidence-list">${evList}</ul>` : ""}
          <div><strong>Action:</strong> ${esc(inc.recommended_action || "—")} <span class="pill ${inc.auto_remediation_safe ? 'pill-good' : 'pill-idle'}">${inc.auto_remediation_safe ? "Auto-remediation safe" : "Manual review"}</span></div>
          <div class="incident-meta muted-text">
            <span>Affected: ${sidsHtml || "fleet/infra"}</span>
            <span>· Alternatives: ${esc((inc.alternative_causes || []).slice(0, 2).map((a) => typeof a === "string" ? a : a.cause).join("; ") || "—")}</span>
          </div>
        </div>
      `;
    }).join("");
  }

  function renderCharts(data) {
    const vs = data.viewer_series || [];
    const bs = data.broadcaster_series || [];
    const mediaSeries = vs.length ? vs : bs;
    const hostSeriesMap = data.infrastructure?.host_series || {};
    const firstHostId = Object.keys(hostSeriesMap)[0];
    const hs = firstHostId ? hostSeriesMap[firstHostId] : [];
    const pv = data.percentiles?.viewer || {};

    const hostCpuPct = computeLocalPercentiles(hs.map((x) => x.cpu_pct));
    const hostNetPct = computeLocalPercentiles(hs.map((x) => x.net_tx_kbps));

    const charts = [
      renderSvgSeries(mediaSeries, (p) => p.bitrate_kbps ?? p.outgoing_bitrate_kbps, "1. Media Bitrate", "kbps", pv.bitrate_kbps, "#38bdf8", "WebRTC/HLS getStats"),
      renderSvgSeries(vs, "packet_loss_pct", "2. Packet Loss (Interval Delta)", "%", pv.packet_loss_pct, "#f87171", "inbound-rtp delta"),
      renderSvgSeries(vs, "rtt_ms", "3. Round-Trip Time (RTT)", "ms", pv.rtt_ms, "#fbbf24", "ICE candidate-pair"),
      renderSvgSeries(vs, "jitter_ms", "4. RTP Inter-Arrival Jitter", "ms", pv.jitter_ms, "#c084fc", "inbound-rtp"),
      renderSvgSeries(vs, "jitter_buffer_delay_ms", "5. Jitter Buffer Delay", "ms", pv.jitter_buffer_delay_ms, "#34d399", "emittedCount delta"),
      renderSvgSeries(mediaSeries, "fps", "6. Video Frame Rate", "fps", pv.fps, "#60a5fa", "decoded/encoded"),
      renderSvgSeries(vs, "dropped_frames_delta", "7. Dropped Frames (Delta)", "frames", pv.dropped_frames_delta, "#fb7185", "viewer decoder"),
      renderSvgSeries(hs, "cpu_pct", `8. Host CPU % (${firstHostId || "local"})`, "%", hostCpuPct, "#f59e0b", "host_collector"),
      renderSvgSeries(hs, "net_tx_kbps", `9. Host Net TX (${firstHostId || "local"})`, "kbps", hostNetPct, "#2dd4bf", "host NIC delta"),
      renderSvgSeries(vs, (p) => (p.freeze_duration_ms ?? p.buffering_duration_ms), "10. Freeze / Buffering Stall", "ms", pv.freeze_duration_ms, "#ef4444", "HTMLVideo + WebRTC"),
    ];
    document.getElementById("charts-grid").innerHTML = charts.join("");
  }

  function renderGovernance(data) {
    const gov = data.governance || {};
    const tasks = gov.tasks || {};
    document.getElementById("governance-cards").innerHTML = Object.entries(tasks).map(([name, t]) => `
      <div class="card-item">
        <div class="card-title-row">
          <strong>${esc(name)}</strong>
          <span class="pill ${t.calibrated ? 'pill-good' : 'pill-watch'}">${t.calibrated ? "Calibrated" : "Uncalibrated"}</span>
        </div>
        <div class="muted-text" style="margin-bottom:0.4rem">Model: <span class="mono">${esc(t.model_version)}</span> · ${esc(t.calibration_note || "")}</div>
        <div class="kv-grid">
          <div class="kv-row"><span>Predictions / Eval</span><strong>${t.total_predictions ?? 0} / ${t.evaluated_outcomes ?? 0}</strong></div>
          <div class="kv-row"><span>Precision / Recall</span><strong>${fmt(t.precision, "", 3)} / ${fmt(t.recall, "", 3)}</strong></div>
          <div class="kv-row"><span>F1 / PR-AUC</span><strong>${fmt(t.f1, "", 3)} / ${fmt(t.pr_auc, "", 3)}</strong></div>
          <div class="kv-row"><span>FPR / FNR</span><strong>${fmt(t.fpr, "", 3)} / ${fmt(t.fnr, "", 3)}</strong></div>
          <div class="kv-row"><span>ECE</span><strong>${fmt(t.ece, "", 4)}</strong></div>
          <div class="kv-row"><span>Latency avg</span><strong>${fmt(t.avg_latency_ms, "ms", 2)}</strong></div>
        </div>
      </div>
    `).join("");

    const drift = gov.feature_drift || {};
    document.getElementById("drift-grid").innerHTML = Object.entries(drift).map(([feat, info]) => {
      if (typeof info !== "object" || info === null) return "";
      const z = info.z_shift ?? info;
      return `<div class="mini-stat"><div class="label">${esc(feat)}</div><div class="val mono">${info.z_shift !== undefined ? `z=${fmt(info.z_shift, "", 2)} (${info.drifted ? "DRIFT" : "OK"})` : fmt(z, "", 3)}</div></div>`;
    }).join("");

    const audit = gov.recent_audit || [];
    const tbody = document.getElementById("audit-tbody");
    tbody.innerHTML = audit.length
      ? audit.slice(0, 15).map((r) => `
        <tr>
          <td class="mono">${fmtTime(r.predicted_at)}</td>
          <td class="mono">${esc((r.session_id || "").slice(0, 10))}…</td>
          <td>${esc(r.task)}</td>
          <td class="mono">${esc(r.model_version)}</td>
          <td class="mono">${fmt(r.risk_score, "", 3)}</td>
          <td>${r.calibrated ? "Yes" : "No"}</td>
          <td class="mono">${r.predicted_label ?? "N/A"}</td>
          <td class="mono">${r.actual_label ?? "pending"}</td>
          <td>${esc(r.diagnosed_cause || "—")}</td>
          <td class="mono">${fmt(r.latency_ms, "ms", 2)}</td>
        </tr>
      `).join("")
      : '<tr><td colspan="10" class="empty-cell">No auditable prediction outcomes yet.</td></tr>';
  }

  function renderSystemHealth(data) {
    const sh = data.system_health || {};
    const p = sh.pipeline || {};
    const lat = sh.latencies || p.latencies || {};
    const ing = lat.ingestion_ms || {};
    const db = lat.db_write_ms || {};
    const predLive = lat.prediction_ms?.live_webrtc_risk || {};
    const cards = [
      ["Events/sec", fmt(p.events_per_sec, "/s", 2)],
      ["Queue Depth / Cap", `${p.queue_depth ?? 0} / ${p.queue_capacity ?? 4096}`],
      ["Max Queue Depth", p.max_queue_depth ?? 0],
      ["Accepted / Flushed", `${p.accepted_events ?? 0} / ${p.flushed_events ?? 0}`],
      ["Dedup Skipped / Drop", `${p.duplicates_skipped ?? 0} / ${p.dropped_events ?? 0}`],
      ["Ingest p50 / p95 / p99", `${fmt(ing.p50, "ms", 2)} / ${fmt(ing.p95, "ms", 2)} / ${fmt(ing.p99, "ms", 2)}`],
      ["DB Write p50 / p95", `${fmt(db.p50, "ms", 2)} / ${fmt(db.p95, "ms", 2)}`],
      ["Pred Latency p95", fmt(predLive.p95, "ms", 2)],
      ["Rate Limit Rejects", sh.rate_limiter?.rejected_count ?? 0],
      ["Retention Policy", `${sh.retention_days ?? 7} days`],
    ];
    document.getElementById("system-health-grid").innerHTML = cards
      .map(([l, v]) => `<div class="mini-stat"><div class="label">${l}</div><div class="val mono">${v}</div></div>`)
      .join("");
  }

  async function refreshTraces() {
    try {
      const res = await fetch("/v2/traces?limit=12");
      if (!res.ok) return;
      const data = await res.json();
      const tbody = document.getElementById("traces-tbody");
      const list = data.traces || [];
      tbody.innerHTML = list.length
        ? list.map((t) => `
          <tr>
            <td class="mono">${fmtTime(t.started_at)}</td>
            <td class="mono">${esc((t.trace_id || "").slice(0, 12))}…</td>
            <td class="mono">${esc(t.operation)}</td>
            <td><span class="pill ${t.status === 'OK' ? 'pill-good' : 'pill-issue'}">${esc(t.status)}</span></td>
            <td class="mono">${fmt(t.duration_ms, "ms", 2)}</td>
          </tr>
        `).join("")
        : '<tr><td colspan="5" class="empty-cell">No traces captured yet.</td></tr>';
    } catch (_) {}
  }

  function renderAll(data) {
    currentOverview = data;
    lastUpdatedEl.textContent = `Updated ${fmtTime(data.generated_at)}`;
    renderOverview(data);
    renderBroadcasters(data);
    renderViewers(data);
    renderIceAndEdgeInfra(data);
    renderHosts(data);
    renderIncidents(data);
    renderCharts(data);
    renderGovernance(data);
    renderSystemHealth(data);
  }

  // ── Session Drill-Down ───────────────────────────────────────────────────────

  async function openSessionDrilldown(sessionId) {
    drawer.hidden = false;
    document.getElementById("drawer-title").textContent = `Session ${sessionId}`;
    document.getElementById("drawer-subtitle").textContent = "Loading session timeline & linked incidents…";
    try {
      const res = await fetch(`/v2/sessions/${encodeURIComponent(sessionId)}/timeline`);
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      const tl = await res.json();
      const samples = tl.samples || [];
      const pct = tl.percentiles || {};
      const pred = tl.latest_prediction;
      document.getElementById("drawer-subtitle").textContent =
        `Role: ${tl.role} · Samples: ${samples.length} · Freeze Risk: ${pred ? Math.round(pred.risk_score * 100) + "% (uncalibrated)" : "N/A"}`;

      document.getElementById("drawer-summary").innerHTML = [
        ["Bitrate p50 / p95", `${fmt(pct.bitrate_kbps?.p50, "kbps", 0)} / ${fmt(pct.bitrate_kbps?.p95, "kbps", 0)}`],
        ["Loss p95", fmt(pct.packet_loss_pct?.p95, "%", 2)],
        ["RTT p95", fmt(pct.rtt_ms?.p95, "ms", 1)],
        ["JB Delay p95", fmt(pct.jitter_buffer_delay_ms?.p95, "ms", 1)],
        ["FPS p50", fmt(pct.fps?.p50, "fps", 1)],
      ].map(([k, v]) => `<div class="mini-stat"><div class="label">${k}</div><div class="val mono">${v}</div></div>`).join("");

      const linked = tl.incidents || [];
      document.getElementById("drawer-incidents").innerHTML = linked.length
        ? `<h3>Linked Incidents (${linked.length})</h3>` + linked.map((i) =>
            `<div class="incident-card"><strong class="mono">${esc(i.incident_id)}</strong> (${esc(i.status)}): ${esc(i.probable_root_cause)} — ${esc(i.recommended_action)}</div>`
          ).join("")
        : '<h3>Linked Incidents</h3><p class="muted-text">No incidents linked directly to this session.</p>';

      document.getElementById("drawer-charts").innerHTML = [
        renderSvgSeries(samples, (p) => p.bitrate_kbps ?? p.outgoing_bitrate_kbps, "Session Bitrate", "kbps", pct.bitrate_kbps, "#38bdf8", "session"),
        renderSvgSeries(samples, "packet_loss_pct", "Session Loss %", "%", pct.packet_loss_pct, "#f87171", "session"),
        renderSvgSeries(samples, "rtt_ms", "Session RTT", "ms", pct.rtt_ms, "#fbbf24", "session"),
        renderSvgSeries(samples, "jitter_buffer_delay_ms", "Session JB Delay", "ms", pct.jitter_buffer_delay_ms, "#34d399", "session"),
      ].join("");

      document.getElementById("drawer-samples-tbody").innerHTML = samples.slice(-25).reverse().map((s) => `
        <tr>
          <td class="mono">${fmtTime(s.recorded_at)}</td>
          <td>${esc(s.role || "viewer")} / ${esc(s.transport || s.stream_mode || "—")}</td>
          <td>${esc(s.ice_path || s.ice_candidate_type || "N/A")}</td>
          <td class="mono">${fmt(s.bitrate_kbps ?? s.outgoing_bitrate_kbps, "kbps", 0)}</td>
          <td class="mono">${fmt(s.packet_loss_pct, "%", 2)}</td>
          <td class="mono">${fmt(s.rtt_ms, "ms", 0)}</td>
          <td class="mono">${fmt(s.jitter_ms, "ms", 1)}</td>
          <td class="mono">${fmt(s.jitter_buffer_delay_ms, "ms", 1)}</td>
          <td class="mono">${s.dropped_frames_delta ?? "N/A"} / ${s.freeze_count_delta ?? "N/A"}</td>
          <td class="mono">${fmt(s.fps, "", 0)}</td>
        </tr>
      `).join("") || '<tr><td colspan="10" class="empty-cell">No timeline rows.</td></tr>';
    } catch (err) {
      document.getElementById("drawer-subtitle").textContent = `Error: ${err.message}`;
    }
  }

  // ── Data Transport (SSE + Polling Fallback) ──────────────────────────────────

  async function fetchOverviewOnce() {
    try {
      const minutes = windowSelect.value || "15";
      const res = await fetch(`/v2/overview?minutes=${encodeURIComponent(minutes)}`, { cache: "no-store" });
      if (res.ok) {
        const data = await res.json();
        renderAll(data);
      }
    } catch (_) {}
  }

  function startSse() {
    if (typeof EventSource === "undefined") {
      ssePill.textContent = "Polling (2s)";
      ssePill.className = "pill pill-watch";
      pollTimer = setInterval(fetchOverviewOnce, 2000);
      return;
    }

    if (sseSource) {
      try { sseSource.close(); } catch (_) {}
    }

    sseSource = new EventSource("/v2/stream");
    sseSource.addEventListener("open", () => {
      ssePill.textContent = "SSE Live (~1.5s)";
      ssePill.className = "pill pill-good";
      if (pollTimer) {
        clearInterval(pollTimer);
        pollTimer = null;
      }
    });
    sseSource.addEventListener("snapshot", (ev) => {
      try {
        const payload = JSON.parse(ev.data);
        renderAll(payload);
      } catch (_) {}
    });
    sseSource.onerror = () => {
      ssePill.textContent = "Polling Fallback";
      ssePill.className = "pill pill-watch";
      if (!pollTimer) {
        pollTimer = setInterval(fetchOverviewOnce, 2500);
      }
    };
  }

  // ── UI Event Delegation ──────────────────────────────────────────────────────

  document.addEventListener("click", async (ev) => {
    const sidBtn = ev.target.closest(".session-link");
    if (sidBtn && sidBtn.dataset.sid) {
      openSessionDrilldown(sidBtn.dataset.sid);
      return;
    }
    const incBtn = ev.target.closest(".btn-inc-action");
    if (incBtn) {
      const id = incBtn.dataset.id;
      const status = incBtn.dataset.status;
      try {
        await fetch(`/v2/incidents/${encodeURIComponent(id)}/status`, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ status }),
        });
        await fetchOverviewOnce();
      } catch (_) {}
    }
  });

  drawerClose.addEventListener("click", () => { drawer.hidden = true; });
  drawer.addEventListener("click", (ev) => {
    if (ev.target === drawer) drawer.hidden = true;
  });

  btnRefresh.addEventListener("click", async () => {
    await fetchOverviewOnce();
    await refreshTraces();
  });

  windowSelect.addEventListener("change", fetchOverviewOnce);

  if (btnReconcile) {
    btnReconcile.addEventListener("click", async () => {
      try {
        await fetch("/v2/models/reconcile", { method: "POST" });
        await fetchOverviewOnce();
      } catch (_) {}
    });
  }

  document.querySelectorAll(".nav-tab").forEach((tab) => {
    tab.addEventListener("click", () => {
      document.querySelectorAll(".nav-tab").forEach((t) => t.classList.remove("active"));
      tab.classList.add("active");
    });
  });

  // Boot
  fetchOverviewOnce();
  refreshTraces();
  startSse();
  setInterval(refreshTraces, 5000);
})();
