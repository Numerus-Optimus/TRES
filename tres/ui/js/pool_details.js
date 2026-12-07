"use strict";
// The Queue tab's folds, under the board (plans/mission_control.md): the current pool's runners and
// PBS jobs (start, drain, stop, submit, the job limits), where its work was sent or came from, the
// live output of a running solve, and its events. Drawn from the overview js/pools.js fetches on
// every refresh; the jobs, which cost a qstat each, are asked for only while their fold is open on
// the tab in view. Values from the server are written with textContent, never as HTML.
// window.tresDetails exposes the state to the checks.

const tresDetails = (() => {
  const $ = id => document.getElementById(id);
  const D = { status: null, jobs: null, events: [], live: null, liveMs: 1000 };

  const el = (tag, text, cls) => {
    const e = document.createElement(tag);
    if (text !== undefined && text !== null) e.textContent = String(text);
    if (cls) e.className = cls;
    return e;
  };
  const fmt = n => (n === null || n === undefined ? "" : Number(n).toLocaleString("en-US"));
  const minutes = s => {
    if (!s || !isFinite(s)) return "";
    const m = Math.round(s / 60);
    return m < 60 ? `${m} min` : `${Math.floor(m / 60)} h ${m % 60} min`;
  };

  function note(msg, bad) {
    const n = $("q-d-note");
    n.textContent = msg || "";
    n.classList.toggle("bad", !!bad);
  }

  function button(text, onClick, title) {
    const b = el("button", text);
    b.type = "button";
    if (title) b.title = title;
    b.addEventListener("click", ev => { ev.stopPropagation(); onClick(); });
    return b;
  }

  async function act(f, ok) {
    try { const d = await f(); note(ok(d)); loadJobs(true); } catch (e) { note(String(e.message || e), true); }
  }

  function table(id, head, rows, onClick) {
    const t = $(id);
    t.replaceChildren();
    const tr = el("tr");
    head.forEach(h => tr.append(el("th", h)));
    t.append(tr);
    for (const r of rows) {
      const row = el("tr");
      r.cells.forEach(c => { const td = el("td"); if (c instanceof Node) td.append(c); else td.textContent = c === undefined || c === null ? "" : String(c); row.append(td); });
      if (onClick) { row.classList.add("clickable"); row.addEventListener("click", () => onClick(r)); }
      t.append(row);
    }
    if (!rows.length) { const row = el("tr"), td = el("td", "none", "muted"); td.colSpan = head.length; row.append(td); t.append(row); }
  }

  // ---- runners ----
  /** A runner's buttons: drain (any runner there), stop (one on the helper's own machine). */
  function runnerActions(r) {
    const box = el("span");
    if (r.silent) return box;
    box.append(button("Drain", () => act(() => tres.runners.drain({ runner: r.runner }, { via: "page" }), d => `draining ${d.runner}`),
      "finish its solves, take nothing new, leave"));
    if (D.jobs && r.node === D.jobs.node && !D.jobs.pbs)
      box.append(button("Stop", () => act(() => tres.runners.stop({ runner: r.runner }, { via: "page" }), d => `stopped ${d.runner}`),
        "now: the solves it is running are cut off and run again later"));
    return box;
  }

  function renderRunners(s) {
    const rs = (s.runners || []).filter(r => r.state !== "exited");       // one that left is out of view (why: the events)
    table("q-d-runners", ["Runner", "State", "Running", "Done", "Pending", "Parked", "Rate/min", "Time left", "Seen", ""],
      rs.map(r => ({ cells: [`${r.runner}${tres.others(r.user) ? ` (${tres.others(r.user)})` : ""}`,
        r.silent ? `not updating (was ${r.state}); probably gone` : r.state, r.silent ? "" : `${(r.running || []).length}/${r.cores}`,
        (r.counts || {}).done, (r.counts || {}).pending, (r.counts || {}).parked, r.rate_per_min, r.eta_s ? minutes(r.eta_s) : "",
        r.age_s != null ? `${Math.round(r.age_s)} s ago` : "", runnerActions(r)] })));
    const alive = rs.filter(r => !r.silent).length, info = tres.poolInfo(tres.pools.current()) || {};
    const jobs = D.jobs && D.jobs.pbs ? (D.jobs.live || []).length : info.jobs || 0;
    $("q-d-run-sum").textContent = `(${alive || "no"} runner${alive === 1 ? "" : "s"}${jobs ? `, ${jobs} job${jobs === 1 ? "" : "s"}` : ""})`;
  }

  // ---- where the pool is, and where its work was sent or came from (tres/ui/send.py) ----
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
    const b = button("Open", () => tres.pools.choose({ pool: { machine: m, key } }, { via: "page" }).catch(e => note(String(e.message || e), true)), "show that pool");
    b.className = "linkish";
    return b;
  }

  function renderPlace(s) {
    const r = tres.pools.current() || { machine: "local" };
    const here = (tres.state.machines || []).find(m => m.name === r.machine) || {};
    $("q-d-place").textContent = `On ${here.label || r.machine}: ${s.pool}`;
    const ul = $("q-d-sends");
    ul.replaceChildren();
    const when = t => (t || "").replace("T", " ").slice(0, 16);
    const line = (text, machine, key) => {
      const li = el("li", text), b = openButton(machine, key);
      if (b) li.append(b);
      ul.append(li);
    };
    (s.sent || []).slice().reverse().forEach(x => {
      const to = x.to || {};
      line(`${when(x.time)} sent to ${to.machine}:${to.name} by ${tres.who(x.user)}${x.via ? ` via ${x.via}` : ""}: `
        + `${x.requests} new request(s)${x.already ? `, ${x.already} already there` : ""}, ${fmt(x.solves)} solves `, to.machine, to.key);
    });
    (s.received || []).slice().reverse().forEach(x => {
      const f = x.from || {};
      line(`${when(x.time)} work came from ${f.machine}:${f.name} (${x.requests} request(s), order ${x.order}) `, f.machine, f.key);
    });
  }

  // ---- PBS jobs, or a runner there ----
  async function loadJobs(force = false) {
    const pool = tres.pools.current();
    if (!pool || !(force || ($("q-d-run").open && tresShell.active() === "queue"))) return;
    let d;
    try { d = await tres.jobs.list({ pool }); } catch (e) { return; }
    if (!tres.sameRef(pool, tres.pools.current())) return;
    D.jobs = d;
    $("q-d-here").hidden = !d.runners_here;
    $("q-d-pbs").hidden = !d.pbs;
    if (D.status) renderRunners(D.status);
    if (!d.pbs) return;
    const L = d.limits || {}, u = d.usage || {};
    $("q-d-usage").textContent = `${(u.node_hours || 0).toFixed(2)} of ${L.node_hour_cap} node hours for this pool `
      + `(${(u.ended_node_hours || 0).toFixed(2)} used by ended jobs, ${(u.live_node_hours || 0).toFixed(2)} held by live ones); `
      + `at most ${L.max_jobs} job(s) at once; ${L.walltime} each in ${L.queue} (${L.select}, ${L.cores} solves at once); `
      + `chaining ${L.chain ? "on" : "off"}${L.account ? "" : "; no PBS account set yet"}`;
    table("q-d-jobs", ["Job", "State", "Host", "Used", "Submitted", "Next", ""],
      (d.live || []).map(j => {
        const box = el("span");
        if (j.job) {
          box.append(button("Drain", () => act(() => tres.jobs.stop({ job: j.job, how: "drain" }, { via: "page" }), x => x.done.join("; "))),
            button("Stop now", () => act(() => tres.jobs.stop({ job: j.job, how: "now" }, { via: "page" }), x => x.done.join("; "))));
        }
        return { cells: [j.job || "(reserving)", j.pbs_state || j.state, j.host || "", j.used || "",
          `${tres.who(j.by)} via ${j.via || ""}${j.chained_from ? ` after ${j.chained_from}` : ""}`, j.next ? `${j.next.job} (queued after it)` : "", box] };
      }));
    const ended = d.ended || [];
    $("q-d-ended").textContent = ended.length ? `${ended.length} ended job(s): ${ended.slice(-6).map(e => `${e.job} ${(+e.node_hours).toFixed(2)} h`).join(", ")}` : "";
    if (!$("q-d-limits").contains(document.activeElement)) {          // never overwrite what the person is typing
      $("q-d-l-chain").checked = !!L.chain;
      for (const [id, v] of [["max", L.max_jobs], ["cap", L.node_hour_cap], ["total", L.total_cap], ["wall", L.walltime], ["queue", L.queue],
        ["select", L.select], ["cores", L.cores], ["account", L.account || ""]]) $(`q-d-l-${id}`).value = v;
    }
    const h = $("q-d-l-history");
    h.replaceChildren();
    (d.limits_history || []).slice().reverse().forEach(x => h.append(el("li", `v${x.version} ${x.time || ""} ${tres.who(x.user)} via ${x.via || ""}: ${x.change || ""}`)));
  }

  function saveLimits() {
    const v = id => $(`q-d-l-${id}`).value.trim();
    const changes = { chain: $("q-d-l-chain").checked, max_jobs: Number(v("max")), node_hour_cap: Number(v("cap")), total_cap: Number(v("total")),
      walltime: v("wall"), queue: v("queue"), select: v("select"), cores: Number(v("cores")), account: v("account") };
    return act(() => tres.jobs.setLimits({ changes }, { via: "page" }), d => `job limits: version ${d.limits.version}`);
  }

  // ---- live output of one running solve ----
  function renderRunning(list) {
    $("q-d-live-sum").textContent = `(${list.length || "no"} solve${list.length === 1 ? "" : "s"} running)`;
    table("q-d-running", ["Runner / slot", "Problem", "Configuration", "Tier", "Started"],
      list.map(r => ({ cells: [r.file, r.problem, r.config, r.tier, r.started], file: r.file, title: `${r.problem} × ${r.config}` })),
      r => openLive(r.file, r.title));
  }

  function closeLive() { D.live = null; $("q-d-livebox").hidden = true; }

  function openLive(file, title) {
    D.live = { file, offset: 0, finished: false, pool: tres.pools.current() };
    $("q-d-livebox").hidden = false;
    $("q-d-livetitle").textContent = `${title} (${file})`;
    $("q-d-liveout").textContent = "";
    pollLive();
  }

  async function pollLive() {
    const L = D.live, pre = $("q-d-liveout");
    if (!L) return;
    try {
      const d = await tres.pools.tail({ pool: L.pool, file: L.file, offset: L.offset });
      if (D.live !== L) return;
      if (d.offset < L.offset) pre.textContent = "";
      pre.textContent += d.text;
      L.offset = d.offset;
      L.finished = d.finished;
      pre.scrollTop = pre.scrollHeight;
    } catch (e) { note(String(e.message || e), true); }
    if (D.live === L && !L.finished) setTimeout(pollLive, D.liveMs);
  }

  // ---- events ----
  function renderEvents() {
    const ol = $("q-d-eventlist"), n = D.events.length;
    ol.replaceChildren();
    $("q-d-events-sum").textContent = n ? `(${fmt(n)} since your last visit)` : "(none since your last visit)";
    D.events.slice(-30).reverse().forEach(e => ol.append(el("li",
      `${(e.time || "").slice(11, 19)} ${e.node || ""}.${e.job || ""}${tres.others(e.user) ? ` (${tres.others(e.user)})` : ""} ${e.event}${e.reason ? ": " + e.reason : ""}`)));
  }

  function onOverview(o, { first } = {}) {
    if (first) { D.events = []; D.jobs = null; closeLive(); note(""); $("q-d-anyway").hidden = true; }
    D.status = o ? o.status : null;
    if (!o) return;
    renderRunners(o.status);
    renderPlace(o.status);
    renderRunning(o.running || []);
    D.events.push(...(o.events || []));
    renderEvents();
    if ($("q-d-note").classList.contains("bad")) note("");   // a refresh clears old errors, not news
    loadJobs();
  }

  function start() {
    if (!$("q-d-run")) return;
    $("q-d-run").addEventListener("toggle", () => loadJobs());
    tresShell.onShow("queue", () => loadJobs());
    $("q-d-alerts").addEventListener("click", async () => {
      if (window.Notification) note(`desktop alerts: ${await Notification.requestPermission()}`);
    });
    $("q-d-liveclose").addEventListener("click", closeLive);
    const startHere = anyway => act(() => tres.runners.start({ cores: Number($("q-d-cores").value) || 1, anyway }, { via: "page" }),
      d => `started ${d.runner} (${d.cores} cores)`);
    $("q-d-start").addEventListener("click", () => {
      const sent = (D.status && D.status.sent) || [];
      if (!sent.length) return void startHere(false);
      const last = sent[sent.length - 1], to = last.to || {};
      $("q-d-anyway-text").textContent = `This pool's work was sent to ${to.machine}:${to.name} (${(last.time || "").replace("T", " ").slice(0, 16)}) `
        + "to run there. Start a runner here too? ";
      $("q-d-anyway").hidden = false;
    });
    $("q-d-anyway-go").addEventListener("click", () => { $("q-d-anyway").hidden = true; startHere(true); });
    $("q-d-anyway-no").addEventListener("click", () => { $("q-d-anyway").hidden = true; });
    $("q-d-submit").addEventListener("click", () => act(() => tres.jobs.submit({ count: Number($("q-d-submit-n").value) || 1 }, { via: "page" }),
      d => `submitted ${d.submitted.map(x => x.job).join(", ")} (up to ${d.submitted.reduce((t, x) => t + x.node_hours, 0).toFixed(2)} node hours)`
        + ((d.refused || []).length ? `; then refused: ${d.refused[0]}` : "")));
    $("q-d-l-save").addEventListener("click", saveLimits);
    tres.on("pool", () => { D.jobs = null; D.status = null; closeLive(); $("q-d-anyway").hidden = true; });
    tres.on("overview", onOverview);
  }

  return Object.assign(D, { start, loadJobs, openLive, closeLive, machineOf });
})();
window.tresDetails = tresDetails;
window.addEventListener("load", () => tresDetails.start());
