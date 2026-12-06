"use strict";
// Mission Control, the home tab: what is happening now in the pool chosen in the TRES bar
// (plans/frontend.md, "Mission Control"). It draws the overview js/pools.js fetches on every
// refresh: progress, outcome counts, rate and time left, the runners, each request's progress,
// the running solves (click one for its live output), what runs next, the events (with alerts
// since the last visit, in the page and as desktop notifications) and the saved reports. The big
// switches (pause, resume, stop) go through window.tres like every other change. The order in
// full, the history and the add form are on the Queue tab. Values from the server are written
// with textContent, never as HTML. window.tresMission exposes the state to the checks.

const tresMission = (() => {
  const $ = id => document.getElementById(id);
  const M = { enabled: false, status: null, overview: null, events: [], alerts: [], live: null, liveMs: 1000 };

  const el = (tag, text, cls) => {
    const e = document.createElement(tag);
    if (text !== undefined && text !== null) e.textContent = String(text);
    if (cls) e.className = cls;
    return e;
  };

  function table(id, head, rows, onClick) {
    const t = $(id);
    t.replaceChildren();
    const tr = el("tr");
    head.forEach(h => tr.append(el("th", h)));
    t.append(tr);
    rows.forEach(r => {
      const row = el("tr");
      r.cells.forEach(c => {
        const td = el("td");
        if (c instanceof Node) td.append(c); else td.textContent = c === undefined || c === null ? "" : String(c);
        row.append(td);
      });
      if (onClick) { row.classList.add("clickable"); row.addEventListener("click", () => onClick(r)); }
      t.append(row);
    });
    if (!rows.length) { const row = el("tr"); const td = el("td", "none", "muted"); td.colSpan = head.length; row.append(td); t.append(row); }
  }

  function note(msg, bad) {
    const n = $("mc-note");
    n.textContent = msg || "";
    n.classList.toggle("bad", !!bad);
  }

  const fmt = n => (n === null || n === undefined ? "" : Number(n).toLocaleString("en-US"));
  function minutes(s) {
    if (!s || !isFinite(s)) return "";
    const m = Math.round(s / 60);
    return m < 60 ? `${m} min` : `${Math.floor(m / 60)} h ${m % 60} min`;
  }

  // ---- alerts: idle / exited / errors since the last visit and while open; pools starting ----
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

  // ---- the views ----
  function renderOverview(o) {
    const s = o.status, p = s.priority || {};
    M.status = s;
    const info = tres.poolInfo(tres.pools.current()) || {};
    $("mc-name").textContent = s.name;
    $("mc-where").textContent = `${info.ref ? info.ref.machine + " · " : ""}${s.pool}`;
    const pct = s.attempts ? Math.round(100 * s.done / s.attempts) : 0;
    $("mc-progress-fill").style.width = `${pct}%`;
    $("mc-progress").setAttribute("aria-valuenow", String(pct));
    const alive = (s.runners || []).filter(r => r.state !== "exited" && !r.silent);
    const rate = alive.reduce((t, r) => t + (Number(r.rate_per_min) || 0), 0);
    const eta = rate > 0 ? s.pending / rate * 60 : null;
    $("mc-summary").textContent =
      `${s.name}: ${fmt(s.done)} of ${fmt(s.attempts)} solves done (${pct}%), ${fmt(s.pending)} to go, ${s.alive} runner(s) alive`
      + (rate ? `; ${fmt(Math.round(rate))} solves/min, about ${minutes(eta)} left` : "")
      + `; order version ${p.version || 0}${p.pause ? ", PAUSED" : ""}${p.stop ? ", STOP" : ""}`;
    const oc = $("mc-outcomes");
    oc.replaceChildren();
    for (const k of ["solved", "unsolved", "timeout", "invalid", "crash"]) {
      const n = (o.outcomes || {})[k] || 0;
      const span = el("span");
      span.append(el("span", `${k} `, "k"), el("strong", fmt(n)));
      oc.append(span);
    }
    table("mc-runners", ["Runner", "State", "Running", "Done", "Pending", "Parked", "Rate/min", "Time left", "Seen"],
      (s.runners || []).map(r => ({ cells: [r.runner, r.silent ? `not updating (was ${r.state}); probably gone` : r.state,
        r.silent ? "" : `${(r.running || []).length}/${r.cores}`,
        (r.counts || {}).done, (r.counts || {}).pending, (r.counts || {}).parked, r.rate_per_min,
        r.eta_s ? minutes(r.eta_s) : "", r.age_s != null ? `${Math.round(r.age_s)} s ago` : ""] })));
    table("mc-requests", ["Request", "Tags", "Size", "Progress", "By"],
      (o.requests || []).slice().reverse().map(x => {
        const box = el("span");
        const wrap = el("span", null, "q-bar"), fill = el("span", null, "q-fill");
        fill.style.width = x.solves ? `${Math.round(100 * x.done / x.solves)}%` : "0%";
        wrap.append(fill);
        box.append(wrap, el("span", ` ${fmt(x.done)} / ${fmt(x.solves)}`, "muted"));
        return { cells: [x.round + (x.again ? " (again)" : ""), (x.tags || []).join(" "),
          `${x.problems} × ${x.configs}${x.repeats > 1 ? ` × ${x.repeats}` : ""}`, box, `${x.by || ""}${x.via ? " via " + x.via : ""}`] };
      }));
    table("mc-running", ["Runner / slot", "Problem", "Configuration", "Tier", "Started"],
      (o.running || []).map(r => ({ cells: [r.file, r.problem, r.config, r.tier, r.started], file: r.file, title: `${r.problem} × ${r.config}` })),
      r => openLive(r.file, r.title));
    table("mc-next", ["Problem", "Configuration", "Tier", "Attempt"],
      (o.next || []).slice(0, 8).map(r => ({ cells: [r.problem, r.config, r.tier + (r.parked ? " (parked)" : ""), r.attempt] })));
    const ul = $("mc-reports");
    ul.replaceChildren();
    (o.reports || []).slice(-15).reverse().forEach(r => {
      const li = el("li");
      const a = el("button", `${r.name} ${r.stamp}`, "linkish");
      a.type = "button";
      a.addEventListener("click", () => openReport(r.name, r.stamp));
      li.append(a);
      ul.append(li);
    });
  }

  function renderEvents() {
    const ol = $("mc-events");
    ol.replaceChildren();
    M.events.slice(-30).reverse().forEach(e => ol.append(el("li",
      `${(e.time || "").slice(11, 19)} ${e.node || ""}.${e.job || ""} ${e.event}${e.reason ? ": " + e.reason : ""}`)));
  }

  function onOverview(o, { first } = {}) {
    $("mc-nopool").hidden = !!o || !tres.state.helper;
    $("mc-pool").hidden = !o;
    M.overview = o;
    if (!o) return;
    M.enabled = true;
    if (first) { M.events = []; M.alerts = []; $("mc-banner").hidden = true; closeLive(); $("mc-report").hidden = true; }
    renderOverview(o);
    const evs = o.events || [];
    M.events.push(...evs);
    renderEvents();
    showAlerts(evs.map(alertFor).filter(Boolean), !first);
    if ($("mc-note").classList.contains("bad")) note("");   // a refresh clears old errors, not news
  }

  function onHelper(up, err) {
    const h = $("mc-helper");
    if (up) {
      if (!h.hidden) note("the helper answers again");
      h.hidden = true;
      return;
    }
    const msg = String((err && err.message) || err || "no answer");
    h.hidden = false;
    h.textContent = /token/i.test(msg)
      ? `The TRES helper refuses this page's session token (${msg}): it was restarted with a new one; open the link it printed.`
      : `The TRES helper is not answering (${msg}). Start it with python -m tres.ui.serve and open the link it prints; `
        + `this page tries again every ${Math.round(tresPools.P.pollMs / 1000)} s. The runners do not need it.`;
  }

  // ---- live output of one running solve ----
  function closeLive() { M.live = null; $("mc-livebox").hidden = true; }

  function openLive(file, title) {
    M.live = { file, offset: 0, finished: false, pool: tres.pools.current() };
    $("mc-livebox").hidden = false;
    $("mc-livetitle").textContent = `${title} (${file})`;
    $("mc-live").textContent = "";
    pollLive();
  }

  async function pollLive() {
    const L = M.live;
    if (!L) return;
    try {
      const d = await tres.pools.tail({ pool: L.pool, file: L.file, offset: L.offset });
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
    try {
      const d = await tres.pools.report({ name, stamp });
      $("mc-report").textContent = d.markdown;
      $("mc-report").hidden = false;
    } catch (e) { note(String(e.message || e), true); }
  }

  async function flip(op) {
    try {
      const d = await tres.queue.order({ op }, { via: "page" });
      note(`order version ${d.version}: ${d.change}`);
    } catch (e) { note(String(e.message || e), true); }
  }

  function start() {
    if (!$("mc-pool")) return;
    document.querySelectorAll("[data-mc-switch]").forEach(b => b.addEventListener("click", () => flip(b.dataset.mcSwitch)));
    $("mc-refresh").addEventListener("click", () => tresPools.tick(false));
    $("mc-alerts").addEventListener("click", async () => {
      if (window.Notification) note(`desktop alerts: ${await Notification.requestPermission()}`);
    });
    $("mc-liveclose").addEventListener("click", closeLive);
    tres.on("overview", onOverview);
    tres.on("helper", onHelper);
    tres.on("alerts", list => showAlerts(list, true));
    tres.on("error", e => note(String((e && e.message) || e), true));
  }

  Object.assign(M, { start, openLive, openReport, flip, tick: f => tresPools.tick(f) });
  return M;
})();
window.tresMission = tresMission;
window.addEventListener("load", () => tresMission.start());
