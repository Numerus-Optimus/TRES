"use strict";
// The agent: its tools (tresGraph commands and the helper's UNO endpoints), the loop that asks
// the model and runs its tool calls until it answers without any, the context block that tells
// it what the user did, and the chat history (kept in sessionStorage: it survives a reload, not
// closing the tab). The model sits behind an adapter: adapters/openai_compat.js for the lab
// API through the helper, adapters/fake.js for the checks. Messages are in the OpenAI format.

const AGENT_PROMPT = /*__AGENT_PROMPT__*/null;

const tresAgent = (() => {
  const MAX_ROUNDS = 25, RESULT_MAX = 24000, KEEP_FULL_TURNS = 3, SHORTENED = 300;
  const STORE = "tres-chat-v1", TOKEN_STORE = "tres-token";

  // ------------------------------------------------------------------------------------------ //
  // tools
  // ------------------------------------------------------------------------------------------ //
  const str = (description, extra) => Object.assign({ type: "string", description }, extra);
  const id = str("A node id, e.g. hessian_model, state:FUNNEL, feat:constrained, rel:inv_highs_quasi_newton.");
  const ids = { type: "array", items: { type: "string" }, minItems: 1, maxItems: 40, description: "Node ids (at most 40)." };
  const bool = description => ({ type: "boolean", description });
  const obj = (properties, required = []) => ({ type: "object", properties, required });

  // read and UNO tools: fn runs the tool. Graph actions ("act"): fn checks the arguments and returns
  // a step (tresGraph.prepare.*); consecutive actions in one reply then play as one motion (runActs).
  const T = (name, description, parameters, fn, kind = "act") => (kind === "act"
    ? { name, description, parameters, kind, prep: fn,
        run: async a => { const [o] = await tresGraph.batch([() => fn(a)]); if (!o.ok) throw o.error; return o.result; } }
    : { name, description, parameters, kind, run: fn });
  const TOOLS = [
    T("find_nodes", "Search nodes by id, name or words in their description; returns ids and one-line summaries.",
      obj({ query: str("Text to search for."), types: { type: "array", items: { type: "string", enum: ["option", "state", "feature", "relation"] },
        description: "Only these node types." }, limit: { type: "integer", minimum: 1, maximum: 50, description: "Default 10." } }, ["query"]),
      a => tresGraph.find(a.query, a), "read"),
    T("get_node", "Everything the catalogue says about one node: description, default, values, when UNO reads it, when its value matters, solver-state definition, evidence, direct dependencies and dependents, relations.",
      obj({ id }, ["id"]), a => tresGraph.node(a.id), "read"),
    T("get_neighbours", "Nodes a node depends on (up) and that depend on it (down), to a depth.",
      obj({ id, direction: str("up, down or both (default).", { enum: ["up", "down", "both"] }),
        depth: { type: "integer", minimum: 1, maximum: 5, description: "Default 1." },
        include_relations: bool("Also follow relation edges.") }, ["id"]),
      a => tresGraph.neighbours(a.id, a), "read"),
    T("get_path", "The shortest dependency chain between two nodes, in whichever direction exists.",
      obj({ from: id, to: id }, ["from", "to"]), a => tresGraph.path(a.from, a.to), "read"),
    T("get_view", "What the graph shows now: focus, highlight, layout, filters, visible counts, moved nodes, notes, caption.",
      obj({}), () => tresGraph.view(), "read"),
    T("get_selection", "What the user has selected: the focused node and the nodes they focused most recently.",
      obj({}), () => tresGraph.selection(), "read"),

    T("highlight", "Light nodes for the user. mode closure (default) also lights everything they depend on and everything that depends on them, as a click does; mode only lights just these nodes and the edges between them. Replaces any focus or earlier highlight.",
      obj({ ids, mode: str("closure (default) or only.", { enum: ["closure", "only"] }),
        numbered: bool("Number the nodes 1, 2, … in the given order (for step-by-step explanations)."),
        fit: bool("Zoom to them (default true).") }, ["ids"]),
      a => tresGraph.prepare.highlight(a.ids, a)),
    T("focus", "Focus one node exactly as a user click does: lights its closure and shows its details in the side panel.",
      obj({ id }, ["id"]), a => tresGraph.prepare.focus(a.id)),
    T("clear", "Remove the focus and the highlight.", obj({}), () => tresGraph.prepare.clear()),
    T("fit", "Pan and zoom to these nodes (all visible nodes if none).", obj({ ids: Object.assign({}, ids, { minItems: 0 }) }),
      a => tresGraph.prepare.fit(a.ids)),
    T("arrange", "Place nodes as a row, a column, or a small tree of their own dependencies, beside another node (near) or where they are. Positions are kept until reset_view.",
      obj({ ids, as: str("row, column (default) or tree.", { enum: ["row", "column", "tree"] }),
        near: str("Place them beside this node."), gap: { type: "number", minimum: 8, maximum: 300, description: "Spacing in pixels." } }, ["ids"]),
      a => tresGraph.prepare.arrange(a.ids, a)),
    T("move", "Move one node next to another (side: right, left, above, below) or by dx/dy pixels.",
      obj({ id, next_to: str("The node to move it next to."), side: str("right (default), left, above or below.", { enum: ["right", "left", "above", "below"] }),
        gap: { type: "number", minimum: 8, maximum: 300 }, dx: { type: "number", minimum: -2000, maximum: 2000 },
        dy: { type: "number", minimum: -2000, maximum: 2000 } }, ["id"]),
      a => tresGraph.prepare.move(a.id, a)),
    T("annotate", "Pin a short note (at most 200 characters) beside a node.", obj({ id, text: str("The note.") }, ["id", "text"]),
      a => tresGraph.prepare.annotate(a.id, a.text)),
    T("unannotate", "Remove the note on a node (all notes if no id).", obj({ id }), a => tresGraph.prepare.unannotate(a.id)),
    T("narrate", "Show a short caption (at most 600 characters) above the side panel; an empty text removes it.",
      obj({ text: str("The caption.") }, ["text"]), a => tresGraph.prepare.narrate(a.text)),
    T("set_filters", "Change what the graph shows. Only the given filters change.",
      obj({ states: bool("Show solver states as nodes."), features: bool("Show problem features."),
        matters: bool("Show 'matters' edges."), relations: bool("Show relation nodes."),
        relation_kinds: { type: "array", items: { type: "string", enum: relKinds }, description: "Show relation nodes of these kinds only." },
        primary_only: bool(`Hide options that only older UNO versions have.`), hide_unconnected: bool("Hide options with no edges."),
        neighbours_only: bool("Show only the focus or highlight and its closure."), all_labels: bool("Show every node name.") }),
      a => {
        const f = Object.assign({}, a);
        if (f.relation_kinds) { f.relations = f.relation_kinds; delete f.relation_kinds; }
        return tresGraph.prepare.filter(f);
      }),
    T("set_layout", "Switch the layout: tree-lr (left to right, the default), tree-td (top down) or force.",
      obj({ layout: str("The layout.", { enum: ["tree-lr", "tree-td", "force"] }) }, ["layout"]), a => tresGraph.prepare.setLayout(a.layout)),
    T("reset_view", "Undo the agent's changes to the view: moved nodes, notes, caption, focus and highlight.",
      obj({}), () => tresGraph.prepare.reset()),

    T("uno_ls", "List a directory of UNO's source at the catalogue's commit.", obj({ path: str("A directory, e.g. uno/ingredients (default: the top).") }),
      a => uno("ls", { path: a.path || "" }), "uno"),
    T("uno_read", "Read lines of a UNO source file at the catalogue's commit (at most 400 lines per call); lines come numbered.",
      obj({ path: str("A file, e.g. uno/Uno.cpp."), from: { type: "integer", minimum: 1, description: "First line (default 1)." },
        to: { type: "integer", minimum: 1, description: "Last line." } }, ["path"]),
      a => uno("read", { path: a.path, from: a.from, to: a.to }), "uno"),
    T("uno_grep", "Search UNO's source at the catalogue's commit with an extended regular expression; returns path, line, text (at most 200 matches).",
      obj({ pattern: str("An extended regular expression."), path: str("Limit to this file or directory.") }, ["pattern"]),
      a => uno("grep", { pattern: a.pattern, path: a.path || "" }), "uno"),
  ];
  const BY_NAME = new Map(TOOLS.map(t => [t.name, t]));

  /** The tools in the OpenAI format (no additionalProperties: some gateways refuse it; the
   *  page checks for unknown arguments itself). */
  function toolDefs() {
    return TOOLS.filter(t => t.kind !== "uno" || agent.uno.ok)
      .map(t => ({ type: "function", function: { name: t.name, description: t.description, parameters: t.parameters } }));
  }

  /** Check a value against the small JSON-schema subset the tools use; an error text or null. */
  function validate(schema, v, where = "arguments") {
    if (schema.enum && !schema.enum.includes(v)) return `${where} must be one of ${schema.enum.join(", ")}`;
    switch (schema.type) {
      case "object": {
        if (v === null || typeof v !== "object" || Array.isArray(v)) return `${where} must be an object`;
        for (const k of schema.required || []) if (!(k in v)) return `${where}.${k} is required`;
        for (const [k, x] of Object.entries(v)) {
          if (!schema.properties || !(k in schema.properties))
            return `${where} has an unknown key "${k}"; known: ${Object.keys(schema.properties || {}).join(", ") || "none"}`;
          const e = validate(schema.properties[k], x, `${where}.${k}`);
          if (e) return e;
        }
        return null;
      }
      case "array":
        if (!Array.isArray(v)) return `${where} must be a list`;
        if (schema.minItems !== undefined && v.length < schema.minItems) return `${where} needs at least ${schema.minItems} items`;
        if (schema.maxItems !== undefined && v.length > schema.maxItems) return `${where} has more than ${schema.maxItems} items`;
        for (let i = 0; i < v.length; i++) { const e = validate(schema.items || {}, v[i], `${where}[${i}]`); if (e) return e; }
        return null;
      case "string": return typeof v === "string" ? null : `${where} must be a string`;
      case "boolean": return typeof v === "boolean" ? null : `${where} must be true or false`;
      case "integer":
      case "number":
        if (typeof v !== "number" || !isFinite(v) || (schema.type === "integer" && !Number.isInteger(v)))
          return `${where} must be ${schema.type === "integer" ? "an integer" : "a number"}`;
        if (schema.minimum !== undefined && v < schema.minimum) return `${where} must be at least ${schema.minimum}`;
        if (schema.maximum !== undefined && v > schema.maximum) return `${where} must be at most ${schema.maximum}`;
        return null;
      default: return null;
    }
  }

  // ------------------------------------------------------------------------------------------ //
  // the helper
  // ------------------------------------------------------------------------------------------ //
  async function api(path, { method = "GET", body, signal } = {}) {
    const r = await fetch(path, {
      method, signal, headers: Object.assign({ "X-TRES-Token": agent.token || "" }, body ? { "Content-Type": "application/json" } : {}),
      body: body ? JSON.stringify(body) : undefined,
    });
    return r;
  }

  async function apiJson(path, opts) {
    const r = await api(path, opts);
    let data = null;
    try { data = await r.json(); } catch (e) { /* not JSON */ }
    if (!r.ok) throw new Error((data && (data.error && (data.error.message || data.error))) || `HTTP ${r.status}`);
    return data;
  }

  function uno(what, params) {
    if (!agent.uno.ok) throw new Error(`UNO source not available: ${agent.uno.error || "the helper has no UNO clone"}`);
    const q = new URLSearchParams();
    for (const [k, v] of Object.entries(params)) if (v !== undefined && v !== null) q.set(k, String(v));
    return apiJson(`/api/uno/${what}?${q}`, { signal: agent.controller ? agent.controller.signal : undefined });
  }

  /** A tool call's arguments, parsed and checked. -> { args } or { error: {error} } */
  function parseArgs(tool, argsText) {
    let args;
    try { args = argsText && argsText.trim() ? JSON.parse(argsText) : {}; }
    catch (e) { return { error: { error: `the arguments are not valid JSON: ${e.message}` } }; }
    const bad = validate(tool.parameters, args);
    return bad ? { error: { error: bad } } : { args };
  }

  /** A thrown error as a tool result the model can act on. */
  function toolError(e) {
    if (e && e.name === "Interrupted")
      return { error: "not run: the user interrupted your animations (they clicked or changed the view); follow their lead" };
    const out = { error: String((e && e.message) || e) };
    if (e && e.suggestions && e.suggestions.length) out.suggestions = e.suggestions;
    return out;
  }

  const isAct = tc => ((tc && tc.function && BY_NAME.get(tc.function.name)) || {}).kind === "act";

  /** Run one tool call. -> { ok, result } or { ok: false, error: {error, suggestions?} } */
  async function runTool(name, argsText) {
    const tool = BY_NAME.get(name);
    if (!tool) return { ok: false, error: { error: `unknown tool "${name}"`, tools: TOOLS.map(t => t.name) } };
    const p = parseArgs(tool, argsText);
    if (p.error) return { ok: false, error: p.error };
    try {
      return { ok: true, result: await tool.run(p.args) };
    } catch (e) {
      if (e && e.name === "AbortError") throw e;
      return { ok: false, error: toolError(e) };
    }
  }

  /** Graph actions called together: each checked, then all played as one motion (tresGraph.batch).
   *  -> one { ok, result } / { ok: false, error } per call, in order. */
  async function runActs(calls) {
    const prepared = calls.map(tc => {
      const tool = BY_NAME.get(tc.function.name), p = parseArgs(tool, tc.function.arguments);
      return p.error ? { error: p.error } : { make: () => tool.prep(p.args) };
    });
    const makes = prepared.filter(p => p.make).map(p => p.make);
    let outs;
    try { outs = makes.length ? await tresGraph.batch(makes) : []; }
    catch (e) {
      if (!(e && e.name === "Interrupted")) throw e;
      outs = makes.map(() => ({ ok: false, error: e }));   // dropped before it played
    }
    let k = 0;
    return prepared.map(p => {
      if (!p.make) return { ok: false, error: p.error };
      const o = outs[k++];
      return o.ok ? { ok: true, result: o.result } : { ok: false, error: toolError(o.error) };
    });
  }

  // ------------------------------------------------------------------------------------------ //
  // prompt and context
  // ------------------------------------------------------------------------------------------ //
  function nodeIndex() {
    return [...nodes].sort(byGroupThenName).map(n => {
      const kind = n.type === "option" ? `option/${n.kind}` : n.type === "relation" ? `relation/${n.rkind}` : n.type;
      const text = String(n.desc || n.def || n.when || "").replace(/\s+/g, " ").trim();
      const m = text.match(/^(.+?[.!?])(\s|$)/);
      let s = m ? m[1] : text;
      if (s.length > 100) s = s.slice(0, 99) + "…";
      return `${n.id} | ${kind}${n.type === "option" && !n.primary ? " (older UNO only)" : ""} | ${s}`;
    }).join("\n");
  }

  function systemPrompt() {
    const meta = GRAPH.meta;
    const unoStatus = agent.uno.ok ? "The UNO tools are available."
      : `The UNO tools are not available in this session (${agent.uno.error || "no UNO clone"}): say so if the user asks about the code.`;
    return String(AGENT_PROMPT || "You explain UNO's option graph.\n\n{{NODE_INDEX}}")
      .replaceAll("{{UNO_VERSION}}", meta.uno_version).replaceAll("{{UNO_COMMIT}}", meta.uno_commit || "unknown")
      .replaceAll("{{UNO_STATUS}}", unoStatus).replaceAll("{{NODE_INDEX}}", nodeIndex());
  }

  function contextBlock() {
    const acts = eventsSince(agent.lastSeq, { actor: "user", limit: 20 });
    const v = tresGraph.view(), f = v.filters;
    const on = Object.entries({ "solver states": f.states, features: f.features, "matters edges": f.matters,
      "primary version only": f.primary_only, "hide unconnected": f.hide_unconnected, "neighbours only": f.neighbours_only })
      .filter(([, x]) => x).map(([k]) => k);
    const lines = ["[Graph context, written by the page, not typed by the user]"];
    lines.push(acts.length ? "User actions since their last message:" : "User actions since their last message: none.");
    for (const e of acts) lines.push(`- ${describeEvent(e)}`);
    lines.push(`Now: focus ${v.focus || "none"}; highlight ${v.highlight ? `${v.highlight.ids.join(", ")} (${v.highlight.mode})` : "none"}; `
      + `layout ${v.layout}; filters on: ${on.join(", ") || "none"}; relations ${f.relations ? f.relations.join(", ") : "hidden"}`
      + (v.moved.length ? `; nodes you moved: ${v.moved.join(", ")}` : ""));
    if (agentQueue.takeInterrupted()) lines.push("The user interrupted your last animation: follow their lead.");
    lines.push("[End of graph context]");
    return lines.join("\n");
  }

  /** The request messages: system prompt + history; old tool results shortened. */
  function buildMessages() {
    const userIdx = agent.history.map((m, i) => (m.role === "user" ? i : -1)).filter(i => i >= 0);
    const cut = userIdx.length > KEEP_FULL_TURNS ? userIdx[userIdx.length - KEEP_FULL_TURNS] : 0;
    const msgs = [{ role: "system", content: agent.system }];
    agent.history.forEach((m, i) => {
      if (m.role === "user") msgs.push({ role: "user", content: m.content });
      else if (m.role === "assistant") {
        const out = { role: "assistant", content: m.content || (m.tool_calls ? null : "") };
        if (m.tool_calls) out.tool_calls = m.tool_calls;
        msgs.push(out);
      } else if (m.role === "tool") {
        const c = i < cut && m.content.length > SHORTENED
          ? m.content.slice(0, SHORTENED) + "… (shortened: call the tool again for the full result)" : m.content;
        msgs.push({ role: "tool", tool_call_id: m.tool_call_id, content: c });
      }
    });
    return msgs;
  }

  // ------------------------------------------------------------------------------------------ //
  // history
  // ------------------------------------------------------------------------------------------ //
  function save() {
    try { sessionStorage.setItem(STORE, JSON.stringify({ model: agent.model, history: agent.history })); }
    catch (e) { /* storage full or refused: the chat still works for this page */ }
  }
  function load() {
    try {
      const s = JSON.parse(sessionStorage.getItem(STORE) || "null");
      if (s && Array.isArray(s.history)) { agent.history = s.history; if (s.model) agent.model = s.model; }
    } catch (e) { agent.history = []; }
  }

  /** Tell the chat panel; a display error must never stop the agent. */
  const emit = (name, ...args) => {
    const f = agent.ui && agent.ui[name];
    if (!f) return;
    try { f(...args); } catch (e) { console.warn(`chat panel (${name}):`, e); }
  };

  // ------------------------------------------------------------------------------------------ //
  // the loop
  // ------------------------------------------------------------------------------------------ //
  async function send(text) {
    text = String(text || "").trim();
    if (!text) return;
    if (agent.busy) throw new Error("the agent is still answering");
    if (!agent.adapter) throw new Error("no model is connected");
    if (!agent.system) agent.system = systemPrompt();
    const ctx = contextBlock();
    agent.lastSeq = eventLog.seq;
    agent.history.push({ role: "user", content: `${ctx}\n\n${text}`, display: text, t: Date.now() });
    save();
    emit("onUser", text);
    agent.busy = true;
    agent.controller = new AbortController();
    const signal = agent.controller.signal;
    emit("onBusy", true);
    let rounds = 0;
    try {
      while (true) {
        if (rounds >= MAX_ROUNDS) {
          note(`Stopped after ${MAX_ROUNDS} tool rounds. Ask again to continue.`);
          break;
        }
        emit("onAssistantStart");
        const reply = await agent.adapter.chat({ model: agent.model, messages: buildMessages(), tools: toolDefs(),
          signal, onText: t => emit("onDelta", t) });
        const calls = (reply.tool_calls || []).filter(c => c && c.function && c.function.name);
        const msg = { role: "assistant", content: reply.content || "", t: Date.now() };
        if (calls.length) msg.tool_calls = calls.map(c => ({ id: c.id || `call_${Math.random().toString(36).slice(2, 10)}`,
          type: "function", function: { name: c.function.name, arguments: c.function.arguments || "{}" } }));
        if (reply.usage) msg.usage = reply.usage;
        agent.history.push(msg);
        save();
        emit("onAssistant", msg);
        if (!calls.length) break;
        rounds++;
        const tcs = msg.tool_calls;
        for (let i = 0; i < tcs.length;) {
          if (signal.aborted) { cancelRest(tcs.slice(i)); throw abortError(); }
          const group = [tcs[i]];                // graph actions in a row play as one motion
          if (isAct(tcs[i])) while (i + group.length < tcs.length && isAct(tcs[i + group.length])) group.push(tcs[i + group.length]);
          for (const tc of group) emit("onToolStart", tc);
          let results;
          try {
            results = isAct(tcs[i]) ? await runActs(group) : [await runTool(tcs[i].function.name, tcs[i].function.arguments)];
          } catch (e) {
            if (e && e.name === "AbortError") { cancelRest(tcs.slice(i)); throw e; }
            throw e;
          }
          group.forEach((tc, k) => {
            const res = results[k];
            let content = JSON.stringify(res.ok ? res.result : res.error);
            if (content.length > RESULT_MAX) content = content.slice(0, RESULT_MAX) + "… (cut: ask for less, e.g. a narrower line range)";
            const tm = { role: "tool", tool_call_id: tc.id, name: tc.function.name, content, is_error: !res.ok };
            agent.history.push(tm);
            save();
            emit("onToolDone", tc, tm);
          });
          i += group.length;
        }
      }
    } catch (e) {
      if (e && e.name === "AbortError") note("Stopped.");
      else {
        const msg = String((e && e.message) || e);
        note(`The model request failed: ${msg}` + (/\b(401|403)\b/.test(msg) ? " Check the address and your key with API…." : ""), true);
      }
    } finally {
      const used = turnUsage(agent.history.length - 1);
      if (used) note(`Tokens for this question: ${used.input} in, ${used.output} out (${used.calls} model call${used.calls === 1 ? "" : "s"}).`, false, "usage");
      agent.busy = false;
      agent.controller = null;
      save();
      emit("onBusy", false);
    }
  }

  /** Token counts summed over the model calls since the last user message (null if none reported). */
  function turnUsage(end) {
    let i = end;
    while (i >= 0 && agent.history[i].role !== "user") i--;
    let input = 0, output = 0, calls = 0;
    for (const m of agent.history.slice(i + 1, end + 1)) {
      if (m.role !== "assistant" || !m.usage) continue;
      input += m.usage.prompt_tokens ?? m.usage.input_tokens ?? 0;
      output += m.usage.completion_tokens ?? m.usage.output_tokens ?? 0;
      calls++;
    }
    return calls ? { input, output, calls } : null;
  }

  /** Tool calls that will not run still need a result, or the next request is malformed. */
  function cancelRest(calls) {
    for (const tc of calls) {
      const tm = { role: "tool", tool_call_id: tc.id, name: tc.function.name,
        content: JSON.stringify({ error: "not run: the user stopped the agent" }), is_error: true };
      agent.history.push(tm);
      emit("onToolDone", tc, tm);
    }
  }

  function note(text, error = false, kind = null) {
    agent.history.push(Object.assign({ role: "note", content: text, error, t: Date.now() }, kind ? { kind } : {}));
    emit("onNote", text, error, kind);
  }

  function stop() {
    if (agent.controller) agent.controller.abort();
    agentQueue.interrupt();
  }

  function newChat() {
    if (agent.busy) stop();
    agent.history = [];
    agent.lastSeq = eventLog.seq;
    try { sessionStorage.removeItem(STORE); } catch (e) { /* ignore */ }
    emit("onReset");
  }

  function useAdapter(adapter, model) {
    agent.adapter = adapter;
    if (model) agent.model = model;
    save();
    emit("onReady");
  }

  /** Over http(s) with the helper's token: check the helper and turn the chat on. */
  async function boot() {
    if (!/^https?:$/.test(location.protocol)) return false;      // opened from disk: the static graph
    const q = new URLSearchParams(location.search);
    if (q.get("token")) {
      try { sessionStorage.setItem(TOKEN_STORE, q.get("token")); } catch (e) { /* ignore */ }
      agent.token = q.get("token");
      q.delete("token");
      const rest = q.toString();
      try { history.replaceState(null, "", location.pathname + (rest ? `?${rest}` : "") + location.hash); } catch (e) { /* ignore */ }
    } else {
      try { agent.token = sessionStorage.getItem(TOKEN_STORE); } catch (e) { agent.token = null; }
    }
    if (!agent.token) return false;
    let health;
    try { health = await apiJson("/api/health"); } catch (e) { return false; }   // not served by the helper
    agent.health = health;
    agent.uno = health.uno || { ok: false };
    agent.llmConfigured = !!(health.llm && health.llm.configured);
    load();
    agent.enabled = true;
    emit("onEnabled", health);
    if (health.llm && health.llm.disabled) return true;           // --no-llm: graph and UNO only
    if (agent.llmConfigured) await connectModel();
    else await openSetup();                                     // ask for the address and the key
    return true;
  }

  /** Use the helper's model API: the OpenAI-format adapter and the model menu. */
  async function connectModel() {
    useAdapter(openaiCompatAdapter({ api }), agent.model);
    try {
      const m = await apiJson("/api/llm/models");
      agent.models = m.models || [];
      if (!agent.model || !agent.models.includes(agent.model)) agent.model = preferredModel(agent.models);
      emit("onModels", agent.models, agent.model);
    } catch (e) {
      emit("onNote", `Could not list the models: ${e.message}`, true);
    }
  }

  // ------------------------------------------------------------------------------------------ //
  // setting the model API up from the page (the key goes to the helper's memory, nowhere else)
  // ------------------------------------------------------------------------------------------ //
  const getApiConfig = () => apiJson("/api/llm/config");
  async function openSetup() {
    const c = await getApiConfig();
    emit("onSetup", c);
    return c;
  }
  /** body: { base_url } and/or { key }. -> the config (address, saved addresses, has_key; never the key) */
  async function configureApi(body) {
    const c = await apiJson("/api/llm/config", { method: "POST", body });
    agent.llmConfigured = !!c.configured;
    return c;
  }
  async function finishSetup() {
    const c = await getApiConfig();
    agent.llmConfigured = !!c.configured;
    if (!c.configured) throw new Error("the model API still needs an address and a key");
    await connectModel();
    emit("onSetupDone", c);
  }

  function preferredModel(models) {
    let saved = null;
    try { saved = localStorage.getItem("tres-model"); } catch (e) { /* ignore */ }
    return models.includes(saved) ? saved : models[0] || null;
  }

  function setModel(m) {
    agent.model = m;
    try { localStorage.setItem("tres-model", m); } catch (e) { /* ignore */ }
    save();
  }

  // ------------------------------------------------------------------------------------------ //
  // transcripts and tours
  // ------------------------------------------------------------------------------------------ //
  /** The conversation and its tool calls, for "Export" (no token or key is ever in it). */
  function transcript() {
    return {
      format: "tres-graph-agent-transcript/1", exported: new Date().toISOString(),
      uno_version: GRAPH.meta.uno_version, uno_commit: GRAPH.meta.uno_commit, model: agent.model,
      messages: agent.history.map(m => Object.assign({}, m)),
    };
  }

  /** The graph actions of a transcript, in order: a tour replays them one step at a time. A
   *  transcript is data from a file: only the graph-action tools run, each checked as usual. */
  function tourSteps(tr) {
    const steps = [];
    for (const m of (tr && Array.isArray(tr.messages)) ? tr.messages : []) {
      if (!m || m.role !== "assistant" || !Array.isArray(m.tool_calls)) continue;
      for (const tc of m.tool_calls) {
        const tool = tc && tc.function && BY_NAME.get(tc.function.name);
        if (tool && tool.kind === "act") steps.push({ name: tool.name, arguments: String(tc.function.arguments || "{}") });
      }
    }
    return steps;
  }

  const tour = { steps: [], i: 0, running: false };
  async function startTour(tr) {
    tour.steps = tourSteps(tr);
    tour.i = 0;
    await tresGraph.reset();
    emit("onTour", tour);
    return tour.steps.length;
  }
  async function tourNext() {
    if (tour.running || tour.i >= tour.steps.length) return null;
    tour.running = true;
    const step = tour.steps[tour.i++];
    try { return await runTool(step.name, step.arguments); }
    finally { tour.running = false; emit("onTour", tour); }
  }
  function endTour() { tour.steps = []; tour.i = 0; emit("onTour", tour); }

  const agent = {
    enabled: false, adapter: null, model: null, models: [], history: [], busy: false, controller: null,
    token: null, health: null, uno: { ok: false }, llmConfigured: false, lastSeq: 0, system: null, ui: null,
    send, stop, newChat, useAdapter, boot, setModel, api, apiJson, runTool, runActs, validate, toolDefs,
    systemPrompt, contextBlock, buildMessages, nodeIndex, limits: { MAX_ROUNDS, RESULT_MAX, KEEP_FULL_TURNS },
    transcript, tourSteps, startTour, tourNext, endTour, tour,
    getApiConfig, openSetup, configureApi, finishSetup,
    TOOLS,
  };
  return agent;
})();
window.tresAgent = tresAgent;
