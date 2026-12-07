"use strict";
// Mission Control, the home tab (plans/mission_control.md): every pool, on every machine, in a box
// of its own, and the place to manage them. A box says how its pool is doing (running, paused,
// completed, ...), how far it is (its unique solves, how many finished and how), and where it runs;
// its buttons run, pause, stop, send or delete it. Clicking a box makes its pool the current one and
// opens the Queue. Until the first list of pools arrives the tab only says it is loading. The last
// box always adds a pool, then opens Build on it.
// js/pools.js fetches the list on every refresh (tres.on("pools")); the boxes are updated in place, so
// a refresh never closes a question being answered or takes the keyboard away. Every change goes
// through window.tres, as the agent's tools do. Values from the server are written with textContent,
// never as HTML. window.tresMission exposes the state to the checks.

const tresMission = (() => {
  const $ = id => document.getElementById(id);
  const PAGE = { via: "page" };
  const SORT_KEY = "tres-mc-sort", CORES_KEY = "tres-mc-cores", START_MS = 20000;
  const M = { loaded: false, sort: { by: "run", reverse: false }, boxes: new Map(), undo: null };

  const STATUS = { running: "Running", starting: "Starting", paused: "Paused", stopping: "Stopping", stopped: "Stopped", completed: "Completed",
    queued: "Queued", staged: "In Stage", ready: "Not started", empty: "No work yet", unreachable: "Unreachable" };
  const WHY = { queued: "a job is waiting to start", staged: "only work held back in Stage is left: move it into the Queue to run it",
    stopping: "its runners leave as soon as their running solves are done", empty: "add work on the Build tab",
    paused: "its runners finish what they run and start nothing new", stopped: "work is left, and nothing is running it" };
  const OUTCOMES = [["solved", "--o-solved"], ["unsolved", "--o-unsolved"], ["timeout", "--o-timeout"], ["invalid", "--o-failed"], ["crash", "--o-failed"]];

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

  function ago(time) {
    const s = (Date.now() - Date.parse(time)) / 1000;
    return !isFinite(s) ? "" : s < 60 ? "just now" : s < 3600 ? `${Math.round(s / 60)} min ago` : s < 86400 ? `${Math.round(s / 3600)} h ago`
      : s < 14 * 86400 ? `${many(Math.round(s / 86400), "day")} ago` : time.slice(0, 10);
  }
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
  function statusOf(x, b) {
    if (x.unreachable) return "unreachable";
    const s = x.status || (x.state === "running" ? "running" : x.state === "stopped" ? "stopped" : "ready");      // older helpers
    if (b && b.starting) {
      if (x.alive || s === "completed" || Date.now() > b.starting) b.starting = 0;
      else return "starting";
    }
    return s;
  }

  // ---- order ----
  function sorted(list) {
    const { by, reverse } = M.sort;
    const name = (a, b) => a.name.localeCompare(b.name, undefined, { numeric: true, sensitivity: "base" })
      || tres.refText(a.ref).localeCompare(tres.refText(b.ref));
    // what runs now is the newest, all alike: by the second they would change places at every refresh
    const when = { added: x => x.created || "", run: x => (x.alive ? "2" : x.last_run ? `1${x.last_run}` : `0${x.created || ""}`),
      updated: x => (x.alive ? "2" : `1${x.updated || x.last || ""}`) }[by];
    const out = list.slice().sort(when ? (a, b) => when(b).localeCompare(when(a)) || name(a, b) : name);
    return reverse ? out.reverse() : out;
  }

  function showSort() {
    $("mc-sort").value = M.sort.by;
    const [one, other] = M.sort.by === "name" ? ["A to Z", "Z to A"] : ["newest first", "oldest first"];
    $("mc-reverse").textContent = `⇅ ${M.sort.reverse ? other : one}`;
    $("mc-reverse").setAttribute("aria-pressed", String(M.sort.reverse));
  }

  function setSort(by, reverse) {
    M.sort = { by, reverse };
    save(SORT_KEY, M.sort);
    showSort();
    render({ reorder: true });
  }

  // ---- messages: a pool's own in its box, the tab's above the boxes ----
  function say(b, text, bad) { set(b.msg, text || ""); b.msg.classList.toggle("bad", !!bad); }

  function note(text, { bad = false, undo = null } = {}) {
    M.undo = undo;
    $("mc-notes").hidden = !text;
    set($("mc-note"), text || "");
    $("mc-note").classList.toggle("bad", bad);
    $("mc-undo").hidden = !undo;
  }

  /** Do something to a box's pool: its buttons wait, then its message says how it went. */
  async function act(b, doing, f) {
    if (b.busy) return;
    b.busy = true;
    say(b, doing);
    paintActions(b);
    try { say(b, (await f()) || ""); } catch (e) { say(b, String(e.message || e), true); }
    b.busy = false;
    const x = tres.poolInfo(b.ref);
    if (x) paint(b, x);
  }

  // ---- questions, inside the box ----
  function ask(b, ...parts) {
    b.ask.replaceChildren(...parts.map(p => (typeof p === "string" ? el("span", p) : p)), button("Cancel", () => unask(b)));
    b.ask.hidden = false;
    say(b, "");
    const first = b.ask.querySelector("input, select, button");
    if (first) first.focus();
  }
  function unask(b) { b.ask.hidden = true; b.ask.replaceChildren(); }
  function button(text, f, title) {
    const x = el("button", text);
    x.type = "button";
    if (title) x.title = title;
    x.addEventListener("click", f);
    return x;
  }
  const then = (b, text, doing, f) => button(text, () => { const go = f(); unask(b); act(b, doing, go); });

  // ---- what the buttons do ----
  const info = b => tres.poolInfo(b.ref) || {};
  const order = (b, op) => tres.queue.order({ pool: b.ref, op }, PAGE);
  /** Lift a pause or a stop, if there is one. */
  const lift = async b => { const t = info(b).tally || {}; if (t.pause || t.stop) await order(b, "unpause"); };
  const cores = () => Math.max(1, Math.round(Number(load(CORES_KEY, 4)) || 4));

  async function startRunner(b, anyway) {
    await lift(b);
    const d = await tres.runners.start({ pool: b.ref, cores: cores(), anyway }, PAGE);
    b.starting = Date.now() + START_MS;
    for (const ms of [1500, 4000]) setTimeout(() => tresPools.tick(false), ms);
    setTimeout(() => {
      if (!b.starting) return;                  // it showed up
      b.starting = 0;
      say(b, "The runner left at once: Events, on the Queue tab, say why.", true);
      tresPools.tick(false);
    }, START_MS);
    return `Running on ${many(d.cores, "core")}.`;
  }

  async function run(b) {
    const x = info(b), m = machine(b.ref.machine);
    unask(b);
    if (m.pbs === false) {
      if (x.sent) return ask(b, `Its work was sent to ${x.sent.machine}:${x.sent.name}, to run there. Run it here too?`,
        then(b, "Run it here too", "Starting…", () => () => startRunner(b, true)));
      return act(b, "Starting…", () => startRunner(b, false));
    }
    let d;
    await act(b, "Asking for its job limits…", async () => { d = await tres.jobs.list({ pool: b.ref }); });
    if (!d) return;
    if (!d.pbs) return act(b, "Starting…", () => startRunner(b, false));           // an older helper does not say it has no PBS
    const L = d.limits || {}, u = d.usage || {}, live = d.live || [];
    if (live.length) return act(b, "…", async () => { await lift(b); return `It already has ${many(live.length, "job")}: ${live.map(j => j.job || "one being submitted").join(", ")}.`; });
    if (!L.account) return ask(b, "No PBS account is set for this pool. Set it on the Queue tab: Runners and jobs, Job limits.", button("Open Queue", () => open(b.ref)));
    const [h, min, s] = String(L.walltime || "0:0:0").split(":").map(Number);
    const each = ((h || 0) + (min || 0) / 60 + (s || 0) / 3600) * (parseInt(L.select, 10) || 1);
    const n = el("input");
    Object.assign(n, { type: "number", min: 1, max: L.max_jobs || 15, value: 1 });
    n.style.width = "52px";
    n.setAttribute("aria-label", "how many jobs");
    const cost = el("span");
    const count = () => Math.max(1, Math.round(Number(n.value) || 1));
    const price = () => set(cost, `job${count() === 1 ? "" : "s"}: up to ${(each * count()).toFixed(2)} node hours (${L.walltime} each, ${L.queue}); `
      + `${(u.node_hours || 0).toFixed(2)} of this pool's ${L.node_hour_cap} used.`);
    n.addEventListener("input", price);
    price();
    ask(b, "Submit", n, cost, then(b, "Submit", "Submitting…", () => { const k = count(); return async () => {
      await lift(b);
      const r = await tres.jobs.submit({ pool: b.ref, count: k }, PAGE);
      return `Submitted ${r.submitted.map(j => j.job).join(", ")}.` + ((r.refused || []).length ? ` Then refused: ${r.refused[0]}` : "");
    }; }));
  }

  function send(b) {
    const x = info(b), to = el("select"), name = el("input");
    to.setAttribute("aria-label", "the machine to send it to");
    for (const m of others(x)) { const o = el("option", label(m.name)); o.value = m.name; to.append(o); }
    name.value = x.name;
    name.size = 18;
    name.setAttribute("aria-label", "the pool's name there");
    ask(b, "Send its work (requests and order, not results) to", to, "as", name, then(b, "Send", "Sending…", () => {
      const a = { pool: b.ref, to: to.value, name: name.value.trim() || undefined };
      return async () => {
        const d = await tres.pools.send(a, PAGE);
        return `Sent to ${label(d.machine)}: ${d.name}, ${many(d.requests, "new request")}, ${many(d.solves, "solve")}`
          + `${d.problems_pushed ? `; ${many(d.problems_pushed, "problem file")} pushed` : ""}. Run it from its box there.`;
      };
    }));
  }

  function remove(b) {
    const x = info(b), n = (x.tally || {}).finished || 0, whose = tres.others(x.by, x.ref);
    ask(b, `Move ${x.name} to the trash?${n ? ` Its ${many(n, "result")} ${n === 1 ? "goes" : "go"} with it;` : ""} nothing is erased.`
      + `${x.shared ? ` It is shared with your group${whose ? ` and was made by ${whose}` : ""}.` : ""}`,
    then(b, "Move to trash", "Deleting…", () => async () => {
      const cur = tres.sameRef(b.ref, tres.pools.current());
      const d = await tres.pools.trash({ pool: b.ref }, PAGE);
      note(`Moved ${d.name} to the trash.`, { undo: { machine: d.machine, trash: d.trash, name: d.name, cur } });
    }));
  }

  async function undo() {
    const u = M.undo;
    if (!u) return;
    note(`Bringing ${u.name} back…`);
    try {
      const d = await tres.pools.restore({ machine: u.machine, trash: u.trash }, PAGE);
      if (u.cur) await tres.pools.choose({ pool: d.pool }, { via: "auto" });
      note(`${u.name} is back.`);
    } catch (e) { note(String(e.message || e), { bad: true, undo: u }); }
  }

  const others = x => reachable().filter(m => m.name !== x.ref.machine && (m.features || []).includes("send"));

  /** The buttons that apply to a pool now: [name, text, what it does, {title, off}]; null is a gap. */
  function actions(b, x) {
    const s = statusOf(x, b), out = [], t = x.tally;
    const add = (name, text, f, opts = {}) => out.push([name, text, f, opts]);
    if (s === "unreachable") return out;
    const told = (op, text) => () => act(b, "…", async () => { await order(b, op); return text; });
    if (["ready", "stopped", "staged"].includes(s) || (s === "paused" && !x.alive))
      add("run", machine(x.ref.machine).pbs === false ? "Run" : "Run…", () => run(b),
        t && t.to_run - t.staged <= 0 ? { off: true, title: WHY.staged } : {});
    if (s === "stopping" || (s === "paused" && x.alive)) add("resume", "Resume", told("unpause", "Resumed."));
    if (s === "running" || s === "queued") add("pause", "Pause", told("pause", "Paused: running solves finish, nothing new starts."));
    if (["running", "starting", "queued"].includes(s) || (s === "paused" && x.alive))
      add("stop", "Stop", told("stop", "Stopping: running solves finish first."));
    if (s === "empty") add("work", "Add work", () => goBuild(b.ref));
    out.push(null);
    if (t && t.solves && others(x).length) add("send", "Send…", () => send(b), { title: "its work to another machine, to run there" });
    add("delete", "Delete…", () => remove(b), can(x.ref.machine, "pool-trash") ? { title: "to the trash: it can come back" }
      : { off: true, title: `${label(x.ref.machine)}'s helper runs older TRES` });
    return out;
  }

  function paintActions(b) {
    const x = tres.poolInfo(b.ref);
    if (!x) return;
    const list = actions(b, x), sig = JSON.stringify([list.map(a => a && [a[0], a[1], a[3]]), b.busy]);
    if (sig === b.sig) return;                          // the same buttons: left alone (and the focus on them)
    b.sig = sig;
    b.acts.hidden = list.length < 1;
    b.acts.replaceChildren(...list.flatMap(a => {
      if (!a) return [el("span", null, "gap")];
      const x1 = button(a[1], a[2], a[3].title);
      x1.dataset.act = a[0];
      x1.disabled = !!a[3].off || !!b.busy;
      if (a[0] !== "run" || a[3].off || machine(b.ref.machine).pbs !== false) return [x1];
      const n = el("input"), lab = el("label", "on ");
      Object.assign(n, { type: "number", min: 1, value: cores() });
      n.style.width = "52px";
      n.dataset.cores = "";
      n.addEventListener("change", () => { save(CORES_KEY, Math.max(1, Math.round(Number(n.value) || 1))); });
      lab.append(n, document.createTextNode(" cores"));
      return [x1, lab];
    }));
  }

  // ---- a box ----
  function makeBox(ref) {
    const b = { ref, sig: "", busy: false, starting: 0 };
    const part = (name, tag, cls) => (b[name] = el(tag, null, cls));
    part("el", "article", "mc-box").dataset.pool = tres.refText(ref);
    const top = el("div", null, "mc-top");
    part("name", "button", "mc-name").type = "button";
    b.name.title = "Open it on the Queue tab";
    top.append(b.name, part("cur", "span", "mc-tag"), part("status", "span", "mc-status"));
    b.cur.textContent = "current pool";
    b.el.append(top, part("where", "div", "mc-where"), part("meter", "div", "mc-meter"), part("count", "div", "mc-count"),
      part("outcomes", "div", "mc-outcomes"), part("acts", "div", "mc-acts"), part("ask", "div", "mc-ask"), part("msg", "div", "mc-msg"));
    b.ask.hidden = true;
    b.msg.setAttribute("aria-live", "polite");
    b.name.addEventListener("click", () => open(b.ref));
    b.el.addEventListener("click", ev => {
      if (ev.target.closest("button, input, select, label, .mc-ask, .mc-acts") || String(window.getSelection())) return;
      open(b.ref);
    });
    return b;
  }

  function paint(b, x) {
    const s = statusOf(x, b), t = x.tally, live = s === "running" || s === "starting";
    b.el.classList.toggle("current", tres.sameRef(x.ref, tres.pools.current()));
    b.el.classList.toggle("away", s === "unreachable");
    b.cur.hidden = !tres.sameRef(x.ref, tres.pools.current());
    set(b.name, x.name);
    set(b.status, STATUS[s] || s);
    b.status.className = `mc-status s-${s}`;
    b.status.title = s === "unreachable" ? machine(x.ref.machine).error || "" : WHY[s] || "";
    set(b.where, [label(x.ref.machine), x.alive ? many(x.alive, "runner") : s === "queued" ? many(x.jobs, "job") : "",
      x.last_run ? (x.alive && live ? "running now" : `last run ${ago(x.last_run)}`) : `added ${ago(x.created)}`,
      x.eta_s ? `about ${lasting(x.eta_s)} left` : "", x.sent ? `work sent to ${x.sent.machine}` : "", x.shared ? "shared" : ""].filter(Boolean).join(" · "));
    const n = t ? t.solves : 0;
    b.meter.hidden = b.outcomes.hidden = !n;
    if (!t) set(b.count, x.done != null ? `${fmt(x.done)} done, ${fmt(x.pending)} to go`
      : t === undefined ? `${label(x.ref.machine)}'s helper runs older TRES: its pools are not counted.` : "Its files cannot be read now.");
    else if (!n) set(b.count, "No work yet: add some on the Build tab.");
    else {
      set(b.count, `${fmt(t.finished)} of ${many(n, "solve")} finished (${Math.floor(100 * t.finished / n)}%) · ${many(t.problems, "problem")}, ${many(t.configs, "configuration")}`);
      paintMeter(b, t, n);
    }
    paintActions(b);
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

  // ---- the tab ----
  function render({ reorder = false } = {}) {
    $("mc-loading").hidden = M.loaded;
    $("mc").hidden = !M.loaded;
    if (!M.loaded) return;
    const list = sorted(tres.state.pools), box = $("mc-pools"), keys = new Set(list.map(x => tres.refText(x.ref)));
    for (const [k, b] of M.boxes) if (!keys.has(k)) { b.el.remove(); M.boxes.delete(k); }
    for (const x of list) {
      const k = tres.refText(x.ref);
      let b = M.boxes.get(k);
      if (!b) { b = makeBox(x.ref); M.boxes.set(k, b); box.append(b.el); }
      paint(b, x);
    }
    // a new order waits while a question is open or something in the boxes has the keyboard
    const held = !reorder && ([...M.boxes.values()].some(b => !b.ask.hidden) || box.contains(document.activeElement));
    const want = list.map(x => M.boxes.get(tres.refText(x.ref)).el);
    if (!held && want.some((e, i) => box.children[i] !== e)) box.append(...want);
    $("mc-none").hidden = !!list.length;
    $("mc-sorting").hidden = !list.length;
    const down = (tres.state.machines || []).filter(m => m.reachable === false);
    set($("mc-machines"), down.map(m => `${m.name} cannot be reached: ${m.error || "no answer"}`).join(" · "));
  }

  /** A box clicked: its pool is the current one now, on the Queue tab. */
  async function open(ref) {
    const x = tres.poolInfo(ref);
    if (!x) return;
    if (x.unreachable) return note(`${x.name} is on ${label(ref.machine)}, which cannot be reached now.`, { bad: true });
    try {
      await tres.pools.choose({ pool: ref }, PAGE);
      tresPools.render();
      tresShell.show("queue", { via: "card" });
    } catch (e) { note(String(e.message || e), { bad: true }); }
  }

  async function goBuild(ref) {
    await tres.pools.choose({ pool: ref }, PAGE);
    tresPools.render();
    tresShell.show("build", { via: "card" });
  }

  // ---- add a pool ----
  function addNote(text, bad) { set($("mc-add-note"), text || ""); $("mc-add-note").classList.toggle("bad", !!bad); }

  function openAdd(on) {
    $("mc-add-open").hidden = on;
    $("mc-add-form").hidden = !on;
    addNote("");
    if (!on) return;
    const where = $("mc-add-where"), ms = reachable();
    where.replaceChildren(...ms.map(m => { const o = el("option", label(m.name)); o.value = m.name; return o; }));
    where.value = (ms.find(m => m.name === "local") || ms[0] || {}).name || "";
    $("mc-add-name").value = "";
    $("mc-add-name").focus();
  }

  async function addPool(ev) {
    ev.preventDefault();
    const name = $("mc-add-name").value.trim(), go = $("mc-add-go"), where = $("mc-add-where").value;
    if (!/^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$/.test(name))
      return addNote(name ? "A name is letters, digits, . _ - (starting with a letter or digit)." : "Give it a name.", true);
    if (go.disabled) return;
    go.disabled = true;
    addNote(`Adding it on ${label(where)}…`);
    try {
      await tres.pools.create({ name, machine: where }, PAGE);      // it is the current pool now
      openAdd(false);
      tresPools.render();
      tresShell.show("build", { via: "card" });
    } catch (e) { addNote(String(e.message || e), true); }
    go.disabled = false;
  }

  function start() {
    if (!$("mc-pools")) return;
    const s = load(SORT_KEY, null);
    if (s && ["run", "updated", "added", "name"].includes(s.by)) M.sort = { by: s.by, reverse: !!s.reverse };
    showSort();
    $("mc-sort").addEventListener("change", ev => setSort(ev.target.value, M.sort.reverse));
    $("mc-reverse").addEventListener("click", () => setSort(M.sort.by, !M.sort.reverse));
    $("mc-undo").addEventListener("click", undo);
    $("mc-add-open").addEventListener("click", () => openAdd(true));
    $("mc-add-cancel").addEventListener("click", () => openAdd(false));
    $("mc-add-form").addEventListener("submit", addPool);
    $("mc-add-form").addEventListener("keydown", ev => { if (ev.key === "Escape") openAdd(false); });
    tres.on("pools", () => { M.loaded = true; render(); });
    tres.on("pool", () => render());
    tres.on("helper", up => { if (!M.loaded) set($("mc-loading"), up ? "Loading pools…" : "No pools to show: the TRES helper is not answering."); });
    tresShell.onShow("home", () => render({ reorder: true }));
    render();
  }

  return Object.assign(M, { start, render, sorted, setSort, statusOf, open, openAdd, undo, ago, box: k => M.boxes.get(k) });
})();
window.tresMission = tresMission;
window.addEventListener("load", () => tresMission.start());
