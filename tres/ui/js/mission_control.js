// Mission Control: the pool view of the TRES front end (plans: the solve pool, Phase 3).
// Reads /api/pool/* from the helper (tres.ui.serve --pool DIR), shows the runners, the running
// solves with their live output, the order and its history, what runs next and the reports, and
// lets the user change the order and add work. Every value from the server is written with
// textContent, never as HTML. window.tresMission exposes the state to the checks.
"use strict";
(function () {
  const $ = id => document.getElementById(id);
  const LAST_KEY = "tres-mc-last-event";
  const M = window.tresMission = {
    enabled: false, pool: null, status: null, events: [], alerts: [], live: null,
    pollMs: 5000, liveMs: 1000, timer: null,
  };

  function token() {
    return (window.tresAgent && window.tresAgent.token) || sessionStorage.getItem("tres-token") || "";
  }

  async function api(path, opts = {}) {
    const r = await fetch(path, {
      method: opts.method || "GET",
      headers: Object.assign({ "X-TRES-Token": token() }, opts.body ? { "Content-Type": "application/json" } : {}),
      body: opts.body ? JSON.stringify(opts.body) : undefined,
    });
    let data = null;
    try { data = await r.json(); } catch (e) { data = { error: `HTTP ${r.status}` }; }
    if (!r.ok) throw new Error((data && data.error) || `HTTP ${r.status}`);
    return data;
  }

  function el(tag, text, cls) {
    const e = document.createElement(tag);
    if (text !== undefined && text !== null) e.textContent = String(text);
    if (cls) e.className = cls;
    return e;
  }

  function table(id, head, rows, onClick) {
    const t = $(id);
    t.replaceChildren();
    const tr = el("tr");
    head.forEach(h => tr.append(el("th", h)));
    t.append(tr);
    rows.forEach((r, i) => {
      const row = el("tr");
      r.cells.forEach(c => row.append(el("td", c)));
      if (onClick) { row.classList.add("clickable"); row.addEventListener("click", () => onClick(r, i)); }
      t.append(row);
    });
    if (!rows.length) { const row = el("tr"); const td = el("td", "none", "muted"); td.colSpan = head.length; row.append(td); t.append(row); }
  }

  function note(msg, bad) {
    const n = $("mc-note");
    n.textContent = msg || "";
    n.classList.toggle("bad", !!bad);
  }

  // ---- alerts: idle / exited / errors, since the last visit and while open ----
  function alertFor(e) {
    if (e.event === "idle") return `${e.node}.${e.job} is idle: ${e.reason || ""}`;
    if (e.event === "exited") return `${e.node}.${e.job} exited: ${e.reason || ""}`;
    if (e.event === "error" || e.event === "priority-error") return `${e.node}.${e.job}: ${e.error || JSON.stringify(e.errors || "")}`;
    return null;
  }

  function showAlerts(list, fresh) {
    if (!list.length) return;
    M.alerts.push(...list);
    const b = $("mc-banner");
    b.replaceChildren(el("strong", fresh ? "New: " : "Since your last visit: "));
    const ul = el("ul");
    M.alerts.slice(-8).forEach(a => ul.append(el("li", a)));
    const close = el("button", "Dismiss");
    close.type = "button";
    close.addEventListener("click", () => { M.alerts = []; b.hidden = true; });
    b.append(ul, close);
    b.hidden = false;
    if (fresh && window.Notification && Notification.permission === "granted") {
      try { new Notification("TRES Mission Control", { body: list.join("\n").slice(0, 300) }); } catch (e) { /* ignore */ }
    }
  }

  async function pollEvents(first) {
    const since = localStorage.getItem(LAST_KEY) || "";
    const data = await api("/api/pool/events" + (since ? `?since=${encodeURIComponent(since)}` : ""));
    const evs = data.events || [];
    M.events.push(...evs);
    if (evs.length) localStorage.setItem(LAST_KEY, evs[evs.length - 1].time);
    showAlerts(evs.map(alertFor).filter(Boolean), !first);
  }

  // ---- the views ----
  function renderStatus(s) {
    M.status = s;
    const p = s.priority || {};
    $("mc-summary").textContent =
      `${s.name}: ${s.done} of ${s.attempts} solves done, ${s.pending} to go, ${s.alive} runner(s) alive; ` +
      `order version ${p.version || 0}${p.pause ? ", PAUSED" : ""}${p.stop ? ", STOP" : ""}`;
    table("mc-runners", ["Runner", "State", "Running", "Done", "Pending", "Parked", "Rate/min", "Time left", "Seen"],
      (s.runners || []).map(r => ({ cells: [r.runner, r.silent ? `not updating (was ${r.state}); probably gone` : r.state,
        r.silent ? "" : `${(r.running || []).length}/${r.cores}`,
        (r.counts || {}).done, (r.counts || {}).pending, (r.counts || {}).parked, r.rate_per_min,
        r.eta_s ? `${Math.round(r.eta_s / 60)} min` : "", r.age_s != null ? `${Math.round(r.age_s)} s ago` : ""] })));
    const o = $("mc-order");
    o.replaceChildren();
    (p.tiers || []).forEach((t, i) => o.append(el("div", `tier ${i + 1}${t.name ? " (" + t.name + ")" : ""}: ${JSON.stringify(Object.fromEntries(Object.entries(t).filter(([k]) => k !== "name")))}`)));
    (p.park || []).forEach(x => o.append(el("div", `parked: ${JSON.stringify(x)}`)));
    if (p.first) o.append(el("div", `first list: ${p.first}`));
    if (!o.childNodes.length) o.append(el("div", "base order (problem by problem), nothing parked", "muted"));
    (s.priority_errors || []).forEach(e => o.append(el("div", `error: ${e}`, "bad")));
    const sel = $("mc-tags");
    if (sel && !sel.value && s.tags && s.tags.length) sel.placeholder = s.tags.slice(0, 5).join(" ");
  }

  async function refresh() {
    if (!M.enabled) return;
    try {
      renderStatus(await api("/api/pool/status"));
      const run = await api("/api/pool/running");
      table("mc-running", ["Runner / slot", "Problem", "Configuration", "Tier", "Started"],
        (run.running || []).map(r => ({ cells: [r.file, r.problem, r.config, r.tier, r.started], file: r.file, title: `${r.problem} × ${r.config}` })),
        r => openLive(r.file, r.title));
      const nxt = await api("/api/pool/list?limit=15");
      table("mc-next", ["Problem", "Configuration", "Tier", "Attempt"],
        (nxt.pending || []).map(r => ({ cells: [r.problem, r.config, r.tier + (r.parked ? " (parked)" : ""), r.attempt] })));
      const hist = await api("/api/pool/history");
      const h = $("mc-history");
      h.replaceChildren();
      (hist.history || []).slice(-15).reverse().forEach(x => h.append(el("li", `v${x.version} ${x.time || ""} ${x.via || ""}: ${x.change || ""}`)));
      const reps = await api("/api/pool/reports");
      const ul = $("mc-reports");
      ul.replaceChildren();
      (reps.reports || []).slice(-15).reverse().forEach(r => {
        const li = el("li");
        const a = el("button", `${r.name} ${r.stamp}`, "linkish");
        a.type = "button";
        a.addEventListener("click", () => openReport(r.name, r.stamp));
        li.append(a);
        ul.append(li);
      });
      await pollEvents(false);
      if ($("mc-note").classList.contains("bad")) note("");   // a refresh clears old errors, not news
    } catch (e) { note(String(e.message || e), true); }
  }

  // ---- live output of one running solve ----
  async function openLive(file, title) {
    M.live = { file, offset: 0, finished: false };
    $("mc-livebox").hidden = false;
    $("mc-livetitle").textContent = `${title} (${file})`;
    $("mc-live").textContent = "";
    pollLive();
  }

  async function pollLive() {
    const L = M.live;
    if (!L) return;
    try {
      const d = await api(`/api/pool/tail?file=${encodeURIComponent(L.file)}&offset=${L.offset}`);
      if (d.offset < L.offset) $("mc-live").textContent = "";
      $("mc-live").textContent += d.text;
      L.offset = d.offset;
      L.finished = d.finished;
      const pre = $("mc-live");
      pre.scrollTop = pre.scrollHeight;
    } catch (e) { note(String(e.message || e), true); }
    if (M.live === L && !L.finished) setTimeout(pollLive, M.liveMs);
  }

  async function openReport(name, stamp) {
    const d = await api(`/api/pool/report?name=${encodeURIComponent(name)}&stamp=${encodeURIComponent(stamp)}`);
    $("mc-report").textContent = d.markdown;
    $("mc-report").hidden = false;
  }

  // ---- changing the order, adding work ----
  function selector() {
    const sel = {};
    const words = id => ($(id).value || "").split(/[\s,]+/).filter(Boolean);
    if (words("mc-tags").length) sel.tags = words("mc-tags");
    const pr = {};
    if (words("mc-names").length) pr.names = words("mc-names");
    if ($("mc-sel-set").value) pr.set = $("mc-sel-set").value;
    if (Object.keys(pr).length) sel.problems = pr;
    const co = {};
    if (words("mc-labels").length) co.labels = words("mc-labels");
    const where = {};
    words("mc-where").forEach(kv => { const i = kv.indexOf("="); if (i > 0) where[kv.slice(0, i)] = kv.slice(i + 1); });
    if (Object.keys(where).length) co.where = where;
    if (Object.keys(co).length) sel.configs = co;
    return sel;
  }

  async function op(name) {
    const body = { op: name };
    if (["first", "park", "unpark"].includes(name)) body.selector = selector();
    try {
      const d = await api("/api/pool/priority", { method: "POST", body });
      note(`order version ${d.version}: ${d.change}`);
      refresh();
    } catch (e) { note(String(e.message || e), true); }
  }

  async function addWork() {
    let configs = ($("mc-add-configs").value || "").trim();
    try {
      configs = configs === "" || configs === "all" ? "all" : JSON.parse(configs);
      const d = await api("/api/pool/add", { method: "POST", body: {
        problem_set: $("mc-add-set").value, configs, tag: $("mc-add-tag").value.trim(),
        time_limit: Number($("mc-add-tl").value || 20), threads: Number($("mc-add-threads").value || 1),
        repeats: Number($("mc-add-repeats").value || 1), again: $("mc-add-again").checked } });
      note(`request ${d.id}: ${d.solves} solves, ${d.new_attempts} new` + ((d.warnings || []).length ? `; ${d.warnings.join("; ")}` : ""));
      refresh();
    } catch (e) { note(String(e.message || e), true); }
  }

  async function fillSets() {
    const d = await api("/api/pool/sets");
    for (const id of ["mc-add-set", "mc-sel-set"]) {
      const s = $(id);
      if (id === "mc-sel-set") s.append(el("option", "(any problem set)"));
      if (id === "mc-sel-set") s.lastChild.value = "";
      (d.sets || []).forEach(x => { const o = el("option", x); o.value = x; s.append(o); });
    }
  }

  async function start() {
    if (!$("mc-pool")) return;
    let health;
    try { health = await api("/api/health"); } catch (e) { $("mc-nopool").hidden = false; $("mc-nopool").textContent = "Mission Control needs the TRES helper (python -m tres.ui.serve --pool DIR)."; return; }
    if (!health.pool) { $("mc-nopool").hidden = false; return; }
    M.enabled = true;
    M.pool = health.pool;
    $("mc-pool").hidden = false;
    $("mc-refresh").addEventListener("click", refresh);
    $("mc-alerts").addEventListener("click", async () => {
      if (window.Notification) note(`desktop alerts: ${await Notification.requestPermission()}`);
    });
    $("mc-liveclose").addEventListener("click", () => { M.live = null; $("mc-livebox").hidden = true; });
    document.querySelectorAll("[data-mc-op]").forEach(b => b.addEventListener("click", () => op(b.dataset.mcOp)));
    $("mc-add").addEventListener("click", addWork);
    try { await fillSets(); } catch (e) { /* the add form stays empty */ }
    try { await pollEvents(true); } catch (e) { /* no events yet */ }
    await refresh();
    M.timer = setInterval(refresh, M.pollMs);
  }

  M.refresh = refresh;
  M.op = op;
  M.openLive = openLive;
  M.start = start;
  // after tresAgent.boot() has stored the token
  window.addEventListener("load", () => setTimeout(start, 50));
})();
