"use strict";
// window.tres: the page's commands for the solve pools (plans/frontend.md, "One command layer").
// Buttons, the agent's tools and the checks all call these, so what a person can do the agent
// can do, and the checks see both. Every command:
//   - takes its arguments as one object, and { via } ("page" by default, "agent" for the agent);
//   - is logged in the event log with an explicit actor (the agent's commands await the server,
//     so asAgent(), which only covers synchronous code, cannot be used for them);
//   - sends `via` to the server, which records it with the Unix user.
// Pools are named by machine and key ({machine, key}, or "machine:key"); this page's own helper is
// the machine "local" (/api/m/local/... is the same as /api/...); a hub adds others.
// tres.commands lists every command (area.name), so a check can ask that the agent has a tool
// for each.

const tres = (() => {
  const commands = new Map();                          // "area.name" -> { area, name, doc }
  const listeners = new Map();                         // event name -> [f]
  const POOL_KEY = "tres-pool";                        // the pool chosen last (machine:key)
  const state = { pool: null, pools: [], machines: [], overview: null, helper: null, defaultPool: null };

  function on(name, f) { (listeners.get(name) || listeners.set(name, []).get(name)).push(f); }
  function emit(name, ...args) {
    for (const f of listeners.get(name) || []) {
      try { f(...args); } catch (e) { console.error(e); }   // a view's error never stops the others
    }
  }

  function token() {
    return (window.tresAgent && window.tresAgent.token) || sessionStorage.getItem("tres-token") || "";
  }

  /** A request to the helper; throws an Error (with .status) on failure. */
  async function api(path, { method = "GET", body, signal } = {}) {
    const r = await fetch(path, {
      method, signal,
      headers: Object.assign({ "X-TRES-Token": token() }, body ? { "Content-Type": "application/json" } : {}),
      body: body ? JSON.stringify(body) : undefined,
    });
    let data = null;
    try { data = await r.json(); } catch (e) { data = { error: `HTTP ${r.status}` }; }
    if (!r.ok) {
      const err = new Error((data && data.error) || `HTTP ${r.status}`);
      err.status = r.status;
      throw err;
    }
    return data;
  }

  // ---- pool references ----
  function parseRef(p) {
    if (!p) return state.pool;
    if (typeof p === "object") return p.key ? { machine: p.machine || "local", key: p.key } : state.pool;
    const s = String(p), i = s.indexOf(":");
    return i > 0 ? { machine: s.slice(0, i), key: s.slice(i + 1) } : { machine: "local", key: s };
  }
  const refText = r => (r ? `${r.machine}:${r.key}` : "");
  const sameRef = (a, b) => !!a && !!b && a.machine === b.machine && a.key === b.key;
  function poolPath(r, sub) {
    if (!r) throw new Error("no pool chosen");
    return `/api/m/${encodeURIComponent(r.machine)}/pool/${sub}${sub.includes("?") ? "&" : "?"}pool=${encodeURIComponent(r.key)}`;
  }
  const poolInfo = r => state.pools.find(x => sameRef(x.ref, r)) || null;

  /** Register a command; `fn(args, opts)`. */
  function command(area, name, doc, fn) {
    commands.set(`${area}.${name}`, { area, name, doc });
    return fn;
  }

  /** Log what a command did, by the person or the agent. */
  function log(type, data, via) {
    return logEvent(type, data, { actor: via === "agent" ? "agent" : "user" });
  }

  // ---- pools ----
  const pools = {
    list: command("pools", "list", "Every pool the helper (and a hub's machines) can show, with its state.",
      async () => {
        const d = await api("/api/pools");
        const list = (d.pools || []).map(x => Object.assign({}, x, { ref: { machine: x.machine || "local", key: x.key } }));
        state.pools = list;
        state.machines = d.machines || [{ name: "local", reachable: true }];
        state.defaultPool = d.default ? parseRef(String(d.default).includes(":") ? d.default : `local:${d.default}`) : null;
        return { pools: list, default: refText(state.defaultPool), machines: state.machines };
      }),
    current: () => state.pool,
    choose: command("pools", "choose", "Show this pool on every tab (Mission Control, Queue, ...).",
      async ({ pool } = {}, { via = "page" } = {}) => {
        const r = parseRef(pool);
        if (!r) throw new Error("give a pool (machine:key)");
        if (state.pools.length && !poolInfo(r)) throw new Error(`no pool ${refText(r)}; list_pools shows them`);
        const changed = !sameRef(r, state.pool);
        state.pool = r;
        try { localStorage.setItem(POOL_KEY, refText(r)); } catch (e) { /* private window */ }
        if (changed) {
          const info = poolInfo(r);
          if (via !== "auto") log("pool", { value: refText(r), label: info ? info.name : r.key }, via);   // not the page's own pick
          emit("pool", r);
        }
        return { pool: refText(r), name: (poolInfo(r) || {}).name };
      }),
    /** The pool to show when none is chosen: the last one chosen here, else the helper's default. */
    preferred() {
      let last = null;
      try { last = parseRef(localStorage.getItem(POOL_KEY) || ""); } catch (e) { /* none */ }
      if (last && poolInfo(last)) return last;
      if (state.defaultPool && poolInfo(state.defaultPool)) return state.defaultPool;
      return state.pools.length ? state.pools[0].ref : null;
    },
    overview: command("pools", "overview", "What the dashboard shows: status, outcomes, requests, runners, running solves, next up, events.",
      async ({ pool, since, limit = 15 } = {}) => {
        const r = parseRef(pool);
        return api(poolPath(r, `overview?limit=${limit}` + (since ? `&since=${encodeURIComponent(since)}` : "")));
      }),
    tail: command("pools", "tail", "The live output of a running solve (its runner/slot file), from a byte offset.",
      async ({ pool, file, offset = 0 } = {}) => api(poolPath(parseRef(pool), `tail?file=${encodeURIComponent(file)}&offset=${offset}`))),
    log: command("pools", "log", "The archived output of a finished solve (8+ characters of its attempt id).",
      async ({ pool, attempt } = {}) => api(poolPath(parseRef(pool), `log?attempt=${encodeURIComponent(attempt)}`))),
    report: command("pools", "report", "A saved report's ranking (Markdown).",
      async ({ pool, name, stamp } = {}) => api(poolPath(parseRef(pool), `report?name=${encodeURIComponent(name)}&stamp=${encodeURIComponent(stamp)}`))),
  };

  // ---- the queue: requests, the order, what runs next ----
  const ORDER_OPS = ["first", "park", "unpark", "pause", "unpause", "stop", "clear"];
  const queue = {
    ORDER_OPS,
    order: command("queue", "order", "Change the pool's order: first, park, unpark (with a selector), pause, unpause, stop, clear.",
      async ({ pool, op, selector, name } = {}, { via = "page" } = {}) => {
        const r = parseRef(pool);
        if (!ORDER_OPS.includes(op)) throw new Error(`op must be one of ${ORDER_OPS.join(", ")}`);
        const body = { op, via };
        if (["first", "park", "unpark"].includes(op)) body.selector = selector || {};
        if (name) body.name = name;
        const d = await api(poolPath(r, "priority"), { method: "POST", body });
        log("order", { value: op, change: d.change, version: d.version, pool: refText(r) }, via);
        emit("changed", r);
        return d;
      }),
    next: command("queue", "next", "What runs next, in order (with each attempt's tier and whether it is parked).",
      async ({ pool, limit = 50 } = {}) => api(poolPath(parseRef(pool), `list?limit=${limit}`))),
    history: command("queue", "history", "The versions of the order: who changed what, when, from where.",
      async ({ pool } = {}) => api(poolPath(parseRef(pool), "history"))),
    requests: command("queue", "requests", "The pool's requests (problems x configurations x settings) and their progress.",
      async ({ pool } = {}) => api(poolPath(parseRef(pool), "requests"))),
    sets: command("queue", "sets", "The problem sets this checkout has (problems/sets/*.json).",
      async ({ pool } = {}) => api(poolPath(parseRef(pool), "sets"))),
    add: command("queue", "add", "Add work: a problem set x configurations (\"all\" or a list of option objects) with settings and a tag.",
      async ({ pool, problem_set, configs = "all", tag, time_limit = 20, threads = 1, repeats = 1, again = false, key } = {},
        { via = "page" } = {}) => {
        const r = parseRef(pool);
        const d = await api(poolPath(r, "add"), { method: "POST", body: {
          problem_set, configs, tag, time_limit, threads, repeats, again, via,
          client_key: key || `${via}-${Date.now()}-${Math.random().toString(36).slice(2, 10)}` } });
        log("add", { value: tag, solves: d.solves, new_attempts: d.new_attempts, pool: refText(r) }, via);
        emit("changed", r);
        return d;
      }),
  };

  // ---- the page itself ----
  const page = {
    show: command("page", "show", "Bring a tab forward: home (Mission Control), build, queue, results or graph.",
      ({ tab } = {}, { via = "page" } = {}) => {
        if (!tresShell.TABS.some(t => t.id === tab)) throw new Error(`tab must be one of ${tresShell.TABS.map(t => t.id).join(", ")}`);
        if (via === "agent") asAgent(() => tresShell.show(tab, { via: "agent" }));
        else tresShell.show(tab, { via });
        return { tab, label: tresShell.label(tab) };
      }),
  };

  return { api, state, commands, on, emit, parseRef, refText, sameRef, poolPath, poolInfo, pools, queue, page };
})();
window.tres = tres;

registerEventDescriber("pool", e => `chose the pool ${e.label || e.value} (${e.value})`);
registerEventDescriber("order", e => `changed the order of ${e.pool}: ${e.change || e.value} (now version ${e.version})`);
registerEventDescriber("add", e => `added work to ${e.pool}: tag ${e.value}, ${e.solves} solves (${e.new_attempts} new)`);
