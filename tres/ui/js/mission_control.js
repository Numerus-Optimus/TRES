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
  const M = { enabled: false, status: null, overview: null, events: [], alerts: [], live: null, liveMs: 1000,
    showExited: false, sendFor: null };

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
      `${s.name}: ${fmt(s.done)} of ${fmt(s.attempts)} solves done (${pct}%), ${fmt(s.pending)} to go`
      + (s.parked ? `, ${fmt(s.parked)} parked` : "") + `, ${s.alive} runner(s) alive`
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
    const gone = (s.runners || []).filter(r => r.state === "exited");      // folded: live runners first
    const shown = (s.runners || []).filter(r => r.state !== "exited").concat(M.showExited ? gone : []);
    table("mc-runners", ["Runner", "State", "Running", "Done", "Pending", "Parked", "Rate/min", "Time left", "Seen", ""],
      shown.map(r => ({ cells: [`${r.runner}${tres.others(r.user) ? ` (${tres.others(r.user)})` : ""}`, r.silent ? `not updating (was ${r.state}); probably gone` : r.state,
        r.silent ? "" : `${(r.running || []).length}/${r.cores}`,
        (r.counts || {}).done, (r.counts || {}).pending, (r.counts || {}).parked, r.rate_per_min,
        r.eta_s ? minutes(r.eta_s) : "", r.age_s != null ? `${Math.round(r.age_s)} s ago` : "", runnerActions(r)] })));
    renderExited(gone, s.cleared || 0);
    renderPlace(s);
    table("mc-requests", ["Request", "Tags", "Size", "Progress", "By"],
      (o.requests || []).slice().reverse().map(x => {
        const box = el("span");
        const wrap = el("span", null, "q-bar"), fill = el("span", null, "q-fill");
        fill.style.width = x.solves ? `${Math.round(100 * x.done / x.solves)}%` : "0%";
        wrap.append(fill);
        box.append(wrap, el("span", ` ${fmt(x.done)} / ${fmt(x.solves)}`, "muted"));
        return { cells: [x.round + (x.again ? " (again)" : ""), (x.tags || []).join(" "),
          `${x.problems} × ${x.configs}${x.repeats > 1 ? ` × ${x.repeats}` : ""}`, box, `${tres.who(x.by)}${x.via ? " via " + x.via : ""}`] };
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
      `${(e.time || "").slice(11, 19)} ${e.node || ""}.${e.job || ""}${tres.others(e.user) ? ` (${tres.others(e.user)})` : ""} ${e.event}${e.reason ? ": " + e.reason : ""}`)));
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

  // ---- exited runners: folded under one line, cleared on request (their records stay) ----
  function renderExited(gone, cleared) {
    const box = $("mc-exited");
    box.replaceChildren();
    box.hidden = !gone.length && !cleared;
    if (gone.length) {
      const t = button(`${gone.length} exited runner(s) ${M.showExited ? "▾" : "▸"}`, () => {
        M.showExited = !M.showExited;
        if (M.overview) renderOverview(M.overview);
      }, M.showExited ? "hide them" : "show them");
      t.className = "linkish";
      t.id = "mc-exited-toggle";
      const clear = button("Clear", () => act(() => tres.runners.clear({}, { via: "page" }),
        d => `cleared ${d.cleared.length} exited runner(s) from the table (their records stay in the pool)`),
        "take the exited runners out of this table; their records stay in the pool");
      clear.id = "mc-exited-clear";
      box.append(t, " ", clear);
    }
    if (cleared) box.append(el("span", `${gone.length ? " · " : ""}${cleared} cleared earlier`));
  }

  // ---- where the pool runs, and sending its work to another machine (tres/ui/send.py) ----
  /** A machine named in a send record, as the page names it: a hub machine, or "local" when it
   *  is this helper's own host; null when this page cannot reach it. */
  function machineOf(name) {
    const ms = tres.state.machines || [];
    if (name !== "local" && ms.some(m => m.name === name)) return name;
    return ms.some(m => m.name === "local" && m.host && m.host === name) ? "local" : null;
  }

  function openButton(machine, key) {
    const m = machineOf(machine);
    if (!m || !tres.poolInfo({ machine: m, key })) return null;
    const b = button("Open", () => tres.pools.choose({ pool: { machine: m, key } }, { via: "page" }).catch(e => note(String(e.message || e), true)),
      "show that pool");
    b.className = "linkish";
    return b;
  }

  function renderPlace(s) {
    const r = tres.pools.current() || { machine: "local" };
    const ms = tres.state.machines || [];
    const here = ms.find(m => m.name === r.machine) || {};
    $("mc-place-here").textContent = `This pool is on ${r.machine === "local" ? `this machine${here.host ? ` (${here.host})` : ""}` : r.machine}`
      + (M.jobs ? (M.jobs.pbs ? ": it runs there in PBS jobs (below)." : ": it runs there with runners (below).") : ".");
    const others = ms.filter(m => m.name !== r.machine && m.reachable !== false);
    $("mc-send").hidden = !others.length;
    const sel = $("mc-send-to"), key = tres.refText(r);
    if (document.activeElement !== sel) {
      const was = sel.value;
      sel.replaceChildren(...others.map(m => { const o = el("option", m.name === "local" ? `this machine${m.host ? ` (${m.host})` : ""}` : m.name); o.value = m.name; return o; }));
      if (others.some(m => m.name === was)) sel.value = was;
    }
    const nm = $("mc-send-name");
    if (M.sendFor !== key && document.activeElement !== nm) { nm.value = s.name || ""; M.sendFor = key; }
    const ul = $("mc-sends");
    ul.replaceChildren();
    const when = t => (t || "").replace("T", " ").slice(0, 16);
    (s.sent || []).slice().reverse().forEach(x => {
      const to = x.to || {};
      const li = el("li", `${when(x.time)} sent to ${to.machine}:${to.name} by ${tres.who(x.user)}${x.via ? ` via ${x.via}` : ""}: `
        + `${x.requests} new request(s)${x.already ? `, ${x.already} already there` : ""}, ${fmt(x.solves)} solves `);
      const b = openButton(to.machine, to.key);
      if (b) li.append(b);
      ul.append(li);
    });
    (s.received || []).slice().reverse().forEach(x => {
      const f = x.from || {};
      const li = el("li", `${when(x.time)} work came from ${f.machine}:${f.name} (${x.requests} request(s), order ${x.order}) `);
      const b = openButton(f.machine, f.key);
      if (b) li.append(b);
      ul.append(li);
    });
  }

  function send() {
    const to = $("mc-send-to").value, name = $("mc-send-name").value.trim();
    note(`sending to ${to}…`);
    return act(() => tres.pools.send({ to, name: name || undefined }, { via: "page" }),
      d => `sent to ${d.machine}:${d.name}: ${d.requests} new request(s), ${fmt(d.solves)} solves`
        + `${d.created ? " (a new pool there)" : `${d.already ? `, ${d.already} already there` : ""} (the order there kept)`}`
        + `${d.problems_pushed ? `; ${d.problems_pushed} problem file(s) pushed` : ""}. Open it from the list above, then run it there.`);
  }

  // ---- runners here and PBS jobs ----
  function button(text, onClick, title) {
    const b = el("button", text);
    b.type = "button";
    if (title) b.title = title;
    b.addEventListener("click", ev => { ev.stopPropagation(); onClick(); });
    return b;
  }

  async function act(f, ok) {
    try { const d = await f(); note(ok(d)); loadJobs(); } catch (e) { note(String(e.message || e), true); }
  }

  /** A runner's buttons: drain (any runner alive), stop (one on the helper's own machine). */
  function runnerActions(r) {
    const box = el("span");
    if (r.state === "exited" || r.silent) return box;
    box.append(button("Drain", () => act(() => tres.runners.drain({ runner: r.runner }), d => `draining ${d.runner}`),
      "finish its solves, take nothing new, leave"));
    if (M.jobs && r.node === M.jobs.node && !M.jobs.pbs)
      box.append(button("Stop", () => act(() => tres.runners.stop({ runner: r.runner }), d => `stopped ${d.runner}`), "SIGTERM now"));
    return box;
  }

  async function loadJobs() {
    if (!tres.pools.current()) return;
    let d;
    try { d = await tres.jobs.list({}); } catch (e) { return; }
    M.jobs = d;
    $("mc-here").hidden = !d.runners_here;
    $("mc-pbs").hidden = !d.pbs;
    if (!d.pbs) return;
    const L = d.limits || {}, u = d.usage || {};
    $("mc-usage").textContent = `${(u.node_hours || 0).toFixed(2)} of ${L.node_hour_cap} node hours for this pool `
      + `(${(u.ended_node_hours || 0).toFixed(2)} used by ended jobs, ${(u.live_node_hours || 0).toFixed(2)} held by live ones); `
      + `at most ${L.max_jobs} job(s) at once; ${L.walltime} each in ${L.queue} (${L.select}, ${L.cores} solves at once); `
      + `chaining ${L.chain ? "on" : "off"}${L.account ? "" : "; no PBS account set yet"}`;
    table("mc-jobs", ["Job", "State", "Host", "Used", "Submitted", "Next", ""],
      (d.live || []).map(j => {
        const box = el("span");
        if (j.job) {
          box.append(button("Drain", () => act(() => tres.jobs.stop({ job: j.job, how: "drain" }), x => x.done.join("; "))),
            button("Stop now", () => act(() => tres.jobs.stop({ job: j.job, how: "now" }), x => x.done.join("; "))));
        }
        return { cells: [j.job || "(reserving)", j.pbs_state || j.state, j.host || "", j.used || "",
          `${tres.who(j.by)} via ${j.via || ""}${j.chained_from ? ` after ${j.chained_from}` : ""}`, j.next ? `${j.next.job} (queued after it)` : "", box] };
      }));
    const ended = d.ended || [];
    $("mc-ended").textContent = ended.length ? `${ended.length} ended job(s): ${ended.slice(-6).map(e => `${e.job} ${(+e.node_hours).toFixed(2)} h`).join(", ")}` : "";
    const edit = $("mc-limits");
    if (!edit.contains(document.activeElement)) {          // never overwrite what the person is typing
      $("mc-l-chain").checked = !!L.chain;
      $("mc-l-max").value = L.max_jobs; $("mc-l-cap").value = L.node_hour_cap; $("mc-l-total").value = L.total_cap;
      $("mc-l-wall").value = L.walltime; $("mc-l-queue").value = L.queue; $("mc-l-select").value = L.select;
      $("mc-l-cores").value = L.cores; $("mc-l-account").value = L.account || "";
    }
    const h = $("mc-l-history");
    h.replaceChildren();
    (d.limits_history || []).slice().reverse().forEach(x => h.append(el("li", `v${x.version} ${x.time || ""} ${tres.who(x.user)} via ${x.via || ""}: ${x.change || ""}`)));
  }

  async function saveLimits() {
    const changes = { chain: $("mc-l-chain").checked, max_jobs: Number($("mc-l-max").value), node_hour_cap: Number($("mc-l-cap").value),
      total_cap: Number($("mc-l-total").value), walltime: $("mc-l-wall").value.trim(), queue: $("mc-l-queue").value.trim(),
      select: $("mc-l-select").value.trim(), cores: Number($("mc-l-cores").value), account: $("mc-l-account").value.trim() };
    await act(() => tres.jobs.setLimits({ changes }, { via: "page" }), d => `job limits: version ${d.limits.version}`);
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
    const startHere = anyway => act(() => tres.runners.start({ cores: Number($("mc-cores").value) || 1, anyway }, { via: "page" }),
      d => `started ${d.runner} (${d.cores} cores)`);
    $("mc-start").addEventListener("click", () => {
      const sent = (M.status && M.status.sent) || [];
      if (!sent.length) return startHere(false);
      const last = sent[sent.length - 1], to = last.to || {};
      $("mc-anyway-text").textContent = `This pool's work was sent to ${to.machine}:${to.name} (${(last.time || "").replace("T", " ").slice(0, 16)}) `
        + "to run there. Start a runner here too? ";
      $("mc-anyway").hidden = false;
    });
    $("mc-anyway-go").addEventListener("click", () => { $("mc-anyway").hidden = true; startHere(true); });
    $("mc-anyway-no").addEventListener("click", () => { $("mc-anyway").hidden = true; });
    $("mc-send-go").addEventListener("click", send);
    $("mc-submit").addEventListener("click", () => act(() => tres.jobs.submit({ count: Number($("mc-submit-n").value) || 1 }, { via: "page" }),
      d => `submitted ${d.submitted.map(x => x.job).join(", ")} (up to ${d.submitted.reduce((t, x) => t + x.node_hours, 0).toFixed(2)} node hours)`
        + ((d.refused || []).length ? `; then refused: ${d.refused[0]}` : "")));
    $("mc-l-save").addEventListener("click", saveLimits);
    tres.on("overview", o => { if (o && tresShell.active() === "home") loadJobs(); });
    tres.on("pool", () => { M.jobs = null; M.showExited = false; $("mc-anyway").hidden = true; });
    tres.on("overview", onOverview);
    tres.on("helper", onHelper);
    tres.on("alerts", list => showAlerts(list, true));
    tres.on("error", e => note(String((e && e.message) || e), true));
  }

  Object.assign(M, { start, openLive, openReport, flip, loadJobs, send, machineOf, tick: f => tresPools.tick(f) });
  return M;
})();
window.tresMission = tresMission;
window.addEventListener("load", () => tresMission.start());
