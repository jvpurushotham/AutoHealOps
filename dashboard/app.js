/* AutoHealOps dashboard. Plain JS, no dependencies, no external requests.
 * Security: every dynamic value is written with textContent (monitoring output is untrusted). */
"use strict";

const REFRESH_MS = 4000;
const $ = (id) => document.getElementById(id);
const state = { config: null, open: new Set() };

function el(tag, props, ...kids) {
  const n = document.createElement(tag);
  for (const [k, v] of Object.entries(props || {})) {
    if (k === "class") n.className = v;
    else if (k === "text") n.textContent = v;
    else if (k.startsWith("on")) n.addEventListener(k.slice(2), v);
    else if (v !== undefined && v !== null && v !== false) n.setAttribute(k, v === true ? "" : v);
  }
  for (const kid of kids.flat()) if (kid !== null && kid !== undefined) n.append(kid.nodeType ? kid : document.createTextNode(String(kid)));
  return n;
}
const clear = (n) => { while (n.firstChild) n.removeChild(n.firstChild); return n; };

const pad = (n) => String(n).padStart(2, "0");
function fmtTime(ts) {
  if (!ts) return "–";
  const d = new Date(ts * 1000);
  return `${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`;
}
function fmtDateTime(ts) {
  if (!ts) return "–";
  const d = new Date(ts * 1000);
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${fmtTime(ts)}`;
}
function fmtDur(s) {
  if (s === null || s === undefined) return "–";
  if (s < 90) return `${s.toFixed(s < 10 ? 1 : 0)} s`;
  const m = Math.floor(s / 60);
  return m < 90 ? `${m} min ${Math.round(s % 60)} s` : `${(s / 3600).toFixed(1)} h`;
}
const pct = (v) => (v === null || v === undefined ? "–" : `${v}%`);

const STATUS = {
  detected: ["info", "◔ detected"], awaiting_approval: ["warn", "⏸ awaiting approval"],
  remediating: ["info", "↻ remediating"], verifying: ["info", "◔ verifying"],
  recovered: ["ok", "✓ recovered"], escalated: ["bad", "⚠ escalated"], diagnosed: ["warn", "ℹ diagnosed"],
  resolved: ["ok", "✓ resolved"], resolved_manually: ["ok", "✓ fixed by a person"],
  false_alarm: ["", "○ false alarm"], rejected: ["", "✕ rejected"],
};
const STATE = { OK: ["ok", "✓ OK"], WARNING: ["warn", "⚠ WARNING"], CRITICAL: ["bad", "✕ CRITICAL"], UNKNOWN: ["warn", "? UNKNOWN"] };
const badge = (map, key) => { const [cls, label] = map[key] || ["", key]; return el("span", { class: `pill ${cls}`, text: label }); };

async function api(path, opts) {
  const res = await fetch(path, { credentials: "same-origin", cache: "no-store", ...opts });
  if (!res.ok) {
    let detail = res.statusText;
    try { detail = (await res.json()).detail || detail; } catch (_) { /* ignore */ }
    throw new Error(`${res.status} ${detail}`);
  }
  return res.json();
}
const post = (path, body) => api(path, {
  method: "POST",
  headers: { "Content-Type": "application/json", "X-Requested-With": "autohealops" },
  body: body ? JSON.stringify(body) : undefined,
});

/* ------------------------------------------------------------------ rendering */
function renderTiles(m) {
  const r = m.recovery, mt = m.mttr_from_detection, dd = m.detection_delay;
  const tiles = [
    ["Recovery success", pct(r.success_rate_percent), `${r.recovered} recovered · ${r.failed_or_escalated} not`],
    ["MTTR (detected → verified)", fmtDur(mt.mean_s), `median ${fmtDur(mt.median_s)} · n=${mt.n}`],
    ["MTTR (fault → verified)", fmtDur(m.mttr_from_fault.mean_s), `n=${m.mttr_from_fault.n}`],
    ["Detection delay", fmtDur(dd.mean_s), `fault → HARD · n=${dd.n}`],
    ["Availability", pct(m.availability.percent), `${m.availability.samples} samples · ${m.availability.failed_samples} failed`],
    ["Incidents", String(m.incidents.total), `${m.incidents.active} active · ${m.incidents.escalated_open} escalated`],
    ["Failed attempts", String(m.attempts.failed), `of ${m.attempts.total} attempts`],
    ["Duplicates suppressed", String(m.suppressed_duplicates), "extra alerts, no extra runs"],
    ["False alarms", String(m.false_alarms), "healthy when checked"],
  ];
  const box = clear($("tiles"));
  for (const [label, value, foot] of tiles) {
    box.append(el("div", { class: "tile" }, el("div", { class: "label", text: label }),
      el("div", { class: "value", text: value }), el("div", { class: "foot", text: foot })));
  }
  $("metricsScope").textContent = m.scope.include_test ? "(all incidents)" : "(real incidents only)";
}

function renderOverall(incidents, services) {
  let cls = "ok", text = "✓ All healthy";
  const st = (s) => incidents.some((i) => i.status === s);
  if (st("escalated")) { cls = "bad"; text = "⚠ Escalated: needs a person"; }
  else if (st("awaiting_approval")) { cls = "warn"; text = "⏸ Approval needed"; }
  else if (["detected", "remediating", "verifying"].some(st)) { cls = "info"; text = "↻ Recovering"; }
  else if (services.some((s) => s.state !== "OK")) { cls = "warn"; text = "⚠ Degraded"; }
  const p = $("overall"); p.className = `pill ${cls}`; p.textContent = text;
}

function renderServices(services) {
  const body = $("services").querySelector("tbody"); clear(body);
  $("servicesEmpty").hidden = services.length > 0;
  for (const s of services) {
    body.append(el("tr", {}, el("td", { text: s.host }), el("td", { text: s.service }),
      el("td", {}, badge(STATE, s.state), s.state_type === "SOFT" ? el("span", { class: "tag", text: "soft" }) : null),
      el("td", { class: "mono", text: fmtTime(s.updated_at) })));
  }
}

function renderStrip(av) {
  const svg = clear($("strip")), n = av.samples.length;
  if (!n) { $("availText").textContent = "No health samples yet."; svg.setAttribute("viewBox", "0 0 300 28"); return; }
  svg.setAttribute("viewBox", `0 0 ${n} 28`);
  av.samples.forEach((s, i) => {
    const r = document.createElementNS("http://www.w3.org/2000/svg", "rect");
    r.setAttribute("x", i); r.setAttribute("y", 2); r.setAttribute("width", 1); r.setAttribute("height", 24);
    r.setAttribute("class", s.ok ? "ok" : "bad"); svg.append(r);
  });
  const sum = av.summary, total = sum.total || 0;
  $("availText").textContent = total ? `${(100 * sum.ok_n / total).toFixed(2)}% of ${total} samples healthy (green = healthy, red = failed)` : "";
}

function incidentCard(i) {
  const cls = { escalated: "bad", awaiting_approval: "warn", diagnosed: "warn" }[i.status] || "info";
  const card = el("div", { class: `incident ${cls}` },
    el("div", { class: "row" },
      el("div", {}, el("strong", { text: `#${i.id} · ${i.service}` }), " ", el("span", { class: "muted", text: `on ${i.host}` }),
        i.is_test ? el("span", { class: "tag", text: "test" }) : null),
      badge(STATUS, i.status)),
    el("p", { class: "small muted", text: `Detected ${fmtDateTime(i.detected_at)}${i.cause ? ` · cause: ${i.cause}` : ""} · attempts: ${i.attempts}` }));
  if (i.note) card.append(el("p", { text: i.note }));
  if (i.status === "awaiting_approval") {
    card.append(el("div", { class: "btns" },
      el("button", { text: "Approve recovery", onclick: () => act(i.id, "approve") }),
      el("button", { class: "danger", text: "Reject", onclick: () => act(i.id, "reject") })));
  }
  return card;
}

