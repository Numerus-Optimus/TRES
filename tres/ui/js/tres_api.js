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

  /** Who did it, as the page says it: "you" for the user the pool's machine's helper runs as,
   *  else their name (collaborators share pools); others(): only someone else's name, or "". */
  function who(user, ref) {
    if (!user) return "";
    const m = state.machines.find(x => x.name === ((ref || state.pool || {}).machine || "local"));
    return m && m.user === user ? "you" : String(user);
  }
  const others = (user, ref) => (who(user, ref) === "you" ? "" : who(user, ref));

  function on(name, f) { (listeners.get(name) || listeners.set(name, []).get(name)).push(f); }
  function emit(name, ...args) {
    for (const f of listeners.get(name) || []) {
      try { f(...args); } catch (e) { console.error(e); }   // a view's error never stops the others
    }
  }

  function token() {
    return (window.tresAgent && window.tresAgent.token) || sessionStorage.getItem("tres-token") || "";
  }

  /** A request to the helper; throws an Error (with .status, and the answer as .data) on failure. */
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
      err.data = data;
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

  /** Register a command; `fn(args, opts)`. people: a person's command only (the job limits): no
   *  agent tool, and the server refuses it via "agent". */
  function command(area, name, doc, fn, { people = false } = {}) {
    commands.set(`${area}.${name}`, { area, name, doc, people });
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
    choose: command("pools", "choose", "Make this the current pool: the one Build, Queue and Results show.",
      async ({ pool } = {}, { via = "page" } = {}) => {
        const r = parseRef(pool);
        if (!r) throw new Error("give a pool (machine:key)");
        if (state.pools.length && !poolInfo(r)) throw new Error(`no pool ${refText(r)}; list_pools shows them`);
        const changed = !sameRef(r, state.pool);
        if (changed) state.pool = r;             // (the same one again is no news to the views)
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
    create: command("pools", "create", "Create a pool on a machine (default: the chosen pool's; in a project folder it is shared with the project's group), then choose it.",
      async ({ name, machine } = {}, { via = "page" } = {}) => {
        const m = machine || (state.pool && state.pool.machine) || "local";
        const d = await api(`/api/m/${encodeURIComponent(m)}/pools`, { method: "POST", body: { name, via } });
        log("create", { value: d.name, pool: `${m}:${d.key}`, shared: d.shared }, via);
        await pools.list();
        await pools.choose({ pool: `${m}:${d.key}` }, { via: via === "agent" ? "agent" : "auto" });
        emit("changed", { machine: m, key: d.key });
        return d;
      }),
    send: command("pools", "send", "Send a pool's work (requests, order; never results) to another machine, to run there: a new pool of the same name there (or the one it was sent to before). The pool stays here, marked sent.",
      async ({ pool, to, name } = {}, { via = "page" } = {}) => {
        const r = parseRef(pool);
        if (!r) throw new Error("no pool chosen");
        if (!to) throw new Error("give the machine to send it to (list_pools names them)");
        const d = await api("/api/hub/send-pool", { method: "POST", body: { pool: refText(r), to, name: name || undefined, via } });
        log("send", { value: d.name, from: refText(r), to: d.to, requests: d.requests, solves: d.solves, created: d.created,
          pushed: d.problems_pushed }, via);
        await pools.list();
        emit("changed", r);
        return d;
      }),
    trash: command("pools", "trash", "Delete a pool (named, never the chosen one by default): its whole folder moves to the trash beside it; nothing is erased, and restore brings it back. Refused while a runner or a job uses it.",
      async ({ pool, name } = {}, { via = "page" } = {}) => {
        const r = pool ? parseRef(pool) : null, info = r && poolInfo(r);
        if (!info) throw new Error("say which pool to delete (machine:key)");
        if (name !== undefined && name !== info.name) throw new Error(`${refText(r)} is called ${info.name}, not ${name}`);
        const d = await api(`/api/m/${encodeURIComponent(r.machine)}/pools/trash`, { method: "POST", body: { key: r.key, name: info.name, via } });
        log("delete", { value: info.name, pool: refText(r) }, via);
        await pools.list();
        emit("changed", r);
        return { name: d.name, machine: r.machine, trash: d.trash, path: d.path };
      }),
    restore: command("pools", "restore", "Bring a deleted pool back from the trash, as it was (machine and trash: what deleting it returned).",
      async ({ machine = "local", trash } = {}, { via = "page" } = {}) => {
        const d = await api(`/api/m/${encodeURIComponent(machine)}/pools/restore`, { method: "POST", body: { trash, via } });
        log("restore", { value: d.name, pool: `${machine}:${d.key}` }, via);
        await pools.list();
        emit("changed", { machine, key: d.key });
        return { name: d.name, pool: `${machine}:${d.key}` };
      }),
  };

  // ---- the queue: the board (Stage, Queue, Completed), moves, running again, the big switches ----
  const ORDER_OPS = ["pause", "unpause", "stop", "clear"];
  const ckey = (key, via) => key || `${via}-${Date.now()}-${Math.random().toString(36).slice(2, 10)}`;
  const nSkipped = d => Object.values((d && (d.skipped || d.refused)) || {}).reduce((t, x) => t + (x || []).length, 0);
  const queue = {
    ORDER_OPS,
    board: command("queue", "board", "The Queue board: Stage (held back), Queue (in the order runners take them; running ones first) and Completed (newest first): a page of solve cards per column, each column's count, a filter (words in the problem, configuration, tags, id, outcome).",
      async ({ pool, columns, filter, limit = 100, offsets = {} } = {}) => api(poolPath(parseRef(pool), `board?${qs({
        columns: Array.isArray(columns) ? columns.join(",") : columns, filter, limit,
        offset_stage: offsets.stage, offset_queue: offsets.queue, offset_completed: offsets.completed })}`))),
    move: command("queue", "move", "Move solves (ids, or a selection: column, filter, selector) into the Queue (position top, bottom or natural; or before/after solves, nearest first) or to Stage. Running solves are never moved.",
      async ({ pool, solves, select, to, position, before, after, key } = {}, { via = "page" } = {}) => {
        const r = parseRef(pool);
        const d = await api(poolPath(r, "board-move"), { method: "POST", body: { solves, select, to, position, before, after, via,
          client_key: ckey(key, via) } });
        log("move", { value: d.moved, to, change: d.change, version: d.version, skipped: nSkipped(d), pool: refText(r) }, via);
        emit("changed", r);
        return d;
      }),
    rerun: command("queue", "rerun", "Run finished solves (ids, or a selection of Completed) again, each exactly, in a new round: at the top of the Queue (or a position, or before/after solves) or held in Stage.",
      async ({ pool, solves, select, to = "queue", position, before, after, key } = {}, { via = "page" } = {}) => {
        const r = parseRef(pool);
        const d = await api(poolPath(r, "board-rerun"), { method: "POST", body: { solves, select, to, position, before, after, via,
          client_key: ckey(key, via) } });
        log("rerun", { value: d.solves, to, requests: (d.requests || []).length, skipped: nSkipped(d), pool: refText(r) }, via);
        emit("changed", r);
        return d;
      }),
    order: command("queue", "order", "The pool's big switches: pause (runners finish what they run, start nothing), unpause (also lifts stop), stop (runners stop as soon as they can), clear (forget the manual order and the command line's rules; Stage stays).",
      async ({ pool, op } = {}, { via = "page" } = {}) => {
        const r = parseRef(pool);
        if (!ORDER_OPS.includes(op)) throw new Error(`op must be one of ${ORDER_OPS.join(", ")}`);
        const d = await api(poolPath(r, "priority"), { method: "POST", body: { op, via } });
        log("order", { value: op, change: d.change, version: d.version, pool: refText(r) }, via);
        emit("changed", r);
        return d;
      }),
    history: command("queue", "history", "The versions of the order: who changed what, when, from where.",
      async ({ pool } = {}) => api(poolPath(parseRef(pool), "history"))),
    requests: command("queue", "requests", "The pool's requests (problems x configurations x settings, or solves run again) and their progress.",
      async ({ pool } = {}) => api(poolPath(parseRef(pool), "requests"))),
  };

  // ---- Build: problems x configurations x settings -> a pool ----
  /** The configs for a machine whose helper runs older TRES (no "config-options"): the older
   *  matrix/fixed shape when the spec fits it (the six ingredients, other rows single-valued, no
   *  ranges, nothing merged); otherwise say to update it. */
  function configsFor(r, configs) {
    const m = state.machines.find(x => x.name === (r || {}).machine);
    if (!m || (m.features || []).includes("config-options") || !configs || typeof configs !== "object" || Array.isArray(configs)
        || !("options" in configs)) return configs;
    const ings = ["constraint_relaxation_strategy", "inequality_handling_method", "hessian_model", "inertia_correction_strategy",
      "globalization_mechanism", "globalization_strategy"];
    const o = configs.options || {}, fixed = {}, matrix = {};
    const bad = () => { throw new Error(`${r.machine}'s helper runs older TRES: it builds only the six ingredients and fixed options (push the code there first)`); };
    if (Object.keys(configs.inactive || {}).length) bad();
    for (const [k, v] of Object.entries(o)) {
      if (v.range) bad();
      if (ings.includes(k)) matrix[k] = v.values;
      else if (Array.isArray(v.values) && v.values.length === 1) fixed[k] = String(v.values[0]);
      else bad();
    }
    if (!ings.every(k => k in matrix)) bad();
    return { matrix, fixed, list: configs.list || [], include_deferred: !!configs.include_deferred };
  }

  /** The tag of work added without one: build-<date>-<time>, to the minute (the helper writes the
   *  same when a body has none: pool_api.default_tag). */
  function defaultTag(d = new Date()) {
    const z = n => String(n).padStart(2, "0");
    return `build-${d.getFullYear()}${z(d.getMonth() + 1)}${z(d.getDate())}-${z(d.getHours())}${z(d.getMinutes())}`;
  }

  /** A Build spec ({problems, configs, settings}) as the body of POST add. */
  function addBody(spec) {
    const p = (spec && spec.problems) || {}, st = (spec && spec.settings) || {};
    const problems = Array.isArray(p.paths) ? Object.assign({ paths: p.paths }, p.set ? { set: p.set } : {})   // (set: the estimate's figure, if all are in it)
      : Array.isArray(p.names) ? { set: p.set, names: p.names }
      : p.filters ? { set: p.set, filters: p.filters } : { set: p.set };
    return { problems, configs: configsFor(state.pool, (spec && spec.configs) || "all"), time_limit: st.time_limit ?? 20, threads: st.threads ?? 1,
      repeats: st.repeats ?? 1, again: !!st.again, tag: st.tag || defaultTag() };
  }
  const form = () => (window.tresBuild ? tresBuild.spec() : null);
  // the library of the machine the work goes to (its problem files, its UNO)
  const lib = what => `/api/m/${encodeURIComponent((state.pool && state.pool.machine) || "local")}/library/${what}`;
  const build = {
    addBody,
    defaultTag,
    sets: command("build", "sets", "The problem sets (problems/sets/*.json): name, description, how many problems, how many are on this machine.",
      async () => api(lib("sets"))),
    problems: command("build", "problems", "A problem set's problems: name, variables, constraints, CUTE class, best known objective, in UNO's benchmark subset, file here.",
      async ({ set } = {}) => api(lib(`problems?set=${encodeURIComponent(set || "")}`))),
    space: command("build", "space", "The configuration space: the six ingredients and their values, every UNO option (whether Build may vary it), the options each preset sets (Build runs no presets: rebuild one from them), the deferred combinations, counts and limits; and the default selection.",
      async () => api(lib("space"))),
    form: command("build", "form", "What the Build form says now (problems, configurations, settings).",
      async () => { if (window.tresBuild) await tresBuild.ensure(); return form(); }),
    fill: command("build", "fill", "Set the Build form, whole or in part: problems {set, names | paths | null = all}, configs {options, list, include_deferred, inactive}, settings {time_limit, threads, repeats, again, tag}.",
      async (part = {}, { via = "page" } = {}) => tresBuild.fill(part, via)),
    preview: command("build", "preview", "Dry run: what adding this work (the form, or a spec) to a pool would do: new solves, already done or pending, left out, files missing, an estimate.",
      async ({ pool, spec } = {}) => {
        const r = parseRef(pool), sp = spec || (await build.form());
        return api(poolPath(r, "add"), { method: "POST", body: Object.assign(addBody(sp), { dry_run: true }) });
      }),
    add: command("build", "add", "Add the work (the form, or a spec) to a pool, with a tag: to the Queue (runners start it by themselves) or to Stage (held until moved into the Queue).",
      // accept: the worst-case node hours a person has agreed to (over 100, the helper asks: err.data.worst)
      async ({ pool, spec, key, to = "queue", accept } = {}, { via = "page" } = {}) => {
        const r = parseRef(pool), sp = spec || (await build.form());
        if (!r) throw new Error("no pool to add the work to: add one on Mission Control");
        if (!["queue", "stage"].includes(to)) throw new Error("to is stage or queue");
        const m = state.machines.find(x => x.name === r.machine);
        if (to === "stage" && m && m.reachable !== false && !(m.features || []).includes("stage"))
          throw new Error(`${r.machine}'s helper runs older TRES: it cannot hold work in Stage (push the code there first)`);
        const d = await api(poolPath(r, "add"), { method: "POST", body: Object.assign(addBody(sp), { via, to,
          accept_node_hours: via === "page" ? accept : undefined, client_key: ckey(key, via) }) });
        if (to === "stage" && d.to !== "stage") throw new Error(`${r.machine} added the work to the Queue, not Stage (its helper runs older TRES)`);
        log("add", { value: (sp.settings || {}).tag, solves: d.solves, new_attempts: d.new_attempts, to: d.to || "queue", pool: refText(r) }, via);
        emit("changed", r);
        return d;
      }),
    pushMissing: command("build", "push_missing", "Send problem files a far machine is missing (its dry run lists them) from this machine, through the user's ssh connection.",
      async ({ machine, paths } = {}, { via = "page" } = {}) => {
        const m = machine || (state.pool && state.pool.machine);
        if (!m || m === "local") throw new Error("the chosen pool is on this machine: nothing to push");
        const d = await api("/api/hub/push-problems", { method: "POST", body: { machine: m, paths } });
        log("push", { value: `${d.files} problem file(s)`, machine: m }, via);
        return d;
      }),
    selections: command("build", "selections", "The saved Build selections (names).", async () => api("/api/selections")),
    save: command("build", "save", "Save the form (or a spec) as a named selection (the user's, on the machine serving the page).",
      async ({ name, spec } = {}, { via = "page" } = {}) => {
        const d = await api("/api/selections", { method: "POST", body: { name, spec: spec || (await build.form()) } });
        log("selection", { value: "saved", name }, via);
        return d;
      }),
    load: command("build", "load", "Load a saved selection into the Build form.",
      async ({ name } = {}, { via = "page" } = {}) => {
        const d = await api(`/api/selections?name=${encodeURIComponent(name || "")}`);
        log("selection", { value: "loaded", name }, via);
        return tresBuild.fill(d.spec, via === "agent" ? "agent" : "auto");
      }),
    remove: command("build", "remove", "Delete a saved selection.",
      async ({ name } = {}, { via = "page" } = {}) => {
        const d = await api("/api/selections/delete", { method: "POST", body: { name } });
        log("selection", { value: "deleted", name }, via);
        return d;
      }),
    vary: command("build", "vary", "Add UNO options to Build's configurations as rows to vary (discrete: every value; numeric: its default, ready for a range), or {option: values or a range}; remove takes rows out. Opens Build's Configurations there (for a person).",
      async ({ options = [], remove = [] } = {}, { via = "page" } = {}) => {
        const list = Array.isArray(options) ? options : Object.entries(options).map(([k, v]) => ({ [k]: v }));
        const d = await tresBuild.vary(list, via, { remove });
        log("build-vary", { added: d.added, refused: d.refused.map(x => x.option), removed: d.removed }, via);
        return d;
      }),
    showOnGraph: command("build", "show_on_graph", "Show the configurations on the option graph: the rows' options highlighted, each labelled with how many values it takes (×N); or, with option, that option focused, so the panel shows when UNO reads it (why it is ignored).",
      async ({ spec, option } = {}, { via = "page" } = {}) => {
        if (option) {
          if (!byId.has(option)) throw new Error(`${option} is not on the graph`);
          if (via === "agent") return tresGraph.focus(option);
          tresShell.show("graph", { via: "build" });
          setFocus(option, { center: true, via: "build" });
          logEvent("build-why", { option }, { actor: "user" });
          return { ok: true, focus: option };
        }
        if (window.tresBuild) await tresBuild.ensure();
        const sp = spec || (await build.form());
        const c = window.tresBuild ? tresBuild.normalizeConfigs((sp && sp.configs) || "all") : ((sp && sp.configs) || {});
        const labels = {};
        for (const [k, v] of Object.entries(c.options || {})) {        // how many values each row takes
          if (!byId.has(k)) continue;
          const meta = window.tresBuild ? tresBuild.optMeta(k) : null;
          const n = v.range ? Number(v.n) : v.values === "all" ? ((meta && meta.values) || []).length : (v.values || []).length;
          labels[k] = n ? `×${n}` : "";
        }
        const ids = Object.keys(labels).slice(0, 40);
        if (!ids.length) throw new Error("no option of the form is on the graph");
        const lab = Object.fromEntries(ids.filter(id => labels[id]).map(id => [id, labels[id]]));
        if (via === "agent") return tresGraph.highlight(ids, Object.assign({ mode: "only" }, Object.keys(lab).length ? { labels: lab } : {}));
        tresShell.show("graph", { via: "build" });                 // a person's click: their own highlight
        const gs = window.tresPage.state;                          // the graph's state (not window.tres's)
        gs.focus = null;
        gs.highlight = { ids, mode: "only", labels: Object.keys(lab).length ? lab : null };
        revealNodes(ids);
        logEvent("build-graph", { ids }, { actor: "user" });
        writeHash();
        update({ layout: "settle" });
        return { ok: true, ids, labels: lab };
      }),
  };

  // ---- runners on this machine; PBS jobs (plans/frontend.md, "Runners and jobs") ----
  const runners = {
    start: command("runners", "start", "Start a runner on this machine, with N cores (not on a cluster: there, submit a job). A pool sent to another machine needs anyway.",
      async ({ pool, cores, key, anyway = false } = {}, { via = "page" } = {}) => {
        const r = parseRef(pool);
        const d = await api(poolPath(r, "runner-start"), { method: "POST", body: { cores, via, anyway: !!anyway,
          client_key: key || `${via}-${Date.now()}-${Math.random().toString(36).slice(2, 10)}` } });
        log("runner", { value: "started", runner: d.runner, pool: refText(r) }, via);
        emit("changed", r);
        return d;
      }),
    stop: command("runners", "stop", "Stop a runner on this machine (SIGTERM: its running solves are recorded as interrupted).",
      async ({ pool, runner } = {}, { via = "page" } = {}) => {
        const r = parseRef(pool);
        const d = await api(poolPath(r, "runner-stop"), { method: "POST", body: { runner, via } });
        log("runner", { value: "stopped", runner, pool: refText(r) }, via);
        emit("changed", r);
        return d;
      }),
    drain: command("runners", "drain", "Drain a runner, here or in a job: it finishes its solves, takes nothing new, and leaves.",
      async ({ pool, runner } = {}, { via = "page" } = {}) => {
        const r = parseRef(pool);
        const d = await api(poolPath(r, "runner-drain"), { method: "POST", body: { runner, via } });
        log("runner", { value: "drained", runner, pool: refText(r) }, via);
        emit("changed", r);
        return d;
      }),
  };
  const jobs = {
    list: command("jobs", "list", "The pool's PBS jobs: its limits, the live jobs (state, host, time used, who submitted them), the ended ones, node hours used.",
      async ({ pool } = {}) => api(poolPath(parseRef(pool), "jobs"))),
    submit: command("jobs", "submit", "Submit PBS jobs that run the pool (within its limits and node-hour caps).",
      async ({ pool, count = 1 } = {}, { via = "page" } = {}) => {
        const r = parseRef(pool);
        const d = await api(poolPath(r, "jobs-submit"), { method: "POST", body: { count, via } });
        log("job", { value: "submitted", jobs: d.submitted.map(x => x.job), hours: d.submitted.reduce((t, x) => t + x.node_hours, 0), pool: refText(r),
          used: d.usage && d.usage.node_hours, cap: d.node_hour_cap }, via);
        emit("changed", r);
        return d;
      }),
    stop: command("jobs", "stop", "Stop a job: drain (its runner finishes its solves and leaves) or now (qdel); its queued successor is deleted.",
      async ({ pool, job, how } = {}, { via = "page" } = {}) => {
        const r = parseRef(pool);
        const d = await api(poolPath(r, "jobs-stop"), { method: "POST", body: { job, how, via } });
        log("job", { value: how === "now" ? "stopped" : "drained", jobs: [job], pool: refText(r) }, via);
        emit("changed", r);
        return d;
      }),
    limits: command("jobs", "limits", "The pool's job limits (chain, at most N jobs, node-hour caps, walltime, queue, ...) and who changed them.",
      async ({ pool } = {}) => api(poolPath(parseRef(pool), "jobs-limits"))),
    setLimits: command("jobs", "set_limits", "Change the pool's job limits (people only).",
      async ({ pool, changes } = {}, { via = "page" } = {}) => {
        const r = parseRef(pool);
        const d = await api(poolPath(r, "jobs-limits"), { method: "POST", body: { changes, via } });
        log("limits", { value: Object.entries(changes || {}).map(([k, v]) => `${k}=${v}`).join(", "), version: d.limits.version, pool: refText(r) }, via);
        return d;
      }, { people: true }),
  };

  // ---- Results (tres/ui/results.py) ----
  const qs = o => Object.entries(o).filter(([, v]) => v !== undefined && v !== null && v !== "")
    .map(([k, v]) => `${k}=${encodeURIComponent(Array.isArray(v) ? v.join(",") : v)}`).join("&");
  const results = {
    groups: command("results", "groups", "The pool's comparability groups (UNO build, time limit, threads, CPU model), with how many solves each.",
      async ({ pool } = {}) => api(poolPath(parseRef(pool), "results-groups"))),
    ranking: command("results", "ranking", "The ranking of configurations in a group: complete first, then reliability, then cumulative time (cpu, solve or wall); common: only the problems every configuration finished.",
      async ({ pool, group, time_source, common } = {}) => api(poolPath(parseRef(pool), `results-ranking?${qs({ group, time_source, common: common ? 1 : "" })}`))),
    grid: command("results", "grid", "The outcome grid: configurations (ranked) × problems, one letter per cell (s u t i c, - not done).",
      async ({ pool, group, time_source, sort } = {}) => api(poolPath(parseRef(pool), `results-grid?${qs({ group, time_source, sort })}`))),
    pareto: command("results", "pareto", "Reliability against cumulative time, a point per configuration (each with its options), and the Pareto front.",
      async ({ pool, group, time_source, common } = {}) => api(poolPath(parseRef(pool), `results-pareto?${qs({ group, time_source, common: common ? 1 : "" })}`))),
    compare: command("results", "compare", "Two configurations compared problem by problem.",
      async ({ pool, group, time_source, a, b } = {}) => api(poolPath(parseRef(pool), `results-compare?${qs({ group, time_source, a, b })}`))),
    cell: command("results", "cell", "The attempt behind one cell of the grid (a configuration × a problem); its log is pools.log.",
      async ({ pool, group, config, problem } = {}) => api(poolPath(parseRef(pool), `results-cell?${qs({ group, config, problem })}`))),
    show: command("results", "show", "Bring the Results tab forward with a group, time source, common, and chosen configurations (highlighted).",
      async (view = {}, { via = "page" } = {}) => {
        if (via === "agent") asAgent(() => tresShell.show("results", { via: "agent" })); else tresShell.show("results", { via });
        const v = await tresResults.show(view);
        log("results", { value: "showed", config: (v.chosen || []).join(", ") || "the ranking" }, via);
        return v;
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

  return { api, state, commands, on, emit, who, others, parseRef, refText, sameRef, poolPath, poolInfo, pools, queue, build, runners, jobs, results, page };
})();
window.tres = tres;

registerEventDescriber("pool", e => `chose the pool ${e.label || e.value} (${e.value})`);
registerEventDescriber("order", e => `changed the order of ${e.pool}: ${e.change || e.value} (now version ${e.version})`);
registerEventDescriber("add", e => `added work to ${e.pool}${e.to === "stage" ? " (to Stage)" : ""}: tag ${e.value}, ${e.solves} solves (${e.new_attempts} new)`);
registerEventDescriber("move", e => `${e.change || `moved ${e.value} solve(s) to the ${e.to === "stage" ? "Stage" : "Queue"}`} in ${e.pool}`
  + `${e.skipped ? ` (${e.skipped} skipped)` : ""}${e.version ? ` (now version ${e.version})` : ""}`);
registerEventDescriber("rerun", e => `ran ${e.value} solve(s) of ${e.pool} again${e.to === "stage" ? ", held in Stage" : ", in the Queue"}`
  + `${e.skipped ? ` (${e.skipped} refused)` : ""}`);
registerEventDescriber("push", e => `pushed ${e.value} to ${e.machine}`);
registerEventDescriber("runner", e => `${e.value} the runner ${e.runner} (${e.pool})`);
registerEventDescriber("job", e => `${e.value} PBS job(s) ${(e.jobs || []).join(", ")} for ${e.pool}${e.hours ? ` (up to ${e.hours.toFixed(2)} node hours`
  + (e.used != null && e.cap != null ? `; the pool now at ${Number(e.used).toFixed(2)} of its ${e.cap} node-hour cap, live jobs counted in full)` : ")") : ""}`);
registerEventDescriber("limits", e => `changed the job limits of ${e.pool}: ${e.value} (version ${e.version})`);
registerEventDescriber("send", e => `sent the work of ${e.from} to ${e.to} (${e.value}): ${e.requests} request(s), ${e.solves} solves`
  + `${e.created ? ", a new pool there" : ", into the pool it was sent to before"}${e.pushed ? `; ${e.pushed} problem file(s) pushed` : ""}`);
registerEventDescriber("delete", e => `deleted the pool ${e.value} (${e.pool}; it is in the trash)`);
registerEventDescriber("restore", e => `brought the pool ${e.value} back from the trash (${e.pool})`);
registerEventDescriber("create", e => `created the pool ${e.value} (${e.pool})${e.shared ? ", shared with its group" : ""}`);
registerEventDescriber("selection", e => `${e.value} the Build selection ${e.name}`);
registerEventDescriber("build-graph", e => `showed the Build form's options on the graph: ${(e.ids || []).join(", ")}`);
