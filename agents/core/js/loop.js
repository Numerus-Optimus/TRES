"use strict";
// The agent loop every agent in agents/ shares. createAgent(definition) makes an agent that asks
// the model, runs the tool calls it asks for, and repeats until it answers without any (at most
// 25 rounds per question). It keeps the chat history (sessionStorage: it survives a reload, not
// closing the tab), talks to the local helper (session token, health, model API setup), and
// replays exported conversations as tours. The model sits behind an adapter: adapters/
// openai_compat.js for the model API through the helper, adapters/fake.js for the checks.
// Messages are in the OpenAI format.
//
// A definition (e.g. agents/graph_agent/tools.js) is what makes an agent:
//   name                    its name (chat storage key, transcripts)
//   tools                   [{ name, description, parameters (a JSON schema), kind,
//                              run(args, ctx)          a tool that answers, or
//                              prep(args, ctx)         an action: checks its arguments and returns
//                                                      a step; consecutive actions run via batch()
//                              available?(ctx), skill? }]  offered only when true; a tool with
//                                                    a `skill` only once that skill is loaded
//                              changes?, notice?(result, args)  a `run` tool that changes something
//                                                    (changes: true): Stop while it runs gives
//                                                    "outcome unknown" (the request may have
//                                                    landed); notice: a line for the chat after it
//                              untrusted?, view?     untrusted: its results are other people's text
//                                                    (web pages): for the rest of the turn the
//                                                    agent's changes are refused, but for those
//                                                    that only change what the page shows (view)
//   systemPrompt(ctx)       its instructions (built once per chat); ctx.skills is the skills
//                           section, to place where {{SKILLS}} is (else it is added at the end)
//   skills?                 [{ name, description, load: "always" | "on_demand", body }]
//                           (agents/core/skills.py builds them from skills/<name>/SKILL.md):
//                           "always" ones join the instructions; "on_demand" ones are listed and
//                           loaded with the use_skill tool the loop adds
//   contextBlock(opts)      text put before each user message; opts.commit: it goes with one
//   batch?(makers)          run action steps together (e.g. as one animation)
//   describeCall?(name, a)  one line for the chat panel's tool chips
//   pickModel?(models)      the model to start with (e.g. newestModel(models, /haiku/i)); else the first
//   onStop?, onNewChat?, beforeTour?, transcriptMeta?    optional hooks
// ctx, given to tools and hooks: { uno, health, api, apiJson, history, signal }.

