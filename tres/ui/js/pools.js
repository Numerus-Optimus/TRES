"use strict";
// The pool switcher in the TRES bar, and the one poller every view listens to
// (plans/frontend.md, "TRES bar"). Every pollMs, while the page is visible, it asks the helper
// which pools there are (/api/pools, so pools that start later appear) and, for the chosen
// pool, one overview (/api/m/<machine>/pool/overview: status, outcomes, requests, runners,
// running solves, next up, the latest order changes and reports, new events). It tells the
// views through tres.on(...):
//   "helper" (up: bool, error)   the helper stopped or started answering
//   "pools" (list)               the pools, after each look
//   "alerts" (texts)             pools that started or stopped running since the last look
//   "pool" (ref)                 another pool was chosen (by tres.pools.choose)
//   "overview" (o, {first})      the chosen pool's overview (null: no pool)
// The runners never need the page or the helper: while the helper does not answer, the page
// says so and keeps trying. The banner under the bar, on every tab, says that; what happened
// since the last visit and while the page is open (a runner of the chosen pool idle, gone or in
// trouble; a pool that started or stopped), also as desktop notifications when allowed; and a
// refresh that failed.

const tresPools = (() => {
  const $ = id => document.getElementById(id);
  const P = { pollMs: 5000, timer: null, busy: false, again: false, started: false, lastOverview: null, alerts: [] };
  const SINCE = "tres-mc-last-event:";              // + machine:key: the last event seen there

  function line(x) {
    const runners = x.alive ? `, ${x.alive} runner${x.alive === 1 ? "" : "s"}` : "";
    const st = x.unreachable ? `${x.state} when last seen; machine unreachable`
      : x.status === "empty" ? "new, no work yet" : x.status === "ready" ? "not run yet"
      : `${x.status === "staged" ? "only Stage left" : x.status || x.state}${runners}`;
    const n = x.status === "empty" ? "" : x.done != null ? `, ${x.done} done, ${x.pending} to go${x.parked ? `, ${x.parked} held back` : ""}`
      + (x.counts_stale ? "; counted before later changes" : "") : "";
    const where = tres.state.machines.length > 1 ? ` [${x.ref.machine}]` : "";
    return `${x.name}${where} (${st}${n})`;
  }

  function render() {
    const sel = $("pool-select");
    if (!sel) return;
    sel.replaceChildren();
    for (const x of tres.state.pools) {
      const o = document.createElement("option");
      o.value = tres.refText(x.ref);
      o.textContent = line(x);
      o.title = x.path || "";
      sel.append(o);
    }
    const cur = tres.pools.current();
    if (cur) sel.value = tres.refText(cur);
    sel.disabled = !tres.state.pools.length;
    const info = cur && tres.poolInfo(cur);
    const running = tres.state.pools.filter(x => x.state === "running").length;
    const down = tres.state.machines.filter(m => m.reachable === false);
    $("pool-state").textContent = (!tres.state.pools.length ? "no pool yet"
      : `${tres.state.pools.length} pool${tres.state.pools.length === 1 ? "" : "s"}, ${running} running`)
      + down.map(m => ` · ${m.name} unreachable`).join("");
    $("pool-state").title = down.map(m => `${m.name}: ${m.error}`).join("\n");
    $("pool-path").textContent = info ? info.path : "";
    $("pool-switch").classList.toggle("running", !!(info && info.state === "running"));
  }

  function changes(before, after) {
    const was = new Map(before.map(x => [tres.refText(x.ref), x]));
    const out = [];
    for (const x of after) {
      const w = was.get(tres.refText(x.ref));
      if (x.state === "running" && (!w || w.state !== "running"))
        out.push(`pool ${x.name} is running (${x.alive} runner${x.alive === 1 ? "" : "s"}): ${x.path}`);
      if (w && w.state === "running" && x.state !== "running") out.push(`pool ${x.name}: no runner alive any more`);
    }
    return out;
  }

  // ---- the banner under the TRES bar ----
  const el = (tag, text) => { const e = document.createElement(tag); if (text) e.textContent = text; return e; };

  function alertFor(e) {
    if (e.event === "idle") return `${e.node}.${e.job} is idle: ${e.reason || ""}`;
    if (e.event === "exited") return `${e.node}.${e.job} exited: ${e.reason || ""}`;
    if (e.event === "error" || e.event === "priority-error") return `${e.node}.${e.job}: ${e.error || JSON.stringify(e.errors || "")}`;
    return null;
  }

  function showAlerts(list, fresh) {
    if (!list.length) return;
    P.alerts.push(...list);
    const b = $("app-alerts"), ul = el("ul"), close = el("button", "Dismiss");
    P.alerts.slice(-8).forEach(a => ul.append(el("li", a)));
    close.type = "button";
    close.addEventListener("click", clearAlerts);
    b.replaceChildren(el("strong", fresh ? "New: " : "Since your last visit: "), ul, close);
    b.hidden = false;
    if (fresh && window.Notification && Notification.permission === "granted") {
      try { new Notification("TRES", { body: list.join("\n").slice(0, 300) }); } catch (e) { /* ignore */ }
    }
  }

  function clearAlerts() { P.alerts = []; $("app-alerts").hidden = true; }

  function showHelper(up, err) {
    const h = $("app-helper");
    h.hidden = up;
    if (up) return;
    const msg = String((err && err.message) || err || "no answer");
    h.textContent = /token/i.test(msg)
      ? `The TRES helper refuses this page's session token (${msg}): it was restarted with a new one; open the link it printed.`
      : `The TRES helper is not answering (${msg}). Start it with python -m tres.ui.serve and open the link it prints; `
        + `this page tries again every ${Math.round(P.pollMs / 1000)} s. The runners do not need it.`;
  }

  function showError(e) {
    const b = $("app-error");
    b.hidden = !e;
    b.textContent = e ? String(e.message || e) : "";
  }

  function onOverview(o, { first } = {}) {
    showError(null);
    if (first) clearAlerts();
    if (o) showAlerts((o.events || []).map(alertFor).filter(Boolean), !first);
  }

  const sinceKey = r => SINCE + tres.refText(r);
  function since(r) { try { return localStorage.getItem(sinceKey(r)) || ""; } catch (e) { return ""; } }
  function seen(r, time) { try { localStorage.setItem(sinceKey(r), time); } catch (e) { /* private window */ } }

  /** One look: the pools, then the chosen pool's overview. */
  async function tick(first = false) {
    if (P.busy) { P.again = true; return; }
    P.busy = true;
    try {
      const before = tres.state.pools;
      try { await tres.pools.list(); }
      catch (e) {
        if (tres.state.helper !== false) tres.emit("helper", false, e);
        tres.state.helper = false;
        return;
      }
      if (tres.state.helper !== true) tres.emit("helper", true);
      tres.state.helper = true;
      if (!first) {
        const news = changes(before, tres.state.pools);
        if (news.length) tres.emit("alerts", news);
      }
      let cur = tres.pools.current();
      if (!cur || !tres.poolInfo(cur)) {
        const want = tres.pools.preferred();
        if (want) await tres.pools.choose({ pool: want }, { via: "auto" });
        else tres.state.pool = null;
        cur = tres.pools.current();
      }
      render();
      tres.emit("pools", tres.state.pools);
      if (!cur) { tres.state.overview = null; tres.emit("overview", null, { first }); return; }
      const fresh = cur !== P.lastRef;
      P.lastRef = cur;
      let o;
      try { o = await tres.pools.overview({ pool: cur, since: since(cur) }); }
      catch (e) { tres.emit("error", e); return; }
      if (!tres.sameRef(cur, tres.pools.current())) return;     // another pool was chosen meanwhile
      tres.state.overview = o;
      const evs = o.events || [];
      if (evs.length) seen(cur, evs[evs.length - 1].time);
      tres.emit("overview", o, { first: first || fresh });
    } finally {
      P.busy = false;
      if (P.again) { P.again = false; setTimeout(() => tick(false), 0); }
    }
  }

  function start() {
    if (P.started || !$("pool-switch")) return;
    P.started = true;
    $("pool-select").addEventListener("change", async ev => {
      try { await tres.pools.choose({ pool: ev.target.value }, { via: "page" }); } catch (e) { tres.emit("error", e); }
      tick(false);
    });
    tres.on("pool", () => tick(false));
    tres.on("changed", () => tick(false));
    tres.on("helper", showHelper);
    tres.on("alerts", list => showAlerts(list, true));
    tres.on("error", showError);
    tres.on("overview", onOverview);
    tick(true);
    P.timer = setInterval(() => { if (!document.hidden) tick(false); }, P.pollMs);   // nothing while hidden
    document.addEventListener("visibilitychange", () => { if (!document.hidden) tick(false); });
  }

  return { P, tick, start, line, render };
})();
window.tresPools = tresPools;
// after tresAgent.boot() has stored the token
window.addEventListener("load", () => setTimeout(() => tresPools.start(), 50));