function renderActive(incidents) {
  const box = clear($("active"));
  const live = incidents.filter((i) => ["detected", "awaiting_approval", "remediating", "verifying", "escalated", "diagnosed"].includes(i.status));
  if (!live.length) box.append(el("div", { class: "card muted", text: "Nothing needs attention." }));
  live.forEach((i) => box.append(incidentCard(i)));
}

function renderHistory(incidents) {
  const body = $("incidents").querySelector("tbody"); clear(body);
  $("incEmpty").hidden = incidents.length > 0;
  for (const i of incidents) {
    const dur = i.recovered_at ? fmtDur(i.recovered_at - i.detected_at) : "–";
    const open = state.open.has(i.id);
    const row = el("tr", { class: "clickable", tabindex: "0", "aria-expanded": String(open), onclick: () => toggle(i.id),
      onkeydown: (e) => { if (e.key === "Enter" || e.key === " ") { e.preventDefault(); toggle(i.id); } } },
      el("td", { text: String(i.id) }), el("td", { class: "mono", text: fmtDateTime(i.detected_at) }),
      el("td", {}, i.service, i.is_test ? el("span", { class: "tag", text: "test" }) : null),
      el("td", {}, badge(STATUS, i.status)), el("td", { text: i.cause || "–" }),
      el("td", { text: String(i.attempts) }), el("td", { class: "mono", text: dur }),
      el("td", { class: "muted", text: open ? "▾" : "▸" }));
    body.append(row);
    if (open) body.append(el("tr", { "data-detail": i.id }, el("td", { colspan: "8", id: `detail-${i.id}`, text: "loading…" })));
  }
  for (const id of state.open) loadDetail(id);
}