function createAgent(def) {
  const MAX_ROUNDS = 25, RESULT_MAX = 24000, KEEP_FULL_TURNS = 3, SHORTENED = 300;
  const STORE = `tres-chat-${def.name}-v1`, TOKEN_STORE = "tres-token";

  // ------------------------------------------------------------------------------------------ //
  // skills: "always" ones join the instructions; "on_demand" ones are listed by name and
  // description, and the agent loads one with use_skill when it applies
  // ------------------------------------------------------------------------------------------ //
  const SKILLS = (def.skills || []).filter(sk => sk && sk.name && sk.body);
  const ON_DEMAND = SKILLS.filter(sk => sk.load !== "always");
  const useSkill = {
    name: "use_skill", kind: "read",
    description: "Load one of your skills (listed in your instructions under Skills): its instructions come back. Load a skill when its description says it applies, before you act.",
    parameters: { type: "object", properties: { name: { type: "string", enum: ON_DEMAND.map(sk => sk.name),
      description: "The skill's name." } }, required: ["name"] },
    run: a => { const sk = ON_DEMAND.find(x => x.name === a.name); return { skill: sk.name, instructions: sk.body }; },
  };

  /** The skills part of the instructions ("" without skills). */
  function skillsSection() {
    if (!SKILLS.length) return "";
    const out = ["# Skills", "", "Skills add to these instructions. Follow them as part of your instructions."];
    for (const sk of SKILLS.filter(x => x.load === "always")) out.push("", `## Skill: ${sk.name} (always on)`, "", sk.body.trim());
    if (ON_DEMAND.length) {
      out.push("", "## Skills to load when they apply", "", "Load one with use_skill when its description fits what you are about to do:");
      for (const sk of ON_DEMAND) out.push(`- ${sk.name}: ${sk.description}`);
    }
    return out.join("\n");
  }

  /** The agent's instructions with its skills: where its prompt says {{SKILLS}}, else at the end. */
  function instructions() {
    const section = skillsSection();
    const text = String(def.systemPrompt(Object.assign(ctx(), { skills: section })));
    if (!section || text.includes(section)) return text.replaceAll("{{SKILLS}}", "");
    return text.includes("{{SKILLS}}") ? text.replaceAll("{{SKILLS}}", section) : `${text}\n\n${section}`;
  }

  const TOOLS = [...def.tools, ...(ON_DEMAND.length ? [useSkill] : [])];
  const BY_NAME = new Map(TOOLS.map(t => [t.name, t]));
  const ctx = () => ({ uno: agent.uno, health: agent.health, api, apiJson, history: agent.history, loaded: loadedSkills(),
    signal: agent.controller ? agent.controller.signal : undefined });

  /** The skills in play in this chat: the "always" ones and those loaded with use_skill. A tool
   *  with a `skill` is offered only once its skill is in play, so the tools sent with every
   *  request grow with what the chat is about. */
  function loadedSkills() {
    const out = new Set(SKILLS.filter(x => x.load === "always").map(x => x.name));
    for (const m of (agent && agent.history) || []) {
      for (const tc of (m.role === "assistant" && m.tool_calls) || []) {
        if (!tc.function || tc.function.name !== "use_skill") continue;
        try { out.add(JSON.parse(tc.function.arguments || "{}").name); } catch (e) { /* malformed: not loaded */ }
      }
    }
    return out;
  }

  // ------------------------------------------------------------------------------------------ //
  // tools
  // ------------------------------------------------------------------------------------------ //
  /** The tools in the OpenAI format (no additionalProperties: some gateways refuse it; the
   *  page checks for unknown arguments itself). */
  function toolDefs() {
    const c = ctx();
    return TOOLS.filter(t => (!t.available || t.available(c)) && (!t.skill || c.loaded.has(t.skill)))
      .map(t => ({ type: "function", function: { name: t.name, description: t.description, parameters: t.parameters } }));
  }

  /** Check a value against the small JSON-schema subset the tools use; an error text or null. */
  function validate(schema, v, where = "arguments") {
    if (schema.enum && !schema.enum.includes(v)) return `${where} must be one of ${schema.enum.join(", ")}`;
    switch (schema.type) {
      case "object": {
        if (v === null || typeof v !== "object" || Array.isArray(v)) return `${where} must be an object`;
        for (const k of schema.required || []) if (!(k in v)) return `${where}.${k} is required`;
        if (!schema.properties) return null;           // no properties listed: any keys (e.g. option -> value)
        for (const [k, x] of Object.entries(v)) {
          if (!(k in schema.properties))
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

  const isAct = tc => !!((tc && tc.function && BY_NAME.get(tc.function.name)) || {}).prep;

  /** Run action steps: the definition's batch() (together), else one after another. */
  function runSteps(makers) {
    if (def.batch) return def.batch(makers);
    return Promise.resolve(makers.map(make => {
      try { return Object.assign({ ok: true }, { result: make()().result }); } catch (error) { return { ok: false, error }; }
    }));
  }

  /** Whether this turn (since the user's last message) read other people's text: a web page could
   *  hold words meant to steer the agent, so what it changes then waits for the user. */
  function readOutside() {
    for (let i = agent.history.length - 1; i >= 0 && agent.history[i].role !== "user"; i--) {
      const m = agent.history[i];
      if (m.role === "tool" && !m.is_error && (BY_NAME.get(m.name) || {}).untrusted) return true;
    }
    return false;
  }

  /** Run one tool call. -> { ok, result } or { ok: false, error: {error, suggestions?} } */
  async function runTool(name, argsText) {
    const tool = BY_NAME.get(name);
    if (!tool) return { ok: false, error: { error: `unknown tool "${name}"`, tools: TOOLS.map(t => t.name) } };
    if (tool.skill && !loadedSkills().has(tool.skill))
      return { ok: false, error: { error: `load the skill "${tool.skill}" first (use_skill), then call ${name}` } };
    const p = parseArgs(tool, argsText);
    if (p.error) return { ok: false, error: p.error };
    if (tool.changes && !tool.view && readOutside())
      return { ok: false, error: { error: "not run: you read the web in this turn, so changes wait for the user. Say what you would do and ask; if they agree in their next message, do it then, without searching again first" } };
    try {
      if (tool.prep) {
        const [o] = await runSteps([() => tool.prep(p.args, ctx())]);
        if (!o.ok) throw o.error;
        return { ok: true, result: o.result };
      }
      const result = await untilStopped(tool, p.args, Promise.resolve(tool.run(p.args, ctx())));
      if (tool.notice) { const n = tool.notice(result, p.args); if (n) note(n, false, "notice"); }
      return { ok: true, result };
    } catch (e) {
      if (e && e.name === "AbortError") throw e;
      if (e && e.name === "OutcomeUnknown") return { ok: false, error: { error: e.message } };
      return { ok: false, error: toolError(e) };
    }
  }

  /** A run tool's promise, or Stop: a read just stops; a change may have reached the server
   *  already, so it reports "outcome unknown", and the chat says how it ended when it does. */
  function untilStopped(tool, args, work) {
    const sig = agent.controller && agent.controller.signal;
    if (!sig) return work;
    return new Promise((resolve, reject) => {
      let done = false;
      const onAbort = () => {
        if (done) return;
        done = true;
        if (!tool.changes) { reject(stoppedError()); return; }
        const what = def.describeCall ? def.describeCall(tool.name, args) : tool.name;
        work.then(() => note(`After you stopped me, this finished: ${what}.`, false, "late"),
          e => note(`After you stopped me, this failed: ${what}: ${String((e && e.message) || e)}`, true, "late"));
        reject(Object.assign(new Error(`stopped while it was running: the change ("${what}") may or may not have been made; read the pool to see`),
          { name: "OutcomeUnknown" }));
      };
      if (sig.aborted) { onAbort(); return; }
      sig.addEventListener("abort", onAbort, { once: true });
      work.then(v => { if (!done) { done = true; sig.removeEventListener("abort", onAbort); resolve(v); } },
        e => { if (!done) { done = true; sig.removeEventListener("abort", onAbort); reject(e); } });
    });
  }

  function stoppedError() {
    try { return new DOMException("the user stopped the agent", "AbortError"); }
    catch (e) { return Object.assign(new Error("the user stopped the agent"), { name: "AbortError" }); }
  }

  /** Actions called together: each checked, then all run together (runSteps).
   *  -> one { ok, result } / { ok: false, error } per call, in order. */
  async function runActs(calls) {
    const prepared = calls.map(tc => {
      const tool = BY_NAME.get(tc.function.name), p = parseArgs(tool, tc.function.arguments);
      return p.error ? { error: p.error } : { make: () => tool.prep(p.args, ctx()) };
    });
    const makes = prepared.filter(p => p.make).map(p => p.make);
    let outs;
    try { outs = makes.length ? await runSteps(makes) : []; }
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
  // the local helper
  // ------------------------------------------------------------------------------------------ //
  async function api(path, { method = "GET", body, signal } = {}) {
    return fetch(path, {
      method, signal, headers: Object.assign({ "X-TRES-Token": agent.token || "" }, body ? { "Content-Type": "application/json" } : {}),
      body: body ? JSON.stringify(body) : undefined,
    });
  }

  async function apiJson(path, opts) {
    const r = await api(path, opts);
    let data = null;
    try { data = await r.json(); } catch (e) { /* not JSON */ }
    if (!r.ok) throw new Error((data && (data.error && (data.error.message || data.error))) || `HTTP ${r.status}`);
    return data;
  }

  // ------------------------------------------------------------------------------------------ //
  // messages and history
  // ------------------------------------------------------------------------------------------ //
  /** The request messages: system prompt + history; old tool results shortened. */
  function buildMessages() {
    const userIdx = agent.history.map((m, i) => (m.role === "user" ? i : -1)).filter(i => i >= 0);
    const cut = userIdx.length > KEEP_FULL_TURNS ? userIdx[userIdx.length - KEEP_FULL_TURNS] : 0;
    const skillCalls = new Set();                      // a loaded skill's instructions are never shortened
    for (const m of agent.history) for (const tc of (m.role === "assistant" && m.tool_calls) || [])
      if (tc.function && tc.function.name === "use_skill") skillCalls.add(tc.id);
    const msgs = [{ role: "system", content: agent.system }];
    agent.history.forEach((m, i) => {
      if (m.role === "user") msgs.push({ role: "user", content: m.content });
      else if (m.role === "assistant") {
        const out = { role: "assistant", content: m.content || (m.tool_calls ? null : "") };
        if (m.tool_calls) out.tool_calls = m.tool_calls;
        msgs.push(out);
      } else if (m.role === "tool") {
        const c = i < cut && m.content.length > SHORTENED && !skillCalls.has(m.tool_call_id)
          ? m.content.slice(0, SHORTENED) + "… (shortened: call the tool again for the full result)" : m.content;
        msgs.push({ role: "tool", tool_call_id: m.tool_call_id, content: c });
      }
    });
    return msgs;
  }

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
  /** The user's message. about: what it is about on the page, { label, block }: the block goes to the model, before
   *  their words; the label stays with the message, for the chat. */
  async function send(text, { about = null } = {}) {
    text = String(text || "").trim();
    if (!text) return;
    if (agent.busy) throw new Error("the agent is still answering");
    if (!agent.adapter) throw new Error("no model is connected");
    if (!agent.system) agent.system = instructions();
    const context = def.contextBlock ? def.contextBlock({ commit: true }) : "";
    agent.history.push(Object.assign({ role: "user", content: [context, about && about.block, text].filter(Boolean).join("\n\n"),
      display: text, t: Date.now() }, about ? { about: { label: about.label } } : {}));
    save();
    emit("onUser", text, about);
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
          if (signal.aborted) { cancelRest(tcs.slice(i)); throw stoppedError(); }
          const group = [tcs[i]];                // actions in a row run together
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
    if (def.onStop) def.onStop();
  }

  function newChat() {
    if (agent.busy) stop();
    agent.history = [];
    agent.system = null;
    if (def.onNewChat) def.onNewChat();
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
    if (!/^https?:$/.test(location.protocol)) return false;      // opened from disk: no helper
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
    if (health.llm && health.llm.disabled) return true;           // --no-llm: the page and UNO only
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
      // a chat that is going on keeps its model (sessionStorage); a new start takes the agent's pick
      if (!agent.model || !agent.models.includes(agent.model)) agent.model = pickModel(agent.models);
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

  /** The model to start with: the agent's pick, else the first in the list. */
  function pickModel(models) {
    const m = def.pickModel ? def.pickModel(models) : null;
    return models.includes(m) ? m : models[0] || null;
  }

  /** The model chosen in the menu: kept with this chat (until New chat or closing the tab). */
  function setModel(m) {
    agent.model = m;
    save();
  }

  // ------------------------------------------------------------------------------------------ //
  // transcripts and tours
  // ------------------------------------------------------------------------------------------ //
  /** The conversation and its tool calls, for "Export" (no token or key is ever in it). */
  function transcript() {
    return Object.assign({ format: "tres-agent-transcript/1", agent: def.name, exported: new Date().toISOString(),
      model: agent.model }, def.transcriptMeta ? def.transcriptMeta() : {},
    { messages: agent.history.map(m => Object.assign({}, m)) });
  }

  /** The actions of a transcript, in order: a tour replays them one step at a time. A
   *  transcript is data from a file: only this agent's action tools run, each checked as usual. */
  function tourSteps(tr) {
    const steps = [];
    for (const m of (tr && Array.isArray(tr.messages)) ? tr.messages : []) {
      if (!m || m.role !== "assistant" || !Array.isArray(m.tool_calls)) continue;
      for (const tc of m.tool_calls) {
        const tool = tc && tc.function && BY_NAME.get(tc.function.name);
        if (tool && tool.prep) steps.push({ name: tool.name, arguments: String(tc.function.arguments || "{}") });
      }
    }
    return steps;
  }

  const tour = { steps: [], i: 0, running: false };
  async function startTour(tr) {
    tour.steps = tourSteps(tr);
    tour.i = 0;
    if (def.beforeTour) await def.beforeTour();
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
    name: def.name, definition: def,
    enabled: false, adapter: null, model: null, models: [], history: [], busy: false, controller: null,
    token: null, health: null, uno: { ok: false }, llmConfigured: false, system: null, ui: null,
    send, stop, newChat, useAdapter, boot, setModel, pickModel, api, apiJson, runTool, runActs, validate, toolDefs, buildMessages,
    systemPrompt: instructions, skills: SKILLS,
    contextBlock: () => (def.contextBlock ? def.contextBlock() : ""),
    describeCall: (name, args) => (def.describeCall ? def.describeCall(name, args) : name),
    limits: { MAX_ROUNDS, RESULT_MAX, KEEP_FULL_TURNS },
    transcript, tourSteps, startTour, tourNext, endTour, tour,
    getApiConfig, openSetup, configureApi, finishSetup,
    tools: TOOLS,
  };
  return agent;
}
window.createAgent = createAgent;

/** The newest model whose id matches pattern, or null. The version is the first two numbers in the
 *  id ("Claude Haiku 5.5" -> 5.5, "claude-haiku-4-5-20251001" -> 4.5, "claude-3-5-haiku" -> 3.5);
 *  a date-like number (6+ digits) only breaks ties. */
function newestModel(models, pattern) {
  const key = id => {
    const nums = (String(id).match(/\d+/g) || []).map(Number);
    const version = nums.filter(n => n < 100000).slice(0, 2);
    const date = Math.max(0, ...nums.filter(n => n >= 100000));
    return [version[0] || 0, version[1] || 0, date];
  };
  const cmp = (a, b) => { const x = key(a), y = key(b); return x[0] - y[0] || x[1] - y[1] || x[2] - y[2]; };
  return (models || []).filter(m => pattern.test(m)).sort(cmp).pop() || null;
}
window.newestModel = newestModel;
