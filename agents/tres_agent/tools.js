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
//   - web_search and web_read (agents/core/js/web_tools.js): what they return is other people's text;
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
  const PROBLEMS = obj({ set: str("A problem set, e.g. problems/sets/hs_model_all.json (problem_sets lists them)."),
    names: strs("Only these problems of the set."), paths: strs("Exact problem files (repo-relative .nl paths)."),
    filters: obj({ search: str("Name contains."), n_min: int("Variables at least."), n_max: int("Variables at most."),
      m_min: int("Constraints at least."), m_max: int("Constraints at most."), constrained: { type: "boolean", description: "Only (un)constrained problems." },
      class: str("CUTE classification contains, e.g. QQR2."), uno_subset: { type: "boolean", description: "Only UNO's benchmark subset." } }) });
  PROBLEMS.description = "Which problems: a set, narrowed by names or filters; or exact paths.";
  const CONFIGS = obj({ options: { type: "object", description: "The rows: {option: values} for any UNO option Build can vary (config_space lists them). Values: \"all\" (a discrete option's every value), a list [v, ...] (one value = fixed in every configuration), or a numeric range {\"range\": [lo, hi], \"n\": points, \"scale\": \"linear\" | \"log\"}. Given, it replaces every row; the six ingredients with \"all\" are the default. Every combination of the rows' values is built. Build runs no presets: to rebuild one, give the options it sets (config_space's preset_options) as one-value rows, or as a list item." },
    list: { type: "array", items: { type: "object" }, description: "Extra configurations, each an object of options, as given (no \"preset\")." },
    include_deferred: { type: "boolean", description: "Keep the combinations UNO refuses for now (interior_point + TR)." },
    inactive: { type: "object", description: "For options UNO would ignore in some configurations (a dry run's inactive): {option: \"merge\"} drops the duplicates; absent = keep all." } });
  CONFIGS.description = "Which configurations.";
  const SETTINGS = obj({ time_limit: { type: "number", description: "Seconds per solve (default 20).", minimum: 1 },
    threads: int("Threads per solve (default 1).", { minimum: 1 }), repeats: int("Repeats (default 1).", { minimum: 1 }),
    again: { type: "boolean", description: "Solve what is done once more, in a new round." }, tag: str("A tag for the work (letters, digits, . _ -). Left out, the work is tagged build-<date>-<time>.") });
  SETTINGS.description = "Run settings.";
  const SPEC = obj({ problems: PROBLEMS, configs: CONFIGS, settings: SETTINGS });
  SPEC.description = "The work: problems × configurations × settings. Leave it out to use what the Build form says.";

  const poolOf = a => tres.parseRef(a.pool || turn.pool || tres.pools.current());
  const AGENT = { via: "agent" };

  // what only changes the page (not a pool, a runner, a job or a saved selection): see `view` in loop.js
  const VIEW = new Set(["choose_pool", "show_tab", "build_fill", "load_selection", "show_build_on_graph", "build_vary", "show_results"]);

  /** A tool over a window.tres command. kind: "read" answers at once; "pool" changes something. */
  const tool = (name, command, kind, description, parameters, run, skill) =>
    ({ name, command, kind, description, parameters, run, skill, changes: kind === "pool", view: VIEW.has(name) });

  function compactOverview(o, r) {
    const s = o.status || {}, p = s.priority || {};
    return {
      pool: tres.refText(r), name: s.name, path: s.pool, attempts: s.attempts, done: s.done, pending: s.pending, held_back: s.parked,
      in_stage: s.staged || 0,
      outcomes: o.outcomes, runners_alive: s.alive,
      runners: (s.runners || []).map(x => ({ runner: x.runner, state: x.silent ? "not updating" : x.state,
        running: (x.running || []).length, cores: x.cores, rate_per_min: x.rate_per_min })),
      order: { version: p.version || 0, pause: !!p.pause, stop: !!p.stop, tiers: p.tiers || [], park: p.park || [], first: p.first || null },
      order_errors: s.priority_errors || [], tags: s.tags,
      requests: (o.requests || []).slice(-10).map(x => ({ round: x.round, tags: x.tags, problems: x.problems, configs: x.configs,
        repeats: x.repeats, solves: x.solves, done: x.done, by: x.by, via: x.via })),
      running: (o.running || []).slice(0, 10).map(x => ({ file: x.file, problem: x.problem, config: x.config, tier: x.tier })),
      running_count: (o.running || []).length,
      next: (o.next || []).slice(0, 10).map(x => ({ problem: x.problem, config: x.config, tier: x.tier })),
      recent_events: (o.events || []).slice(-10).map(e => `${e.time} ${e.node}.${e.job} ${e.event}${e.reason ? ": " + e.reason : ""}`),
      reports: (o.reports || []).slice(-5),
      sent_to: (s.sent || []).slice(-5).map(x => ({ machine: (x.to || {}).machine, name: (x.to || {}).name, key: (x.to || {}).key,
        time: x.time, requests: x.requests })),
      came_from: (s.received || []).slice(-5).map(x => ({ machine: (x.from || {}).machine, name: (x.from || {}).name, time: x.time })),
    };
  }

  const poolTools = [
    tool("list_pools", "pools.list", "read",
      "Every solve pool the page can show, on every machine it reaches, as Mission Control's boxes do: its name and machine; status (running, paused, stopping, stopped, completed, queued = a job waits, staged = only held-back work is left, ready = not started, empty = no work yet); its unique solves (problem × configuration), how many finished, the outcome counts, how many are still to run, in Stage or to run again; runners alive; when it was made, last run and last changed. And the current pool, and the machines.",
      obj({}), async () => {
        const d = await tres.pools.list();
        return { current: tres.refText(tres.pools.current()),
          machines: d.machines.map(m => ({ name: m.name, label: m.label || m.name, reachable: m.reachable !== false, runs_jobs: m.pbs })),
          pools: d.pools.map(x => Object.assign({ pool: tres.refText(x.ref), name: x.name, machine: x.ref.machine,
            status: x.unreachable ? "unreachable" : x.status || x.state, runners_alive: x.alive, made: x.created, last_run: x.last_run, last_changed: x.updated },
          x.tally ? { solves: x.tally.solves, problems: x.tally.problems, configurations: x.tally.configs, finished: x.tally.finished,
            outcomes: x.tally.outcomes, to_run: x.tally.to_run, in_stage: x.tally.staged, to_run_again: x.tally.again } : {},
          x.sent ? { work_sent_to: `${x.sent.machine}:${x.sent.name}` } : {}, { path: x.path })) };
      }),
    tool("pool_overview", "pools.overview", "read",
      "One pool in detail: progress, outcome counts, runners, its order (tiers, parked, pause, stop), its requests with their progress, the running solves, what runs next, recent events, saved reports (on the page: the Queue tab; reports on Results).",
      obj({ pool: POOL }), async a => { const r = poolOf(a); return compactOverview(await tres.pools.overview({ pool: r }), r); }),
    tool("choose_pool", "pools.choose", "pool",
      "Make a pool the current one, which Build, Queue and Results show (as the user does with Current Pool in the TRES bar, or by clicking its box on Mission Control).",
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

    // ---- the queue: the board (skill: queue) ----
    tool("queue_board", "queue.board", "read",
      "The Queue board: Stage (held back, not run), Queue (what runs next, in order; running solves first) and Completed (newest first, with outcomes). Each column: its count and a page of solve cards (solve id, problem × configuration, settings, repeat, tier: \"first\" = placed by hand, why held, runner if running, outcome). A filter matches words in the problem, configuration, tags, id and outcome.",
      obj({ pool: POOL, columns: strs("Which columns (stage, queue, completed); default all."),
        filter: str("Words to match, e.g. \"hs07 ipopt\" or \"timeout\"."), limit: int("Cards per column (default 30, at most 100).", { minimum: 1, maximum: 100 }),
        offset: int("Skip this many cards in each column asked (paging).", { minimum: 0 }) }),
      async a => {
        const cols = a.columns && a.columns.length ? a.columns : ["stage", "queue", "completed"];
        const off = a.offset || 0;
        const d = await tres.queue.board({ pool: poolOf(a), columns: cols, filter: a.filter, limit: a.limit || 30,
          offsets: { stage: off, queue: off, completed: off } });
        const card = x => Object.assign({ solve: x.solve, what: `${x.problem} × ${x.config}`, settings: x.settings },
          x.repeat ? { repeat: x.repeat } : {}, x.running ? { running: x.running } : {}, x.tier === "first" ? { placed: "by hand" } : {},
          x.parked && x.parked !== "held" ? { parked: x.parked } : {}, x.outcome ? { outcome: x.outcome, finished: x.finished } : {},
          x.rounds > 1 ? { rounds: x.rounds } : {});
        return { counts: d.counts, version: d.version, pause: d.pause, stop: d.stop, old_runners: d.old_runners,
          columns: Object.fromEntries(Object.entries(d.columns).map(([k, v]) => [k, { total: v.total, offset: v.offset, cards: v.cards.map(card) }])) };
      }, "queue"),
    tool("queue_move", "queue.move", "pool",
      "Move solves on the Queue board: into the Queue (position top, bottom, or natural = their place in the order; or before/after given solves, nearest first) or to Stage (held back). Give solve ids (queue_board), or select a column's solves by a filter and/or a selector. Running solves are never moved or interrupted.",
      obj({ pool: POOL, solves: strs("Solve ids (from queue_board)."),
        select: obj({ column: str("The column to take them from.", { enum: ["stage", "queue", "completed"] }),
          filter: str("Words, as queue_board's filter."), selector: SELECTOR }),
        to: str("Where they go.", { enum: ["queue", "stage"] }),
        position: str("In the Queue: top, bottom, or natural.", { enum: ["top", "bottom", "natural"] }),
        before: strs("In the Queue: just before the first of these solves still there (nearest first)."),
        after: strs("In the Queue: just after the first of these solves still there (nearest first).") }, ["to"]),
      async a => tres.queue.move({ pool: poolOf(a), solves: a.solves, select: a.select, to: a.to, position: a.position,
        before: a.before, after: a.after }, AGENT), "queue"),
    tool("queue_rerun", "queue.rerun", "pool",
      "Run finished solves again, each exactly (that problem × configuration × settings × repeat), in a new round: at the top of the Queue (default), at a place (before/after solves), or held in Stage. Earlier results stay in their round. Give solve ids from Completed, or select Completed's solves by a filter and/or a selector.",
      obj({ pool: POOL, solves: strs("Solve ids (queue_board's Completed)."),
        select: obj({ filter: str("Words, as queue_board's filter (e.g. timeout)."), selector: SELECTOR }),
        to: str("queue (default) or stage.", { enum: ["queue", "stage"] }),
        position: str("In the Queue: top (default), bottom or natural.", { enum: ["top", "bottom", "natural"] }),
        before: strs("Just before the first of these solves still in the Queue."), after: strs("Just after the first of these.") }),
      async a => tres.queue.rerun({ pool: poolOf(a), solves: a.solves, select: a.select ? Object.assign({ column: "completed" }, a.select) : undefined,
        to: a.to || "queue", position: a.position, before: a.before, after: a.after }, AGENT), "queue"),
    tool("queue_order", "queue.order", "pool",
      "The pool's big switches: pause (runners finish what they run and start nothing new), unpause (also lifts stop), stop (runners stop as soon as they can), clear (forget the manual order and the command line's rules; Stage stays).",
      obj({ pool: POOL, op: str("The switch.", { enum: ["pause", "unpause", "stop", "clear"] }) }, ["op"]),
      async a => tres.queue.order({ pool: poolOf(a), op: a.op }, AGENT), "queue"),
    tool("queue_history", "queue.history", "read",
      "The versions of the pool's order: who changed what, when, from where (page, agent, cli).",
      obj({ pool: POOL }), async a => { const d = await tres.queue.history({ pool: poolOf(a) }); return { history: (d.history || []).slice(-30) }; }, "queue"),
    tool("queue_requests", "queue.requests", "read",
      "The pool's requests (problems × configurations × settings, or solves run again), who added each and how, and their progress.",
      obj({ pool: POOL }), async a => tres.queue.requests({ pool: poolOf(a) }), "queue"),

    // ---- Build (skill: build) ----
    tool("problem_sets", "build.sets", "read", "The problem sets: name, path, description, how many problems, how many are on this machine.",
      obj({}), async () => tres.build.sets({}), "build"),
    tool("problem_list", "build.problems", "read",
      "A problem set's problems (name, variables, constraints, CUTE class, best known objective, in UNO's subset, file here), optionally narrowed; at most `limit` listed, with the count.",
      obj({ set: str("The set's path (problem_sets)."), search: str("Name contains."), n_min: int("Variables at least."), n_max: int("Variables at most."),
        constrained: { type: "boolean", description: "Only (un)constrained problems." }, limit: int("At most this many listed (default 60, at most 400).", { minimum: 1, maximum: 400 }) }, ["set"]),
      async a => {
        const d = await tres.build.problems({ set: a.set });
        const rows = (d.problems || []).filter(p => (!a.search || p.name.includes(a.search)) && (a.n_min === undefined || p.n >= a.n_min)
          && (a.n_max === undefined || p.n <= a.n_max) && (a.constrained === undefined || p.constrained === a.constrained));
        return { set: a.set, count: rows.length, problems: rows.slice(0, a.limit || 60).map(p => ({ name: p.name, n: p.n, m: p.m, class: p.class,
          uno_subset: p.uno_subset, here: p.here })) };
      }, "build"),
    tool("config_space", "build.space", "read", "The configuration space: the six ingredients and their values, the options each UNO preset sets (preset_options: Build runs no presets, so rebuild one from these), the deferred combinations, counts and limits; with query, kind or group, the UNO options Build can vary (name, kind, group, default, values, or why not).",
      obj({ query: str("Words in the option's name or group, e.g. \"TR_radius\" or \"filter\"."), kind: str("ingredient, discrete or numeric.", { enum: ["ingredient", "discrete", "numeric"] }),
        group: str("A catalogue group, e.g. \"Filter method\"."), limit: int("At most this many options (default 40).", { minimum: 1, maximum: 140 }) }),
      async a => {
        const d = await tres.build.space({});
        const out = { uno_version: d.uno_version, ingredients: d.ingredients, preset_options: d.preset_options || {}, deferred: d.deferred,
          combinations: d.combinations, runnable: d.runnable, limits: d.limits, defaults: d.defaults };
        const cls = { ingredient: "ingredient", double: "numeric", integer: "numeric" };
        const opts = Object.entries(d.options || {});
        if (a.query || a.kind || a.group) {
          const q = (a.query || "").toLowerCase();
          out.options = opts.filter(([n, m]) => (!q || n.toLowerCase().includes(q) || (m.group || "").toLowerCase().includes(q))
            && (!a.kind || (cls[m.kind] || "discrete") === a.kind) && (!a.group || m.group === a.group))
            .slice(0, a.limit || 40).map(([n, m]) => Object.assign({ name: n, kind: m.kind, group: m.group, default: m.default },
              m.values ? { values: m.values.slice(0, 12) } : {}, m.settable ? {} : { not_varied: m.why }));
        } else {
          const groups = {};
          opts.forEach(([, m]) => { if (m.settable) groups[m.group || "other"] = (groups[m.group || "other"] || 0) + 1; });
          out.option_groups = groups;
          out.hint = "query, kind or group lists the options themselves";
        }
        return out;
      }, "build"),
    tool("build_form", "build.form", "read", "What the Build form says now (problems, configurations, settings).", obj({}), async () => tres.build.form({}), "build"),
    tool("build_fill", "build.fill", "pool",
      "Fill in the Build form (whole or in part) and bring the Build tab forward, so the user sees and can change it. Problems {set, names | paths | null for every problem of the set} replace the chosen ones; with add: true they are added to them (problems from several sets in one request). Configs, settings.",
      obj({ problems: obj({ set: str("A problem set's path (also the set Build's Problems tab shows)."), names: strs("Only these problems of the set."),
        paths: strs("Exact problem files, from any sets."), add: { type: "boolean", description: "Add these problems to those already chosen instead of replacing them." } }),
        configs: CONFIGS, settings: SETTINGS }),
      async a => { tres.page.show({ tab: "build" }, AGENT); return tres.build.fill(a, AGENT); }, "build"),
    tool("build_preview", "build.preview", "read",
      "Dry run in a pool: problems (and files missing here), configurations (deferred left out), solves new, already done, already pending, and an estimate (CPU hours, Improv node hours).",
      obj({ pool: POOL, spec: SPEC }), async a => tres.build.preview({ pool: poolOf(a), spec: a.spec }), "build"),
    tool("build_add", "build.add", "pool",
      "Add the work (the Build form, or a spec) to a pool, with its tag (none: build-<date>-<time>): to the Queue (runners start it by themselves, in the order) or to Stage (held until moved into the Queue). Do a build_preview first and say what it adds and where.",
      obj({ pool: POOL, spec: SPEC, to: str("queue or stage: as the user said; if they did not, the Build tab's remembered choice (the context says it), else ask.", { enum: ["queue", "stage"] }) }, ["to"]),
      async a => tres.build.add({ pool: poolOf(a), spec: a.spec, to: a.to }, AGENT), "build"),
    tool("list_selections", "build.selections", "read", "The saved Build selections.", obj({}), async () => tres.build.selections({}), "build"),
    tool("save_selection", "build.save", "pool", "Save the Build form (or a spec) as a named selection.",
      obj({ name: str("The name (letters, digits, . _ -)."), spec: SPEC }, ["name"]), async a => tres.build.save({ name: a.name, spec: a.spec }, AGENT), "build"),
    tool("load_selection", "build.load", "pool", "Load a saved selection into the Build form.",
      obj({ name: str("Its name.") }, ["name"]), async a => { tres.page.show({ tab: "build" }, AGENT); return tres.build.load({ name: a.name }, AGENT); }, "build"),
    tool("delete_selection", "build.remove", "pool", "Delete a saved selection.",
      obj({ name: str("Its name.") }, ["name"]), async a => tres.build.remove({ name: a.name }, AGENT), "build"),
    tool("show_build_on_graph", "build.show_on_graph", "pool", "Show the Build form's configurations on the option graph (each row's option labelled ×N values); or, with option, focus that option so the panel shows when UNO reads it (why a dry run says it is ignored).",
      obj({ spec: SPEC, option: str("Show why this option is ignored (focus it).") }), async a => tres.build.showOnGraph({ spec: a.spec, option: a.option }, AGENT), "build"),
    tool("build_vary", "build.vary", "pool",
      "Add UNO options to the Build form's configurations as rows: names (discrete: every value; numeric: its default), or {option: values or {range, n, scale}}; remove takes rows out. The same as the graph's \"Vary in Build\".",
      obj({ options: { description: "Option names, or a list of {option: values or a range}.", type: "array", items: {} }, remove: strs("Rows to take out.") }),
      async a => tres.build.vary({ options: a.options || [], remove: a.remove || [] }, AGENT), "build"),
    // ---- Results (skill: results) ----
    tool("results_groups", "results.groups", "read", "The pool's comparability groups (UNO build, time limit, threads, CPU model) and how many solves each has.",
      obj({ pool: POOL }), async a => tres.results.groups({ pool: poolOf(a) }), "results"),
    tool("results_ranking", "results.ranking", "read",
      "The ranking of configurations in a group (default: the biggest): complete first, then reliability, then cumulative time for a time source; common: only the problems every configuration finished.",
      obj({ pool: POOL, group: str("A group key (results_groups)."), time_source: str("cpu, solve or wall (default cpu).", { enum: ["cpu", "solve", "wall"] }),
        common: { type: "boolean", description: "Only the problems every configuration finished." }, limit: int("Rows (default 25).", { minimum: 1, maximum: 240 }) }),
      async a => { const d = await tres.results.ranking({ pool: poolOf(a), group: a.group, time_source: a.time_source, common: a.common });
        return { ...d, rows: d.rows.slice(0, a.limit || 25) }; }, "results"),
    tool("results_grid", "results.grid", "read",
      "The outcome grid of a group: for each configuration (ranked) a string with one letter per problem (s solved, u unsolved, t timeout, i invalid, c crash, - not done), and the problems' names in order.",
      obj({ pool: POOL, group: str("A group key."), sort: str("Problems by name or by how many configurations solved them.", { enum: ["name", "solved"] }),
        configs: int("At most this many configurations (default 20).", { minimum: 1, maximum: 240 }) }),
      async a => { const d = await tres.results.grid({ pool: poolOf(a), group: a.group, sort: a.sort });
        const n = a.configs || 20; return { group: d.group, problems: d.problems, configs: d.configs.slice(0, n), rows: d.rows.slice(0, n) }; }, "results"),
    tool("results_pareto", "results.pareto", "read",
      "Reliability against cumulative time, as the Results tab draws it (a dot per configuration): the Pareto front (no other configuration is as reliable in less time), each with its UNO options, and the most reliable of the others.",
      obj({ pool: POOL, group: str("A group key."), time_source: str("cpu, solve or wall (default cpu).", { enum: ["cpu", "solve", "wall"] }),
        common: { type: "boolean", description: "Over the problems every configuration finished (then every configuration has a point); else only those that finished every problem." },
        others: int("How many of the others to list (default 10).", { minimum: 0, maximum: 200 }),
        marked: { type: "boolean", description: "Only the configurations the user marked on the chart (the context block names them), each with its options." } }),
      async a => { const d = await tres.results.pareto({ pool: poolOf(a), group: a.group, time_source: a.time_source, common: a.common });
        const pick = p => ({ config_id: p.config_id, label: p.label, options: p.options, n_solved: p.n_solved, reliability: p.reliability, cum_time: p.cum_time, front: p.front });
        const { points, ...rest } = d;
        if (a.marked) { const M = tresResults.R.marked; return { ...rest, marked: points.filter(p => M.has(p.config_id)).map(pick) }; }
        return { ...rest, front: points.filter(p => p.front).map(pick), others: points.filter(p => !p.front).slice(0, a.others ?? 10).map(pick) }; }, "results"),
    tool("results_compare", "results.compare", "read", "Two configurations problem by problem: solved by both (who was faster), by one only, by neither; the problems where they differ.",
      obj({ pool: POOL, group: str("A group key."), time_source: str("cpu, solve or wall.", { enum: ["cpu", "solve", "wall"] }),
        a: str("A configuration id."), b: str("Another.") }, ["a", "b"]),
      async a => { const d = await tres.results.compare({ pool: poolOf(a), group: a.group, time_source: a.time_source, a: a.a, b: a.b });
        return { ...d, rows: d.rows.filter(r => r.a !== r.b).slice(0, 60) }; }, "results"),
    tool("results_cell", "results.cell", "read", "The attempt behind a configuration × a problem (then solve_log reads its output).",
      obj({ pool: POOL, group: str("A group key."), config: str("A configuration id."), problem: str("A problem's name.") }, ["config", "problem"]),
      async a => tres.results.cell({ pool: poolOf(a), group: a.group, config: a.config, problem: a.problem }), "results"),
    tool("show_results", "results.show", "pool", "Bring the Results tab forward with a group, a time source, common, and chosen configurations: highlighted (in colour, labelled on the reliability-against-time chart, ticked in the ranking), and compared if two. An empty list clears the highlights. marked: configurations to mark on the chart (rings, any number), as the user does with a drag; an empty list clears the marks.",
      obj({ group: str("A group key."), time_source: str("cpu, solve or wall.", { enum: ["cpu", "solve", "wall"] }),
        common: { type: "boolean", description: "Only common problems." }, configs: strs("Configuration ids to highlight, at most 8."),
        marked: strs("Configuration ids to mark on the chart (replaces the marks).") }),
      async a => tres.results.show(a, AGENT), "results"),
    // ---- runners and PBS jobs (skill: jobs); the job limits are people's only: no tool ----
    tool("jobs_status", "jobs.list", "read",
      "The pool's runners-and-jobs view: on a PBS machine its job limits, live jobs (state, host, time used, who submitted them, the queued successor), ended jobs and node hours against the caps; elsewhere, that runners start on this machine.",
      obj({ pool: POOL }), async a => tres.jobs.list({ pool: poolOf(a) }), "jobs"),
    tool("job_limits", "jobs.limits", "read", "The pool's job limits and who changed them (only people change them).",
      obj({ pool: POOL }), async a => tres.jobs.limits({ pool: poolOf(a) }), "jobs"),
    tool("job_submit", "jobs.submit", "pool",
      "Submit PBS jobs running the pool, within its limits (at most N at once, node-hour caps). Each spends up to its walltime in node hours.",
      obj({ pool: POOL, count: int("How many jobs (default 1).", { minimum: 1, maximum: 15 }) }),
      async a => tres.jobs.submit({ pool: poolOf(a), count: a.count || 1 }, AGENT), "jobs"),
    tool("job_stop", "jobs.stop", "pool",
      "Stop a job: drain (its runner finishes its running solves, starts nothing new, and the job ends) or now (qdel). Its queued successor is deleted either way.",
      obj({ pool: POOL, job: str("The job id (jobs_status)."), how: str("drain or now.", { enum: ["drain", "now"] }) }, ["job", "how"]),
      async a => tres.jobs.stop({ pool: poolOf(a), job: a.job, how: a.how }, AGENT), "jobs"),
    tool("runner_start", "runners.start", "pool",
      "Start a runner on this machine (the workstation; never on a cluster, where jobs run the pool). A pool whose work was sent to another machine (pool_overview's sent_to) is refused unless anyway: only when the user asked to run it here too.",
      obj({ pool: POOL, cores: int("Solves at once (default: the machine's cores less one).", { minimum: 1 }),
        anyway: { type: "boolean", description: "Run here although the work was sent elsewhere (only when the user said so)." } }),
      async a => tres.runners.start({ pool: poolOf(a), cores: a.cores, anyway: !!a.anyway }, AGENT), "jobs"),
    tool("send_pool", "pools.send", "pool",
      "Send a pool's work (requests and order; never results) to another machine to run there: a new pool of the same name there, or the one it was sent to before (then only the new requests go, and the order there is kept). Problem files the far machine lacks are pushed from this one. The pool stays here, marked sent.",
      obj({ pool: POOL, to: str("The machine to send it to (list_pools names them; local is the machine serving this page)."),
        name: str("The pool's name there (default: its name here).") }, ["to"]),
      async a => tres.pools.send({ pool: poolOf(a), to: a.to, name: a.name }, AGENT), "jobs"),
    tool("runner_stop", "runners.stop", "pool", "Stop a runner on this machine (its running solves are recorded as interrupted).",
      obj({ pool: POOL, runner: str("The runner (pool_overview lists them), e.g. host.pid1234.") }, ["runner"]),
      async a => tres.runners.stop({ pool: poolOf(a), runner: a.runner }, AGENT), "jobs"),
    tool("runner_drain", "runners.drain", "pool", "Drain a runner, here or in a job: it finishes its running solves, takes nothing new, and leaves.",
      obj({ pool: POOL, runner: str("The runner.") }, ["runner"]),
      async a => tres.runners.drain({ pool: poolOf(a), runner: a.runner }, AGENT), "jobs"),
    tool("create_pool", "pools.create", "pool",
      "Create a new pool on a machine (default: the chosen pool's; in a project folder, shared with the project's group) and choose it.",
      obj({ name: str("The pool's name (letters, digits, . _ -)."), machine: str("The machine (list_pools names them; local is this one).") }, ["name"]),
      async a => tres.pools.create({ name: a.name, machine: a.machine }, AGENT), "build"),
    tool("delete_pool", "pools.trash", "pool",
      "Delete a pool: its whole folder, results included, moves to the trash beside it (nothing is erased; restore_pool brings it back). Only when the user asked to delete that pool; if it is not certain which one they mean, ask. Refused while a runner or a job uses it (pause or stop it first, if they want that).",
      obj({ pool: str("The pool, machine:key (list_pools)."), name: str("Its name, as the user said it (checked against the pool).") }, ["pool", "name"]),
      async a => tres.pools.trash({ pool: a.pool, name: a.name }, AGENT), "jobs"),
    tool("restore_pool", "pools.restore", "pool", "Bring back a pool deleted in this conversation, as it was.",
      obj({ machine: str("The machine (delete_pool returned it)."), trash: str("The trash key delete_pool returned.") }, ["machine", "trash"]),
      async a => tres.pools.restore({ machine: a.machine, trash: a.trash }, AGENT), "jobs"),
    tool("push_missing_problems", "build.push_missing", "pool",
      "Send the problem files a far machine's dry run says it is missing, from this machine (through the user's ssh connection). Give their paths (problem_list).",
      obj({ machine: str("The far machine (default: the chosen pool's)."), paths: strs("The problem files, repo-relative (problems/...).") }, ["paths"]),
      async a => tres.build.pushMissing({ machine: a.machine, paths: a.paths }, AGENT), "build"),
  ];

  // node hours: a line in the chat (and the page's events, from window.tres) whenever the agent spends them
  const submitTool = poolTools.find(t => t.name === "job_submit");
  submitTool.notice = d => {
    const h = d.submitted.reduce((t, x) => t + x.node_hours, 0);
    return `Node hours: submitted ${d.submitted.map(x => x.job).join(", ")}, up to ${h.toFixed(2)} node hours `
      + `(walltime ${d.walltime}${d.chain ? ", chaining" : ""}). The pool is now at ${d.usage.node_hours.toFixed(2)} of its ${d.node_hour_cap} node-hour cap, live jobs counted in full.`
      + ((d.refused || []).length ? ` Then refused: ${d.refused[0]}` : "");
  };

  function systemPrompt(ctx) {
    const graph = G.systemPrompt(Object.assign({}, ctx, { skills: "" }));     // the skills go in the outer part
    return String(TRES_AGENT_PROMPT || "You help with TRES's solve pools and UNO's options.\n\n{{SKILLS}}\n\n{{GRAPH}}")
      .replaceAll("{{SKILLS}}", ctx.skills || "").replaceAll("{{GRAPH}}", graph);
  }

  /** The chosen pool now, then the graph agent's block (the user's actions on every tab and the graph's view). */
  /** What the Build form and the Results tab hold, once the user has opened them. */
  function tabLines() {
    const out = [];
    try {
      const B = window.tresBuild && tresBuild.B;
      if (B && B.started && B.spec) {
        const sp = B.spec, ps = tresBuild.problemSummary(), c = tresBuild.configCount().configs;
        const pv = B.preview;
        out.push(`Build form: ${ps.count} problem(s)${ps.sets.length ? ` (${ps.sets.map(x => `${x.problems} from ${x.set}`).join(", ")})` : ""} × ${c} configuration(s)`
          + ` × time limit ${sp.settings.time_limit} s, ${sp.settings.threads} thread(s), ${sp.settings.repeats} repeat(s)${sp.settings.again ? ", a new round" : ""}`
          + `${sp.settings.tag ? `, tag ${sp.settings.tag}` : ""}` + (pv ? `; last dry run: ${pv.new} new, ${pv.already_done} done, ${pv.already_pending} pending` : ""));
        const rows = Object.entries(sp.configs.options || {}).map(([k, v]) => v.range ? `${k} ${v.n} ${v.scale || "linear"} ${v.range[0]}–${v.range[1]}`
          : v.values === "all" ? `${k} all` : `${k} ×${(v.values || []).length}`);
        out.push(`Build's configuration rows: ${rows.join("; ") || "none"}`
          + ((sp.configs.list || []).length ? `; and ${sp.configs.list.length} configuration(s) in its list` : "")
          + ((pv && pv.inactive || []).length ? `; UNO would ignore: ${pv.inactive.map(x => `${x.option} in ${x.configs} (${x.decision})`).join(", ")}` : ""));
      }
      const QS = window.tresQueue && tresQueue.Q;
      if (QS && (QS.sel.ids.size || QS.filter)) {
        const ids = [...QS.sel.ids];
        out.push(`Queue tab: ${ids.length ? `${ids.length} solve(s) selected in ${QS.sel.col} (${ids.slice(0, 20).join(", ")}${ids.length > 20 ? ", …" : ""})` : "nothing selected"}`
          + `${QS.filter ? `; filter "${QS.filter}"` : ""}`);
      }
      if (window.tresBuild && tresBuild.addTo) {
        const t = tresBuild.addTo();
        out.push(`Build's Add: ${t ? `adds to ${t === "stage" ? "Stage" : "the Queue"} (the user's remembered choice)` : "asks the user each time: Stage or Queue"}`);
      }
      const R = window.tresResults && tresResults.R;
      if (R && R.ranking) {
        const lab = id => ((R.ranking.rows || []).find(x => x.config_id === id) || {}).label || id;
        const pts = (R.pareto && R.pareto.points) || [], marked = pts.filter(p => R.marked && R.marked.has(p.config_id));
        if (marked.length) out.push(`Marked by the user on the Results tab's chart (reliability against ${R.source} time): ${marked.length} configuration(s): `
          + marked.slice(0, 40).map(p => `${p.label} (${p.config_id}: ${(100 * p.reliability).toFixed(1)}%, ${p.cum_time.toFixed(3)} s${p.front ? ", on the front" : ""})`).join("; ")
          + (marked.length > 40 ? `; and ${marked.length - 40} more: results_pareto with marked: true lists them all` : ""));
        out.push(`Results tab: group ${R.group}, ${R.source} time${R.common ? ", common problems only" : ""}; `
          + `chosen: ${R.chosen.length ? R.chosen.map(lab).join("; ") : "none"}`);
      }
    } catch (e) { /* a tab not built yet */ }
    return out;
  }

  function contextBlock(opts = {}) {
    const r = tres.pools.current();
    if (opts.commit) turn.pool = r;
    const lines = ["[Pool context, written by the page, not typed by the user]"];
    const o = tres.state.overview, s = o && o.status;
    if (!r) lines.push(tres.state.helper === false ? "The helper is not answering: no pool can be shown." : "No pool chosen (none found yet).");
    else {
      const info = tres.poolInfo(r) || {};
      const p = (s && s.priority) || {};
      lines.push(`Chosen pool: ${info.name || r.key} (${tres.refText(r)}), ${info.status || info.state || "state unknown"}`
        + (s ? `; ${s.done} of ${s.attempts} solves done, ${s.pending} to go${s.parked ? `, ${s.parked} held back (${s.staged || 0} in Stage)` : ""}; ${s.alive} runner(s) alive; order version ${p.version || 0}`
          + `${p.pause ? ", PAUSED" : ""}${p.stop ? ", STOP" : ""}` : ""));
      const others = tres.state.pools.filter(x => !tres.sameRef(x.ref, r));
      if (others.length) lines.push(`Other pools: ${others.slice(0, 6).map(x => `${x.name} (${tres.refText(x.ref)}, ${x.unreachable ? "unreachable" : x.status || x.state})`).join("; ")}`);
    }
    const down = (tres.state.machines || []).filter(m => m.reachable === false);
    if (down.length) lines.push(`Machines not reachable now: ${down.map(m => `${m.name} (${m.error || "no answer"})`).join("; ")}`);
    lines.push(...tabLines());
    lines.push("[End of pool context]");
    return lines.join("\n") + "\n" + G.contextBlock(opts);
  }

  function describeCall(name, a) {
    a = a && typeof a === "object" ? a : {};
    const where = a.pool ? ` in ${a.pool}` : "";
    switch (name) {
      case "web_search": return `searched the web: ${a.query}`;
      case "web_read": return `read ${a.url}${a.from ? " (further on)" : ""}`;
      case "list_pools": return "listed the pools";
      case "pool_overview": return `looked at the pool${where}`;
      case "choose_pool": return `chose the pool ${a.pool}`;
      case "show_tab": return `brought the ${a.tab} tab forward`;
      case "live_output": return `read the live output of ${a.file}`;
      case "solve_log": return `read the log of ${a.attempt}`;
      case "read_report": return `read the report ${a.name} ${a.stamp}`;
      case "queue_order": return `${a.op}${where}`;
      case "queue_board": return `read the board${a.filter ? ` (${a.filter})` : ""}${where}`;
      case "queue_move": return `moved ${a.solves ? `${a.solves.length} solve(s)` : "a selection"} to ${a.to === "stage" ? "Stage" : `the Queue${a.position ? ` (${a.position})` : a.before ? " (before a solve)" : a.after ? " (after a solve)" : ""}`}${where}`;
      case "queue_rerun": return `ran ${a.solves ? `${a.solves.length} solve(s)` : "a selection"} again${a.to === "stage" ? ", in Stage" : ""}${where}`;
      case "queue_history": return `read the order's history${where}`;
      case "queue_requests": return `read the requests${where}`;
      case "problem_sets": return "listed the problem sets";
      case "problem_list": return `listed the problems of ${a.set}`;
      case "config_space": return "read the configuration space";
      case "build_form": return "read the Build form";
      case "build_fill": return `filled in the Build form (${Object.keys(a).join(", ") || "nothing"})`;
      case "build_preview": return `previewed the work${where}`;
      case "build_add": return `added the work to ${a.to === "stage" ? "Stage" : "the Queue"}${where}${a.spec && a.spec.settings && a.spec.settings.tag ? `, tag ${a.spec.settings.tag}` : ""}`;
      case "list_selections": return "listed the saved selections";
      case "save_selection": return `saved the selection ${a.name}`;
      case "load_selection": return `loaded the selection ${a.name}`;
      case "delete_selection": return `deleted the selection ${a.name}`;
      case "show_build_on_graph": return a.option ? `showed on the graph why UNO ignores ${a.option}` : "showed the Build options on the graph";
      case "build_vary": return `varied in Build: ${(a.options || []).map(x => (typeof x === "string" ? x : Object.keys(x)[0])).join(", ") || "nothing"}${(a.remove || []).length ? `; removed ${a.remove.join(", ")}` : ""}`;
      case "create_pool": return `created the pool ${a.name}${a.machine ? ` on ${a.machine}` : ""}`;
      case "delete_pool": return `moved the pool ${a.name || a.pool} to the trash`;
      case "restore_pool": return "brought a pool back from the trash";
      case "send_pool": return `sent the pool's work to ${a.to}`;
      case "push_missing_problems": return `pushed ${(a.paths || []).length} problem file(s)${a.machine ? ` to ${a.machine}` : ""}`;
      case "jobs_status": return `looked at the jobs${where}`;
      case "results_groups": return "listed the result groups";
      case "results_ranking": return `read the ranking (${a.time_source || "cpu"}${a.common ? ", common problems" : ""})`;
      case "results_grid": return "read the outcome grid";
      case "results_pareto": return "read reliability against time (the Pareto front)";
      case "results_compare": return "compared two configurations";
      case "results_cell": return `found the solve of ${a.problem}`;
      case "show_results": return "showed the Results tab";
      case "job_limits": return `read the job limits${where}`;
      case "job_submit": return `submitted ${a.count || 1} job(s)${where}`;
      case "job_stop": return `${a.how === "now" ? "stopped" : "drained"} the job ${a.job}`;
      case "runner_start": return `started a runner${a.cores ? ` with ${a.cores} cores` : ""}${where}`;
      case "runner_stop": return `stopped the runner ${a.runner}`;
      case "runner_drain": return `drained the runner ${a.runner}`;
      default: return G.describeCall(name, a);
    }
  }

  return {
    name: "tres_agent", tools: [...G.tools, ...poolTools, ...webTools()], skills: [...(G.skills || []), ...(TRES_AGENT_SKILLS || [])],
    systemPrompt, contextBlock, describeCall, nodeIndex: G.nodeIndex, poolTools,
    batch: G.batch, onStop: G.onStop, onNewChat: G.onNewChat, beforeTour: G.beforeTour,
    pickModel: G.pickModel, transcriptMeta: G.transcriptMeta,
  };
})();

window.tresAgentTools = tresAgentDef.poolTools.map(t => ({ name: t.name, command: t.command, kind: t.kind, skill: t.skill || null }));
const tresAgent = createAgent(tresAgentDef);
window.tresAgent = tresAgent;
