"use strict";
// Running a pool from the page, shared by Mission Control's boxes and the Queue tab's run box: how a
// pool is doing in one word; starting it (a pause or a stop is lifted first; on a workstation a runner
// with the cores set, on a PBS machine a job, after saying what it may cost; asked first when the work
// was sent elsewhere); how far it is, as a bar; a message and a question in the place they belong. A "control" is what asks:
// { ref: the pool, msg and ask: the elements for its message and its question, paint(): draw it again,
// limits(): show the pool's job limits; gone: true once its place shows another pool }. Everything goes through window.tres. Values from the server
// are written with textContent.

const tresControls = (() => {
  const PAGE = { via: "page" }, CORES_KEY = "tres-mc-cores", START_MS = 20000;
  const starting = new Map();               // pool -> until when a runner started here may take to show up

  const STATUS = { running: "Running", starting: "Starting", paused: "Paused", stopping: "Stopping", stopped: "Stopped", completed: "Completed",
    queued: "Queued", staged: "In Stage", ready: "Not started", empty: "No work yet", unreachable: "Unreachable" };
  const WHY = { queued: "a job is waiting to start", staged: "only work held back in Stage is left: move it into the Queue to run it",
    stopping: "its runners leave as soon as their running solves are done", empty: "add work on the Build tab",
    paused: "its runners finish what they run and start nothing new", stopped: "work is left, and nothing is running it",
    completed: "every solve is done", running: "it is running", starting: "it is starting" };

  const el = (tag, text, cls) => {
    const e = document.createElement(tag);
    if (text !== undefined && text !== null) e.textContent = String(text);
    if (cls) e.className = cls;
    return e;
  };
  const set = (e, text) => { if (e.textContent !== text) e.textContent = text; };
  const fmt = n => Number(n || 0).toLocaleString("en-US");
  const many = (n, word) => `${fmt(n)} ${word}${n === 1 ? "" : "s"}`;
  const load = (key, otherwise) => { try { return JSON.parse(localStorage.getItem(key)) ?? otherwise; } catch (e) { return otherwise; } };
  const save = (key, v) => { try { localStorage.setItem(key, JSON.stringify(v)); } catch (e) { /* private window */ } };
  function lasting(s) {
    const m = Math.max(1, Math.round(s / 60));
    return m < 60 ? `${m} min` : m < 2880 ? `${Math.floor(m / 60)} h ${m % 60} min` : `${Math.round(m / 1440)} days`;
  }

  // ---- machines ----
  const machine = name => (tres.state.machines || []).find(m => m.name === name) || { name };
  const label = name => machine(name).label || (name === "local" ? "this machine" : name);
  const can = (name, feature) => (machine(name).features || []).includes(feature);
  const reachable = () => (tres.state.machines || []).filter(m => m.reachable !== false);

  // ---- a pool's status ----
  function statusOf(x) {
    if (x.unreachable) return "unreachable";
    const s = x.status || (x.state === "running" ? "running" : x.state === "stopped" ? "stopped" : "ready");      // older helpers
    const k = tres.refText(x.ref), t = starting.get(k);
    if (t && (x.alive || s === "completed")) starting.delete(k);
    return starting.has(k) && Date.now() < t ? "starting" : s;
  }

  // ---- messages and questions ----
  function say(c, text, bad) { if (c.gone) return; set(c.msg, text || ""); c.msg.classList.toggle("bad", !!bad); }

  /** Do something to a control's pool: its buttons wait, then its message says how it went. */
  async function act(c, doing, f) {
    if (c.busy) return;
    c.busy = true;
    say(c, doing);
    c.paint();
    try { say(c, (await f()) || ""); } catch (e) { say(c, String(e.message || e), true); }
    c.busy = false;
    c.paint();
  }

  function button(text, f, title) {
    const x = el("button", text);
    x.type = "button";
    if (title) x.title = title;
    x.addEventListener("click", f);
    return x;
  }
  function ask(c, ...parts) {
    if (c.gone) return;
    c.ask.replaceChildren(...parts.map(p => (typeof p === "string" ? el("span", p) : p)), button("Cancel", () => unask(c)));
    c.ask.hidden = false;
    say(c, "");
    const first = c.ask.querySelector("input, select, button");
    if (first) first.focus();
  }
  function unask(c) { if (c.gone) return; c.ask.hidden = true; c.ask.replaceChildren(); }
  /** A question's yes: f() reads the answers and returns what to do. */
  const then = (c, text, doing, f) => button(text, () => { const go = f(); unask(c); act(c, doing, go); });

  // ---- the order's switches, and starting ----
  const info = c => tres.poolInfo(c.ref) || {};
  const order = (c, op) => tres.queue.order({ pool: c.ref, op }, PAGE);
  const pause = c => act(c, "…", async () => { await order(c, "pause"); return "Paused: running solves finish, nothing new starts."; });
  const resume = c => act(c, "…", async () => { await order(c, "unpause"); return "Resumed."; });
  const stop = c => act(c, "…", async () => { await order(c, "stop"); return "Stopping: running solves finish first."; });
  /** Lift a pause or a stop, if there is one. */
  const lift = async c => { const t = info(c).tally || {}; if (t.pause || t.stop) await order(c, "unpause"); };
  const cores = () => Math.max(1, Math.round(Number(load(CORES_KEY, 4)) || 4));
  const setCores = v => save(CORES_KEY, Math.max(1, Math.round(Number(v) || 1)));

  async function startRunner(c, anyway) {
    const ref = c.ref, k = tres.refText(ref), n = cores(), until = Date.now() + START_MS;
    starting.set(k, until);                     // from the click: nothing about it changes meanwhile
    c.paint();
    let d;
    try {
      await lift(c);
      d = await tres.runners.start({ pool: ref, cores: n, anyway }, PAGE);
    } catch (e) { starting.delete(k); throw e; }
    for (const ms of [1500, 4000]) setTimeout(() => tresPools.tick(false), ms);
    setTimeout(() => {
      if (starting.get(k) !== until) return;    // it showed up
      starting.delete(k);
      say(c, "The runner left at once: Events, on the Queue tab, say why.", true);
      tresPools.tick(false);
    }, START_MS);
    return `Running on ${many(d.cores, "core")}.`;
  }

  async function run(c) {
    const x = info(c), m = machine(c.ref.machine);
    unask(c);
    if (m.pbs === false) {
      if (x.sent) return ask(c, `Its work was sent to ${x.sent.machine}:${x.sent.name}, to run there. Run it here too?`,
        then(c, "Run it here too", "Starting…", () => () => startRunner(c, true)));
      return act(c, "Starting…", () => startRunner(c, false));
    }
    const ref = c.ref;
    let d;
    await act(c, "Asking for its job limits…", async () => { d = await tres.jobs.list({ pool: ref }); });
    if (!d || c.gone) return;
    if (!d.pbs) return act(c, "Starting…", () => startRunner(c, false));           // an older helper does not say it has no PBS
    const L = d.limits || {}, u = d.usage || {}, live = d.live || [];
    if (live.length) return act(c, "…", async () => { await lift(c); return `It already has ${many(live.length, "job")}: ${live.map(j => j.job || "one being submitted").join(", ")}.`; });
    if (!L.account) return ask(c, "No PBS account is set for this pool: set it in its job limits, on the Queue tab.", button("Job limits", () => { unask(c); c.limits(); }));
    const [h, min, s] = String(L.walltime || "0:0:0").split(":").map(Number);
    const each = ((h || 0) + (min || 0) / 60 + (s || 0) / 3600) * (parseInt(L.select, 10) || 1);
    const n = el("input"), cost = el("span");
    Object.assign(n, { type: "number", min: 1, max: L.max_jobs || 15, value: 1 });
    n.style.width = "52px";
    n.setAttribute("aria-label", "how many jobs");
    const count = () => Math.max(1, Math.round(Number(n.value) || 1));
    const price = () => set(cost, `job${count() === 1 ? "" : "s"}: up to ${(each * count()).toFixed(2)} node hours (${L.walltime} each, ${L.queue}); `
      + `${(u.node_hours || 0).toFixed(2)} of this pool's ${L.node_hour_cap} used.`);
    n.addEventListener("input", price);
    price();
    ask(c, "Submit", n, cost, then(c, "Submit", "Submitting…", () => { const k = count(); return async () => {
      await lift(c);
      const r = await tres.jobs.submit({ pool: ref, count: k }, PAGE);
      return `Submitted ${r.submitted.map(j => j.job).join(", ")}.` + ((r.refused || []).length ? ` Then refused: ${r.refused[0]}` : "");
    }; }));
  }

  // ---- how far it is: a bar coloured by outcome, and the counts ----
  const OUTCOMES = [["solved", "--o-solved"], ["unsolved", "--o-unsolved"], ["timeout", "--o-timeout"], ["invalid", "--o-failed"], ["crash", "--o-failed"]];

  /** Draw a pool's progress into b.meter, b.count and b.outcomes. */
  function progress(b, x) {
    const t = x.tally;
    const n = t ? t.solves : 0;
    b.meter.hidden = b.outcomes.hidden = !n;
    if (!t) set(b.count, x.done != null ? `${fmt(x.done)} done, ${fmt(x.pending)} to go`
      : t === undefined ? `${label(x.ref.machine)}'s helper runs older TRES: its pools are not counted.` : "Its files cannot be read now.");
    else if (!n) set(b.count, "No work yet: add some on the Build tab.");
    else {
      set(b.count, `${fmt(t.finished)} of ${many(n, "solve")} finished (${Math.floor(100 * t.finished / n)}%) · ${many(t.problems, "problem")}, ${many(t.configs, "configuration")}`);
      paintMeter(b, t, n);
    }
  }

  function paintMeter(b, t, n) {
    const parts = OUTCOMES.map(([k, c]) => [k, c, (t.outcomes || {})[k] || 0]);
    const sig = JSON.stringify([parts, n, t.to_run, t.staged, t.again]);
    if (sig === b.meterSig) return;
    b.meterSig = sig;
    const pct = k => `${(100 * k / n).toFixed(k && 100 * k / n < 1 ? 1 : 0)}%`;
    const bar = parts.filter(p => p[2]).map(([k, c, v]) => {
      const seg = el("span");
      seg.style.cssText = `flex: ${v} 0 0; background: var(${c})`;
      seg.title = `${k}: ${fmt(v)} (${pct(v)})`;
      return seg;
    });
    const rest = Math.max(0, n - t.finished);
    if (rest) { const seg = el("span", null, "rest"); seg.style.flex = `${rest} 0 0`; seg.title = `not finished: ${fmt(rest)} (${pct(rest)})`; bar.push(seg); }
    b.meter.replaceChildren(...bar);
    b.meter.setAttribute("role", "img");
    b.meter.setAttribute("aria-label", `${fmt(t.finished)} of ${fmt(n)} finished: ${parts.map(p => `${p[0]} ${p[2]}`).join(", ")}`);
    const item = (k, v, c) => {
      const s = el("span", null, v ? "" : "zero");
      if (c) { const i = el("i"); i.style.background = `var(${c})`; s.append(i); }
      s.append(el("span", `${k} `, "k"), el("strong", fmt(v)));
      return s;
    };
    const waiting = t.to_run - t.staged - t.again;
    b.outcomes.replaceChildren(...parts.map(([k, c, v]) => item(k, v, c)), item("to go", Math.max(0, waiting), "--border"),
      ...(t.staged ? [item("in Stage", t.staged)] : []), ...(t.again ? [item("to run again", t.again)] : []));
  }

  return { PAGE, STATUS, WHY, el, set, fmt, many, load, save, lasting, machine, label, can, reachable, statusOf, say, act, button, ask, unask, then,
    order, pause, resume, stop, cores, setCores, run, progress };
})();
window.tresControls = tresControls;