async function loadDetail(id) {
  const cell = $(`detail-${id}`); if (!cell) return;
  try {
    const d = await api(`/api/incidents/${id}`);
    clear(cell);
    const tl = el("ul", { class: "timeline" });
    for (const a of d.timeline) tl.append(el("li", {}, el("span", { class: "t", text: fmtTime(a.ts) }), el("span", { class: "a", text: a.action }), el("span", { text: a.detail || "" })));
    cell.append(tl);
    for (const a of d.attempts) {
      cell.append(el("div", { class: "small muted", text: `Attempt ${a.n}: ${a.playbook} → ${a.outcome || "running"} (rc=${a.rc ?? "–"}, ${a.duration_s != null ? a.duration_s.toFixed(1) + " s" : "–"}${a.verified ? ", verified" : ""})` }));
    }
    if (d.incident.last_output) cell.append(el("pre", { class: "out", text: d.incident.last_output }));
  } catch (e) { cell.textContent = `Could not load details: ${e.message}`; }
}
function toggle(id) { state.open.has(id) ? state.open.delete(id) : state.open.add(id); refresh(); }

function renderAudit(rows) {
  const body = $("audit").querySelector("tbody"); clear(body);
  for (const a of rows.slice(0, 40)) {
    body.append(el("tr", {}, el("td", { class: "mono", text: fmtTime(a.ts) }), el("td", { text: a.actor }),
      el("td", { text: a.action }), el("td", { text: a.incident_id ? `#${a.incident_id}` : "" }), el("td", { class: "detail", text: a.detail || "" })));
  }
}

function renderPolicies(cfg) {
  const body = $("policies").querySelector("tbody"); clear(body);
  for (const p of cfg.policies) {
    body.append(el("tr", {}, el("td", { text: p.service }),
      el("td", { text: p.kind === "diagnose" ? "diagnose only (read-only)" : "automatic recovery" }),
      el("td", { class: "mono", text: p.playbook }), el("td", { text: p.trigger_states.join(", ") + " (HARD)" }), el("td", { text: p.approval })));
  }
  const l = cfg.limits;
  $("limits").textContent = `Up to ${l.max_attempts} attempts per incident with a ${l.cooldown_s}s cooldown, then escalation. ` +
    `After ${l.flap_max_recoveries} automatic recoveries within ${Math.round(l.flap_window_s / 60)} min the incident is escalated as flapping. ` +
    "Nothing is ever deleted automatically; reboots are not permitted.";
}

/* ------------------------------------------------------------------ actions */
async function act(id, what) {
  try { await post(`/api/incidents/${id}/${what}`); } catch (e) { alert(`Action failed: ${e.message}`); }
  refresh();
}
function wireTestPanel() {
  for (const b of document.querySelectorAll("#testPanel button")) {
    b.addEventListener("click", async () => {
      const msg = $("testMsg"); b.disabled = true;
      try {
        await post("/api/test/inject", { host: state.config.hosts[0], scenario: b.dataset.scn });
        msg.textContent = `Injected “${b.dataset.scn}”. Watch the incident appear above (Nagios needs ~3 failed checks before it is HARD).`;
      } catch (e) { msg.textContent = `Failed: ${e.message}`; }
      b.disabled = false; setTimeout(refresh, 800);
    });
  }
}

/* ------------------------------------------------------------------ main loop */
let busy = false;
async function refresh() {
  if (busy) return; busy = true;
  try {
    if (!state.config) {
      state.config = await api("/api/config");
      $("testPanel").hidden = !state.config.test_mode;
      renderPolicies(state.config); wireTestPanel();
      const b = $("banner");
      if (state.config.simulated) {
        b.hidden = false;
        b.textContent = "SIMULATION MODE: everything below is generated by the local demo, not measured on real infrastructure.";
      }
    }
    const inc = $("includeTest").checked;
    const [incidents, services, metrics, avail, audit] = await Promise.all([
      api(`/api/incidents?limit=50&include_test=${inc}`), api("/api/services"), api(`/api/metrics?include_test=${inc}`),
      api("/api/availability?minutes=30"), api("/api/audit?limit=40"),
    ]);
    renderOverall(incidents.incidents, services.services);
    renderTiles(metrics); renderServices(services.services); renderStrip(avail);
    renderActive(incidents.incidents); renderHistory(incidents.incidents); renderAudit(audit.audit);
    $("refreshed").textContent = `updated ${fmtTime(Date.now() / 1000)}`;
  } catch (e) {
    const p = $("overall"); p.className = "pill bad"; p.textContent = `✕ cannot reach engine (${e.message})`;
  } finally { busy = false; }
}
$("includeTest").addEventListener("change", refresh);
document.addEventListener("visibilitychange", () => { if (!document.hidden) refresh(); });
refresh();
setInterval(() => { if (!document.hidden) refresh(); }, REFRESH_MS);
