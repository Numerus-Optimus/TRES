"use strict";
// The TRES front end's one agent (plans/frontend.md, "The agent"): the option graph's tools and
// instructions (agents/graph_agent, window.graphAgentParts) plus tools for the solve pools, each a
// thin wrapper over a window.tres command (js/tres_api.js), so the agent can do what a person can
// do on the page, through the same code, and the checks see both. Rules kept here:
//   - graph actions stay `prep` tools (batched and animated on the graph); every other action is
//     an immediate `run` tool, so a tour (which replays `prep` tools) never repeats one;
//   - every pool tool takes `pool` ("machine:key"), by default the pool chosen when the turn
//     started (the user may switch pools while the agent works);
//   - every command the agent runs says via "agent" (the server records it, the event log too);
//   - tools of an area are offered once that area's skill is loaded (skill: ...), so each
//     request carries only the tools the chat needs.
// tresAgentTools lists each pool tool's command, so a check can ask that every window.tres
// command has a tool.

const TRES_AGENT_PROMPT = /*__PROMPT:agents/tres_agent/prompt.md__*/null;
const TRES_AGENT_SKILLS = /*__SKILLS:agents/tres_agent/skills__*/null;    // skills/<name>/SKILL.md

const tresAgentDef = (() => {
  const G = window.graphAgentParts;
  const turn = { pool: null };                    // the pool chosen when the current turn started

  const str = (description, extra) => Object.assign({ type: "string", description }, extra);
  const int = (description, extra) => Object.assign({ type: "integer", description }, extra);
  const obj = (properties, required = []) => ({ type: "object", properties, required });
  const POOL = str("The pool, as machine:key (list_pools gives them). Default: the pool chosen in the TRES bar when this turn started.");
  const strs = description => ({ type: "array", items: { type: "string" }, description });
  const SELECTOR = obj({
    tags: strs("Solves with any of these tags."), solves: strs("These solve ids."),
    problems: obj({ names: strs("Problem names."), set: str("A problem set, e.g. problems/sets/cute_uno_subset.json."),
      min_vars: int("At least this many variables."), max_vars: int("At most this many variables."),
      min_cons: int("At least this many constraints."), max_cons: int("At most this many constraints.") }),
    configs: obj({ labels: strs("Configuration labels."), ids: strs("Configuration ids."), preset: str("A preset name (ipopt, filtersqp, ...)."),
      where: { type: "object", description: "Option values the configuration must have, e.g. {\"hessian_model\": \"exact\"}." } }),
    settings: obj({ uno: str("UNO label."), time_limit: { type: "number", description: "Seconds." }, threads: int("Threads."), repeat: int("Repeat index.") }),
  });
  SELECTOR.description = "Which solves (for first, park, unpark): every key given must match.";

  const poolOf = a => tres.parseRef(a.pool || turn.pool || tres.pools.current());
  const AGENT = { via: "agent" };

  /** A tool over a window.tres command. kind: "read" answers at once; "pool" changes something. */
  const tool = (name, command, kind, description, parameters, run, skill) =>
    ({ name, command, kind, description, parameters, run, skill });

  function compactOverview(o, r) {
    const s = o.status || {}, p = s.priority || {};
    return {
      pool: tres.refText(r), name: s.name, path: s.pool, attempts: s.attempts, done: s.done, pending: s.pending,
      outcomes: o.outcomes, runners_alive: s.alive,
      runners: (s.runners || []).map(x => ({ runner: x.runner, state: x.silent ? "not updating" : x.state,
        running: (x.running || []).length, cores: x.cores, rate_per_min: x.rate_per_min })),
      order: { version: p.version || 0, pause: !!p.pause, stop: !!p.stop, tiers: p.tiers || [], park: p.park || [], first: p.first || null },
      order_errors: s.priority_errors || [], tags: s.tags,
      requests: (o.requests || []).slice(-10).map(x => ({ round: x.round, tags: x.tags, problems: x.problems, configs: x.configs,
        repeats: x.repeats, solves: x.solves, done: x.done, by: x.by, via: x.via })),
      running: (o.running || []).slice(0, 10).map(x => ({ file: x.file, problem: x.problem, config: x.config, tier: x.tier })),
      running_count: (o.running || []).length,
      next: (o.next || []).slice(0, 10).map(x => ({ problem: x.problem, config: x.config, tier: x.tier, parked: x.parked })),
      recent_events: (o.events || []).slice(-10).map(e => `${e.time} ${e.node}.${e.job} ${e.event}${e.reason ? ": " + e.reason : ""}`),
      reports: (o.reports || []).slice(-5),
    };
  }

  const poolTools = [
    tool("list_pools", "pools.list", "read",
      "Every solve pool the page can show (on every machine the helper reaches): its key, name, state (running, stopped, not run yet), runners alive and progress; and which one is chosen.",
      obj({}), async () => {
        const d = await tres.pools.list();
        return { chosen: tres.refText(tres.pools.current()), pools: d.pools.map(x => ({ pool: tres.refText(x.ref), name: x.name,
          state: x.state, runners_alive: x.alive, done: x.done, pending: x.pending, path: x.path })) };
      }),
    tool("pool_overview", "pools.overview", "read",
      "What Mission Control shows for a pool: progress, outcome counts, runners, its order (tiers, parked, pause, stop), its requests with their progress, the running solves, what runs next, recent events, saved reports.",
      obj({ pool: POOL }), async a => { const r = poolOf(a); return compactOverview(await tres.pools.overview({ pool: r }), r); }),
    tool("choose_pool", "pools.choose", "pool",
      "Choose the pool every tab shows (as the user does with the switcher in the TRES bar).",
      obj({ pool: POOL }, ["pool"]), async a => tres.pools.choose({ pool: a.pool }, AGENT)),
    tool("show_tab", "page.show", "pool",
      "Bring a tab forward: home (Mission Control), build, queue, results or graph (UNO options). Graph actions bring the graph forward by themselves.",
      obj({ tab: str("The tab.", { enum: ["home", "build", "queue", "results", "graph"] }) }, ["tab"]),
      async a => tres.page.show({ tab: a.tab }, AGENT)),
    tool("live_output", "pools.tail", "read",
      "The live output of a running solve, by its runner/slot file (pool_overview lists the running solves and their files).",
      obj({ pool: POOL, file: str("runner/slot-NNN, e.g. i001.7892911/slot-017.") }, ["file"]),
      async a => { const d = await tres.pools.tail({ pool: poolOf(a), file: a.file, offset: 0 }); return { text: d.text.slice(-6000), finished: d.finished }; }),
    tool("solve_log", "pools.log", "read",
      "The archived output of a finished solve, by at least 8 characters of its attempt id.",
      obj({ pool: POOL, attempt: str("8 or more characters of the attempt id.") }, ["attempt"]),
      async a => { const d = await tres.pools.log({ pool: poolOf(a), attempt: a.attempt });
        return { logs: (d.logs || []).map(x => ({ attempt: x.attempt, status: x.status, text: x.text.slice(-6000) })) }; }),
    tool("read_report", "pools.report", "read",
      "A saved report's ranking (Markdown), by name and stamp (pool_overview lists the reports).",
      obj({ pool: POOL, name: str("The report's name."), stamp: str("Its stamp.") }, ["name", "stamp"]),
      async a => { const d = await tres.pools.report({ pool: poolOf(a), name: a.name, stamp: a.stamp }); return { markdown: d.markdown.slice(0, 12000) }; }),

    // ---- the queue (skill: queue) ----
    tool("queue_order", "queue.order", "pool",
      "Change the pool's order, as the Queue tab's buttons do: first (a selector's solves run before the rest; name the tier), park (a selector's solves wait), unpark (a selector, or every parked one), pause (runners finish and start nothing), unpause, stop (runners stop as soon as they can), clear (back to the base order).",
      obj({ pool: POOL, op: str("The change.", { enum: ["first", "park", "unpark", "pause", "unpause", "stop", "clear"] }),
        selector: SELECTOR,
        name: str("For first: the tier's name, shown in the order and on the page.") }, ["op"]),
      async a => tres.queue.order({ pool: poolOf(a), op: a.op, selector: a.selector, name: a.name }, AGENT), "queue"),
    tool("queue_next", "queue.next", "read",
      "What runs next in the pool, in order: problem, configuration, tier, parked.",
      obj({ pool: POOL, limit: int("How many (default 20, at most 200).", { minimum: 1, maximum: 200 }) }),
      async a => tres.queue.next({ pool: poolOf(a), limit: a.limit || 20 }), "queue"),
    tool("queue_history", "queue.history", "read",
      "The versions of the pool's order: who changed what, when, from where (page, agent, cli).",
      obj({ pool: POOL }), async a => { const d = await tres.queue.history({ pool: poolOf(a) }); return { history: (d.history || []).slice(-30) }; }, "queue"),
    tool("queue_requests", "queue.requests", "read",
      "The pool's requests (problems × configurations × settings), who added each and how, and their progress.",
      obj({ pool: POOL }), async a => tres.queue.requests({ pool: poolOf(a) }), "queue"),
    tool("list_problem_sets", "queue.sets", "read",
      "The problem sets this checkout has (problems/sets/*.json), for queue_add.",
      obj({ pool: POOL }), async a => tres.queue.sets({ pool: poolOf(a) }), "queue"),
    tool("queue_add", "queue.add", "pool",
      "Add work to the pool: a problem set × configurations (\"all\" = every combination UNO runs, or a list of option objects such as {\"preset\": \"ipopt\"}) with a time limit, threads, repeats and a tag. Runners pick it up by themselves.",
      obj({ pool: POOL, problem_set: str("One of list_problem_sets, e.g. problems/sets/hs_model_all.json."),
        configs: { description: "\"all\", or a list of option objects.", anyOf: [{ type: "string", enum: ["all"] }, { type: "array", items: { type: "object" } }] },
        tag: str("A tag for the new work (letters, digits, . _ -)."),
        time_limit: { type: "number", description: "Seconds per solve (default 20).", minimum: 1 },
        threads: int("Threads per solve (default 1).", { minimum: 1 }), repeats: int("Repeats (default 1).", { minimum: 1 }),
        again: { type: "boolean", description: "Solve again, in a new round, what is already done." } }, ["problem_set", "configs", "tag"]),
      async a => tres.queue.add({ pool: poolOf(a), problem_set: a.problem_set, configs: a.configs, tag: a.tag,
        time_limit: a.time_limit || 20, threads: a.threads || 1, repeats: a.repeats || 1, again: !!a.again }, AGENT), "queue"),
  ];

  function systemPrompt(ctx) {
    const graph = G.systemPrompt(Object.assign({}, ctx, { skills: "" }));     // the skills go in the outer part
    return String(TRES_AGENT_PROMPT || "You help with TRES's solve pools and UNO's options.\n\n{{SKILLS}}\n\n{{GRAPH}}")
      .replaceAll("{{SKILLS}}", ctx.skills || "").replaceAll("{{GRAPH}}", graph);
  }

  /** The chosen pool now, then the graph agent's block (the user's actions on every tab and the graph's view). */
  function contextBlock(opts = {}) {
    const r = tres.pools.current();
    if (opts.commit) turn.pool = r;
    const lines = ["[Pool context, written by the page, not typed by the user]"];
    const o = tres.state.overview, s = o && o.status;
    if (!r) lines.push(tres.state.helper === false ? "The helper is not answering: no pool can be shown." : "No pool chosen (none found yet).");
    else {
      const info = tres.poolInfo(r) || {};
      const p = (s && s.priority) || {};
      lines.push(`Chosen pool: ${info.name || r.key} (${tres.refText(r)}), ${info.state || "state unknown"}`
        + (s ? `; ${s.done} of ${s.attempts} solves done, ${s.pending} to go; ${s.alive} runner(s) alive; order version ${p.version || 0}`
          + `${p.pause ? ", PAUSED" : ""}${p.stop ? ", STOP" : ""}` : ""));
      const others = tres.state.pools.filter(x => !tres.sameRef(x.ref, r));
      if (others.length) lines.push(`Other pools: ${others.slice(0, 6).map(x => `${x.name} (${tres.refText(x.ref)}, ${x.state})`).join("; ")}`);
    }
    lines.push("[End of pool context]");
    return lines.join("\n") + "\n" + G.contextBlock(opts);
  }

  function describeCall(name, a) {
    a = a && typeof a === "object" ? a : {};
    const where = a.pool ? ` in ${a.pool}` : "";
    switch (name) {
      case "list_pools": return "listed the pools";
      case "pool_overview": return `looked at the pool${where}`;
      case "choose_pool": return `chose the pool ${a.pool}`;
      case "show_tab": return `brought the ${a.tab} tab forward`;
      case "live_output": return `read the live output of ${a.file}`;
      case "solve_log": return `read the log of ${a.attempt}`;
      case "read_report": return `read the report ${a.name} ${a.stamp}`;
      case "queue_order": return `${a.op}${a.selector ? ` ${JSON.stringify(a.selector)}` : ""}${where}`;
      case "queue_next": return `read what runs next${where}`;
      case "queue_history": return `read the order's history${where}`;
      case "queue_requests": return `read the requests${where}`;
      case "list_problem_sets": return "listed the problem sets";
      case "queue_add": return `added ${a.problem_set} × ${Array.isArray(a.configs) ? `${a.configs.length} configs` : a.configs}, tag ${a.tag}${where}`;
      default: return G.describeCall(name, a);
    }
  }

  return {
    name: "tres_agent", tools: [...G.tools, ...poolTools], skills: [...(G.skills || []), ...(TRES_AGENT_SKILLS || [])],
    systemPrompt, contextBlock, describeCall, nodeIndex: G.nodeIndex, poolTools,
    batch: G.batch, onStop: G.onStop, onNewChat: G.onNewChat, beforeTour: G.beforeTour,
    pickModel: G.pickModel, transcriptMeta: G.transcriptMeta,
  };
})();

window.tresAgentTools = tresAgentDef.poolTools.map(t => ({ name: t.name, command: t.command, kind: t.kind, skill: t.skill || null }));
const tresAgent = createAgent(tresAgentDef);
window.tresAgent = tresAgent;
