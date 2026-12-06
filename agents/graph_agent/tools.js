"use strict";
// The graph agent: explains UNO's run-time options on the option graph and drives the graph view.
// This is its definition for the shared loop (agents/core/js/loop.js):
//   - its tools: the page's graph commands (tresGraph, tres/ui/js/graph_api.js) and UNO's source
//     at the catalogue's commit, read through the local helper (tres/ui/serve.py);
//   - its instructions: prompt.md (inlined by tres/ui/build_frontend.py) plus the node index;
//   - the context block telling it what the user did on the graph since their last message;
//   - one-line summaries of its tool calls, for the chat panel.
// It runs in the TRES front end, which loads it after the loop; agents/tres_agent/tools.js then
// makes the page's one agent from these parts and the pool tools (window.graphAgentParts).

const GRAPH_AGENT_PROMPT = /*__PROMPT:agents/graph_agent/prompt.md__*/null;
const GRAPH_AGENT_SKILLS = /*__SKILLS:agents/graph_agent/skills__*/null;    // skills/<name>/SKILL.md

const graphAgent = (() => {
  // ------------------------------------------------------------------------------------------ //
  // tools: "read" answer at once; "act" (a step, tresGraph.prepare.*) play together with the other
  // actions of the same reply as one motion; "uno" read UNO's source through the helper
  // ------------------------------------------------------------------------------------------ //
  const str = (description, extra) => Object.assign({ type: "string", description }, extra);
  const id = str("A node id, e.g. hessian_model, state:FUNNEL, feat:constrained, rel:inv_highs_quasi_newton.");
  const ids = { type: "array", items: { type: "string" }, minItems: 1, maxItems: 40, description: "Node ids (at most 40)." };
  const bool = description => ({ type: "boolean", description });
  const obj = (properties, required = []) => ({ type: "object", properties, required });

  const read = (name, description, parameters, run) => ({ name, description, parameters, kind: "read", run });
  const act = (name, description, parameters, prep) => ({ name, description, parameters, kind: "act", prep });
  const unoTool = (name, description, parameters, run) =>
    ({ name, description, parameters, kind: "uno", run, available: ctx => !!ctx.uno.ok });
  const tresOk = ctx => !!(ctx.health && ctx.health.tres && ctx.health.tres.ok);
  const tresTool = (name, description, parameters, run) =>
    ({ name, description, parameters, kind: "code", run, available: tresOk });

  /** Read a repository through the local server: "uno" (UNO's source) or "tres" (TRES's code). */
  function readRepo(ctx, repo, what, params) {
    const info = repo === "uno" ? ctx.uno : (ctx.health && ctx.health.tres) || {};
    if (!info.ok) throw new Error(`${repo === "uno" ? "UNO source" : "TRES's code"} not available: ${info.error || "the local server cannot read it"}`);
    const q = new URLSearchParams();
    for (const [k, v] of Object.entries(params)) if (v !== undefined && v !== null) q.set(k, String(v));
    return ctx.apiJson(`/api/${repo}/${what}?${q}`, { signal: ctx.signal });
  }
  const uno = (ctx, what, params) => readRepo(ctx, "uno", what, params);

  const tools = [
    read("find_nodes", "Search nodes by id, name or words in their description; returns ids and one-line summaries.",
      obj({ query: str("Text to search for."), types: { type: "array", items: { type: "string", enum: ["option", "state", "feature", "relation"] },
        description: "Only these node types." }, limit: { type: "integer", minimum: 1, maximum: 50, description: "Default 10." } }, ["query"]),
      a => tresGraph.find(a.query, a)),
    read("get_node", "Everything the catalogue says about one node: description, default, values, when UNO reads it, when its value takes effect, solver-state definition, evidence, direct dependencies and dependents, relations.",
      obj({ id }, ["id"]), a => tresGraph.node(a.id)),
    read("get_neighbours", "Nodes a node depends on (up) and that depend on it (down), to a depth.",
      obj({ id, direction: str("up, down or both (default).", { enum: ["up", "down", "both"] }),
        depth: { type: "integer", minimum: 1, maximum: 5, description: "Default 1." },
        include_relations: bool("Also follow relation edges.") }, ["id"]),
      a => tresGraph.neighbours(a.id, a)),
    read("get_path", "The shortest dependency chain between two nodes, in whichever direction exists.",
      obj({ from: id, to: id }, ["from", "to"]), a => tresGraph.path(a.from, a.to)),
    read("get_view", "What the graph shows now: focus, highlight, layout, filters, visible counts, moved nodes, notes, caption.",
      obj({}), () => tresGraph.view()),
    read("get_selection", "What the user has selected: the focused node and the nodes they focused most recently.",
      obj({}), () => tresGraph.selection()),

    act("highlight", "Light nodes for the user. mode closure (default) also lights everything they depend on and everything that depends on them, as a click does; mode only lights just these nodes and the edges between them. Replaces any focus or earlier highlight.",
      obj({ ids, mode: str("closure (default) or only.", { enum: ["closure", "only"] }),
        numbered: bool("Number the nodes 1, 2, … in the given order (for step-by-step explanations)."),
        fit: bool("Zoom to them (default true).") }, ["ids"]),
      a => tresGraph.prepare.highlight(a.ids, a)),
    act("focus", "Focus one node exactly as a user click does: lights its closure and shows its details in the side panel.",
      obj({ id }, ["id"]), a => tresGraph.prepare.focus(a.id)),
    act("clear", "Remove the focus and the highlight.", obj({}), () => tresGraph.prepare.clear()),
    act("fit", "Pan and zoom to these nodes (all visible nodes if none).", obj({ ids: Object.assign({}, ids, { minItems: 0 }) }),
      a => tresGraph.prepare.fit(a.ids)),
    act("arrange", "Place nodes as a row, a column, or a small tree of their own dependencies, beside another node (near) or where they are. Positions are kept until reset_view.",
      obj({ ids, as: str("row, column (default) or tree.", { enum: ["row", "column", "tree"] }),
        near: str("Place them beside this node."), gap: { type: "number", minimum: 8, maximum: 300, description: "Spacing in pixels." } }, ["ids"]),
      a => tresGraph.prepare.arrange(a.ids, a)),
    act("move", "Move one node next to another (side: right, left, above, below) or by dx/dy pixels.",
      obj({ id, next_to: str("The node to move it next to."), side: str("right (default), left, above or below.", { enum: ["right", "left", "above", "below"] }),
        gap: { type: "number", minimum: 8, maximum: 300 }, dx: { type: "number", minimum: -2000, maximum: 2000 },
        dy: { type: "number", minimum: -2000, maximum: 2000 } }, ["id"]),
      a => tresGraph.prepare.move(a.id, a)),
    act("annotate", "Pin a short note (at most 200 characters) beside a node.", obj({ id, text: str("The note.") }, ["id", "text"]),
      a => tresGraph.prepare.annotate(a.id, a.text)),
    act("unannotate", "Remove the note on a node (all notes if no id).", obj({ id }), a => tresGraph.prepare.unannotate(a.id)),
    act("narrate", "Show a short caption (at most 600 characters) above the side panel; an empty text removes it.",
      obj({ text: str("The caption.") }, ["text"]), a => tresGraph.prepare.narrate(a.text)),
    act("set_filters", "Change what the graph shows. Only the given filters change.",
      obj({ states: bool("Show solver states as nodes."), features: bool("Show problem features."),
        effective: bool("Show 'effective' edges (when an option's value takes effect)."), relations: bool("Show relation nodes."),
        relation_kinds: { type: "array", items: { type: "string", enum: relKinds }, description: "Show relation nodes of these kinds only." },
        primary_only: bool(`Hide options that only older UNO versions have.`), hide_unconnected: bool("Hide options with no edges."),
        neighbours_only: bool("Show only the focus or highlight and its closure."), all_labels: bool("Show every node name.") }),
      a => {
        const f = Object.assign({}, a);
        if (f.relation_kinds) { f.relations = f.relation_kinds; delete f.relation_kinds; }
        return tresGraph.prepare.filter(f);
      }),
    act("reorder", "Change the order of the nodes inside every column of the tree (top to bottom in the left-to-right tree; left to right in the top-down tree), then let the layout place them again with its own spacing and centring: the columns stay where they are. groups: node groups to put first, in this order; the others follow in the default order (state, feature, ingredient, discrete, numeric, relation). first / last: nodes to put at the top / bottom of their own column. groups: [] alone restores the default order. Kept until reset_view.",
      obj({ groups: { type: "array", items: { type: "string", enum: GROUPS }, description: "Groups to put first, in this order: state (solver states), feature, ingredient, discrete, numeric, relation." },
        first: Object.assign({}, ids, { minItems: 0, description: "Nodes to put at the top of their own column (at most 40)." }),
        last: Object.assign({}, ids, { minItems: 0, description: "Nodes to put at the bottom of their own column (at most 40)." }) }),
      a => tresGraph.prepare.reorder(a)),
    act("hide", "Hide nodes for now, when the user asks or to clear an explanation: they and their edges leave the view and the layout closes the gaps with its own spacing. ids and/or groups (every node of a group). The user sees that nodes are hidden and can show them again; unhide or reset_view brings them back.",
      obj({ ids: Object.assign({}, ids, { minItems: 0 }), groups: { type: "array", items: { type: "string", enum: GROUPS },
        description: "Hide every node of these groups: state, feature, ingredient, discrete, numeric, relation." } }),
      a => tresGraph.prepare.hide(a)),
    act("unhide", "Show hidden nodes again: ids, groups, or all.",
      obj({ ids: Object.assign({}, ids, { minItems: 0 }), groups: { type: "array", items: { type: "string", enum: GROUPS } },
        all: bool("Show every hidden node again.") }),
      a => tresGraph.prepare.unhide(a)),
    act("set_layout", "Switch the layout: tree-lr (left to right, the default), tree-td (top down) or force.",
      obj({ layout: str("The layout.", { enum: ["tree-lr", "tree-td", "force"] }) }, ["layout"]), a => tresGraph.prepare.setLayout(a.layout)),
    act("reset_view", "Undo the agent's changes to the view: moved nodes, notes, caption, focus, highlight, column order and hidden nodes.",
      obj({}), () => tresGraph.prepare.reset()),

    unoTool("uno_ls", "List a directory of UNO's source at the catalogue's commit.", obj({ path: str("A directory, e.g. uno/ingredients (default: the top).") }),
      (a, ctx) => uno(ctx, "ls", { path: a.path || "" })),
    unoTool("uno_read", "Read lines of a UNO source file at the catalogue's commit (at most 400 lines per call); lines come numbered.",
      obj({ path: str("A file, e.g. uno/Uno.cpp."), from: { type: "integer", minimum: 1, description: "First line (default 1)." },
        to: { type: "integer", minimum: 1, description: "Last line." } }, ["path"]),
      (a, ctx) => uno(ctx, "read", { path: a.path, from: a.from, to: a.to })),
    unoTool("uno_grep", "Search UNO's source at the catalogue's commit with an extended regular expression; returns path, line, text (at most 200 matches).",
      obj({ pattern: str("An extended regular expression."), path: str("Limit to this file or directory.") }, ["pattern"]),
      (a, ctx) => uno(ctx, "grep", { pattern: a.pattern, path: a.path || "" })),

    tresTool("tres_ls", "List a directory of TRES's code: this page, its local server and you (committed files only).",
      obj({ path: str("A directory, e.g. tres/ui or agents/graph_agent (default: the top).") }),
      (a, ctx) => readRepo(ctx, "tres", "ls", { path: a.path || "" })),
    tresTool("tres_read", "Read lines of a TRES file (at most 400 lines per call); lines come numbered. E.g. tres/ui/frontend.html for how the page looks (colours, styles), tres/ui/js/option_graph.js for the graph tab's code.",
      obj({ path: str("A file, e.g. tres/ui/frontend.html."), from: { type: "integer", minimum: 1, description: "First line (default 1)." },
        to: { type: "integer", minimum: 1, description: "Last line." } }, ["path"]),
      (a, ctx) => readRepo(ctx, "tres", "read", { path: a.path, from: a.from, to: a.to })),
    tresTool("tres_grep", "Search TRES's code with an extended regular expression; returns path, line, text (at most 200 matches).",
      obj({ pattern: str("An extended regular expression."), path: str("Limit to this file or directory.") }, ["pattern"]),
      (a, ctx) => readRepo(ctx, "tres", "grep", { pattern: a.pattern, path: a.path || "" })),
  ];

  // ------------------------------------------------------------------------------------------ //
  // instructions and context
  // ------------------------------------------------------------------------------------------ //
  /** One line per node: id | type/kind | first sentence. */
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

  function systemPrompt(ctx) {
    const meta = GRAPH.meta;
    const unoStatus = ctx.uno.ok ? "The UNO tools are available."
      : `The UNO tools are not available in this session (${ctx.uno.error || "no UNO clone"}): say so if the user asks about the code.`;
    const tres = (ctx.health && ctx.health.tres) || {};
    const tresStatus = tres.ok ? "The TRES tools are available."
      : `The TRES tools are not available in this session (${tres.error || "the local server cannot read TRES"}): say what you would need to read.`;
    return String(GRAPH_AGENT_PROMPT || "You explain UNO's option graph.\n\n{{NODE_INDEX}}")
      .replaceAll("{{UNO_VERSION}}", meta.uno_version).replaceAll("{{UNO_COMMIT}}", meta.uno_commit || "unknown")
      .replaceAll("{{UNO_STATUS}}", unoStatus).replaceAll("{{TRES_COMMIT}}", tres.commit || "unknown")
      .replaceAll("{{TRES_STATUS}}", tresStatus).replaceAll("{{SKILLS}}", ctx.skills || "")
      .replaceAll("{{NODE_INDEX}}", nodeIndex());
  }

  const seen = { seq: 0 };                         // the user's actions up to here were reported

  /** What the user did on the graph since their last message, and the view now. commit: this
   *  block goes with a message (mark those actions as reported, take the "interrupted" flag). */
  function contextBlock({ commit = false } = {}) {
    const acts = eventsSince(seen.seq, { actor: "user", limit: 20 });
    const v = tresGraph.view(), f = v.filters;
    const on = Object.entries({ "solver states": f.states, features: f.features, "effective edges": f.effective,
      "primary version only": f.primary_only, "hide unconnected": f.hide_unconnected, "neighbours only": f.neighbours_only })
      .filter(([, x]) => x).map(([k]) => k);
    const lines = ["[Graph context, written by the page, not typed by the user]"];
    lines.push(acts.length ? "User actions since their last message:" : "User actions since their last message: none.");
    for (const e of acts) lines.push(`- ${describeEvent(e)}`);
    const tab = typeof tresShell !== "undefined" && tresShell.active() ? tresShell.label(tresShell.active()) : "UNO options";
    lines.push(`Now: tab ${tab}; focus ${v.focus || "none"}; highlight ${v.highlight ? `${v.highlight.ids.join(", ")} (${v.highlight.mode})` : "none"}; `
      + `layout ${v.layout}; filters on: ${on.join(", ") || "none"}; relations ${f.relations ? f.relations.join(", ") : "hidden"}`
      + (v.moved.length ? `; nodes you moved: ${v.moved.join(", ")}` : ""));
    if (commit ? agentQueue.takeInterrupted() : agentQueue.interrupted) lines.push("The user interrupted your last animation: follow their lead.");
    lines.push("[End of graph context]");
    if (commit) seen.seq = eventLog.seq;
    return lines.join("\n");
  }

  // ------------------------------------------------------------------------------------------ //
  // the chat panel's one-line summaries of tool calls
  // ------------------------------------------------------------------------------------------ //
  const label = id => (typeof id === "string" && byId.get(id) ? byId.get(id).label : String(id ?? ""));
  const names = (list, k = 5) => {
    if (!Array.isArray(list)) return String(list ?? "");    // a malformed call: shown as given
    const l = list.map(label);
    return l.length > k ? `${l.slice(0, k).join(", ")} +${l.length - k}` : l.join(", ");
  };

  function describeCall(name, a) {
    a = a && typeof a === "object" ? a : {};
    switch (name) {
      case "find_nodes": return `searched for “${a.query}”`;
      case "get_node": return `read ${label(a.id)}`;
      case "get_neighbours": return `looked at the neighbours of ${label(a.id)}`;
      case "get_path": return `traced ${label(a.from)} → ${label(a.to)}`;
      case "get_view": return "checked the view";
      case "get_selection": return "checked your selection";
      case "highlight": return `highlighted ${names(a.ids)}`;
      case "focus": return `focused ${label(a.id)}`;
      case "clear": return "cleared the highlight";
      case "fit": return a.ids && a.ids.length ? `zoomed to ${names(a.ids)}` : "fitted the view";
      case "arrange": return `arranged ${names(a.ids, 3)} as a ${a.as || "column"}`;
      case "move": return a.next_to ? `moved ${label(a.id)} next to ${label(a.next_to)}` : `moved ${label(a.id)}`;
      case "annotate": return `noted ${label(a.id)}`;
      case "unannotate": return a.id ? `removed the note on ${label(a.id)}` : "removed the notes";
      case "narrate": return a.text ? "added a caption" : "removed the caption";
      case "set_filters": return `changed filters: ${Object.keys(a).join(", ")}`;
      case "set_layout": return `switched the layout to ${a.layout}`;
      case "reset_view": return "reset the view";
      case "reorder": return Array.isArray(a.groups) && !a.groups.length && !(a.first || []).length && !(a.last || []).length
        ? "restored the order in the columns"
        : `reordered the columns${Array.isArray(a.groups) && a.groups.length ? `: ${a.groups.join(", ")} first` : ""}`
          + ((a.first || []).length ? `; ${names(a.first, 3)} at the top` : "") + ((a.last || []).length ? `; ${names(a.last, 3)} at the bottom` : "");
      case "use_skill": return `read the skill ${a.name}`;
      case "hide": return `hid ${[Array.isArray(a.ids) && a.ids.length ? names(a.ids, 3) : "",
        Array.isArray(a.groups) && a.groups.length ? `the ${a.groups.join(", ")} nodes` : ""].filter(Boolean).join(" and ") || "nodes"}`;
      case "unhide": return a.all ? "showed all hidden nodes" : `showed ${[Array.isArray(a.ids) && a.ids.length ? names(a.ids, 3) : "",
        Array.isArray(a.groups) && a.groups.length ? `the ${a.groups.join(", ")} nodes` : ""].filter(Boolean).join(" and ") || "nodes"} again`;
      case "uno_ls": return `listed UNO ${a.path || "/"}`;
      case "uno_read": return `read UNO ${a.path}${a.from ? `:${a.from}${a.to ? `-${a.to}` : ""}` : ""}`;
      case "uno_grep": return `searched UNO for /${a.pattern}/${a.path ? ` in ${a.path}` : ""}`;
      case "tres_ls": return `listed TRES ${a.path || "/"}`;
      case "tres_read": return `read TRES ${a.path}${a.from ? `:${a.from}${a.to ? `-${a.to}` : ""}` : ""}`;
      case "tres_grep": return `searched TRES for /${a.pattern}/${a.path ? ` in ${a.path}` : ""}`;
      default: return name;
    }
  }

  return {
    name: "graph_agent", tools, skills: GRAPH_AGENT_SKILLS || [], systemPrompt, contextBlock, describeCall, nodeIndex,
    batch: makers => tresGraph.batch(makers),       // the actions of one reply: one motion
    onStop: () => agentQueue.interrupt(),           // stop the running animation too
    onNewChat: () => { seen.seq = eventLog.seq; },
    beforeTour: () => tresGraph.reset(),
    pickModel: models => newestModel(models, /haiku/i),   // start on the newest Haiku: quick and cheap
    transcriptMeta: () => ({ uno_version: GRAPH.meta.uno_version, uno_commit: GRAPH.meta.uno_commit }),
  };
})();

window.graphAgentParts = graphAgent;       // the page's agent (agents/tres_agent) is made from these
