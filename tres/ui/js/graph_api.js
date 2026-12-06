"use strict";
// window.tresGraph: the one interface through which the agent (and the checks) read and change
// the graph. Read commands return plain JSON at once. Act commands check their arguments at once
// (an unknown id throws GraphError with the closest ids), then play one at a time through
// agentQueue and resolve to plain JSON when their animation is over ({interrupted: true} if the
// user cut it short). Inlined after the graph script, whose state and functions it uses.

class GraphError extends Error {
  constructor(message, extra = {}) { super(message); this.name = "GraphError"; Object.assign(this, extra); }
}

const tresGraph = (() => {
  const MAX_IDS = 40, MAX_NOTES = 12, NOTE_LEN = 200, NARRATION_LEN = 600;
  const NODE_TYPES = ["option", "state", "feature", "relation"];
  const narrationEl = document.getElementById("narration");

  // the dependency graph with solver states as nodes (what the side panel lists), and the relations
  const push = (m, k, v) => (m.get(k) || m.set(k, []).get(k)).push(v);
  const indexOf = list => {
    const out = new Map(), inn = new Map();
    for (const e of list) { push(out, e.s, e); push(inn, e.t, e); }
    return { out, inn };
  };
  const DEP = indexOf(edges.filter(e => e.via !== "expanded" && ["reads", "effective", "defines"].includes(e.type)));
  const REL = indexOf(edges.filter(e => e.via !== "expanded" && (e.type === "rel-in" || e.type === "rel-out")));

  // ------------------------------------------------------------------------------------------ //
  // ids
  // ------------------------------------------------------------------------------------------ //
  function lev(a, b) {
    if (Math.abs(a.length - b.length) > 8) return 99;
    let prev = Array.from({ length: b.length + 1 }, (_, j) => j);
    for (let i = 1; i <= a.length; i++) {
      const cur = [i];
      for (let j = 1; j <= b.length; j++)
        cur[j] = Math.min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (a[i - 1] === b[j - 1] ? 0 : 1));
      prev = cur;
    }
    return prev[b.length];
  }

  /** The 5 node ids closest to q: same name, then prefix / substring, then edit distance. */
  function suggest(q) {
    const s = String(q).toLowerCase().replace(/^(state|feat|rel):/, "");
    return nodes.map(n => {
      const l = n.label.toLowerCase();
      const score = l === s ? 0 : l.startsWith(s) || s.startsWith(l) ? 1 : l.includes(s) || s.includes(l) ? 2
        : 3 + lev(l, s) / Math.max(l.length, s.length);
      return [score, n.id];
    }).sort((a, b) => a[0] - b[0] || a[1].localeCompare(b[1])).slice(0, 5).map(x => x[1]);
  }

  /** A node id, or (when unique) a node's label, e.g. "FUNNEL" for "state:FUNNEL". */
  function resolve(id) {
    if (typeof id !== "string" || !id) throw new GraphError("a node id must be a non-empty string");
    if (byId.has(id)) return id;
    const byLabel = nodes.filter(n => n.label === id);
    if (byLabel.length === 1) return byLabel[0].id;
    throw new GraphError(`unknown node id "${id}"`, { suggestions: suggest(id) });
  }

  function resolveMany(ids, { min = 1 } = {}) {
    if (!Array.isArray(ids)) throw new GraphError("ids must be a list of node ids");
    if (ids.length < min) throw new GraphError(`give at least ${min} node id${min === 1 ? "" : "s"}`);
    if (ids.length > MAX_IDS) throw new GraphError(`at most ${MAX_IDS} ids per call (got ${ids.length})`);
    const bad = [], out = [];
    for (const id of ids) {
      try { const r = resolve(id); if (!out.includes(r)) out.push(r); }
      catch (e) { bad.push({ id, suggestions: e.suggestions || [] }); }
    }
    if (bad.length) throw new GraphError(`unknown node id${bad.length > 1 ? "s" : ""}: ${bad.map(b => `"${b.id}"`).join(", ")}`,
      { suggestions: bad.flatMap(b => b.suggestions).slice(0, 8), unknown: bad });
    return out;
  }

  // ------------------------------------------------------------------------------------------ //
  // read
  // ------------------------------------------------------------------------------------------ //
  const kindOf = n => (n.type === "option" ? n.kind : n.type === "relation" ? n.rkind : n.type);
  function firstSentence(text, max = 100) {
    const t = String(text || "").replace(/\s+/g, " ").trim();
    const m = t.match(/^(.+?[.!?])(\s|$)/);
    const s = m ? m[1] : t;
    return s.length > max ? s.slice(0, max - 1) + "…" : s;
  }
  function brief(n) {
    const out = { id: n.id, type: n.type, kind: kindOf(n) };
    if (n.label !== n.id) out.label = n.label;
    const s = firstSentence(n.desc || n.def || n.when || "");
    if (s) out.summary = s;
    return out;
  }
  const edgeBrief = (e, other) => Object.assign({ id: other, edge: e.type }, e.text ? { text: e.text } : {});
  const isEmpty = v => v === null || v === undefined || v === "" || (Array.isArray(v) && !v.length)
    || (typeof v === "object" && !Array.isArray(v) && !Object.keys(v).length);

  function find(query, { types, limit = 10 } = {}) {
    const q = String(query || "").trim().toLowerCase();
    if (!q) throw new GraphError("empty query");
    if (types && (!Array.isArray(types) || types.some(t => !NODE_TYPES.includes(t))))
      throw new GraphError(`types must be a list of ${NODE_TYPES.join(", ")}`);
    const words = q.split(/\s+/);
    const scored = [];
    for (const n of nodes) {
      if (types && !types.includes(n.type)) continue;
      const id = n.id.toLowerCase(), label = n.label.toLowerCase();
      const text = [n.desc, n.note, n.def, n.when, n.active].filter(Boolean).join(" ").toLowerCase();
      let s = 0;
      if (id === q || label === q) s = 100;
      else if (label.startsWith(q)) s = 80;
      else if (label.includes(q) || id.includes(q)) s = 60;
      else if (words.every(w => label.includes(w) || text.includes(w))) s = 30 + 5 * words.filter(w => label.includes(w)).length;
      if (s) scored.push([s, n]);
    }
    scored.sort((a, b) => b[0] - a[0] || a[1].label.localeCompare(b[1].label));
    const k = Math.max(1, Math.min(Number(limit) || 10, 50));
    return { query: String(query), count: scored.length, results: scored.slice(0, k).map(([, n]) => brief(n)) };
  }

  function node(id) {
    const n = byId.get(resolve(id));
    const out = { id: n.id, label: n.label, type: n.type };
    const put = (k, v) => { if (!isEmpty(v)) out[k] = v; };
    if (n.type === "option") {
      put("kind", n.kind);
      put("description", n.desc);
      put("note", n.note);
      put("default", n.default_source === "preset" ? "set by preset" : n.default);
      put("defaults_by_version", n.defaults_by_version);
      put("values", n.values);
      put("availability", n.availability);
      put("group", n.group);
      put("role", n.role);
      put("read_when", n.active);
      put("effective_when", n.effective);
      put("special_values", n.special);
    } else if (n.type === "state") {
      put("definition", n.def);
      put("description", n.desc);
    } else if (n.type === "feature") {
      put("description", n.desc);
    } else {
      put("kind", n.rkind);
      put("when", n.when);
      put("status", n.status);
      put("observed_on", n.observed_on);
      put("note", n.note);
      put("details", n.details);
    }
    put("evidence", (n.evidence || []).map(e => e.text));
    put("depends_on", (DEP.inn.get(n.id) || []).map(e => edgeBrief(e, e.s)));
    put("needed_by", (DEP.out.get(n.id) || []).map(e => edgeBrief(e, e.t)));
    if (n.type === "relation") {
      put("inputs", (REL.inn.get(n.id) || []).map(e => e.s));
      put("targets", (REL.out.get(n.id) || []).map(e => e.t));
    } else {
      put("relations", [...new Set([...(REL.out.get(n.id) || []).map(e => e.t), ...(REL.inn.get(n.id) || []).map(e => e.s)])]
        .filter(r => byId.get(r).type === "relation"));
    }
    out.visible = current.vis.has(n.id);
    if (state.hidden.has(n.id)) out.hidden = true;
    if (current.anchors.has(n.id)) out.highlighted = true;
    return out;
  }

  function neighbours(id, { direction = "both", depth = 1, include_relations = false } = {}) {
    const start = resolve(id);
    if (!["up", "down", "both"].includes(direction)) throw new GraphError('direction must be "up", "down" or "both"');
    const D = Math.max(1, Math.min(Number(depth) || 1, 5)), CAP = 60;
    const walk = dir => {
      const seen = new Map([[start, null]]), out = [];
      let frontier = [start], truncated = false;
      for (let d = 1; d <= D && frontier.length; d++) {
        const next = [];
        for (const cur of frontier) {
          const es = [...((dir === "up" ? DEP.inn : DEP.out).get(cur) || []),
            ...(include_relations ? ((dir === "up" ? REL.inn : REL.out).get(cur) || []) : [])];
          for (const e of es) {
            const other = dir === "up" ? e.s : e.t;
            if (seen.has(other)) continue;
            if (out.length >= CAP) { truncated = true; continue; }
            seen.set(other, cur);
            next.push(other);
            out.push(Object.assign({ id: other, distance: d, edge: e.type, via: cur }, e.text ? { text: e.text } : {}));
          }
        }
        frontier = next;
      }
      return { out, truncated };
    };
    const res = { id: start };
    if (direction !== "down") { const w = walk("up"); res.up = w.out; if (w.truncated) res.up_truncated = true; }
    if (direction !== "up") { const w = walk("down"); res.down = w.out; if (w.truncated) res.down_truncated = true; }
    return res;
  }

  /** Shortest dependency path; "down" = to depends on from, "up" = from depends on to. */
  function path(from, to) {
    const a = resolve(from), b = resolve(to);
    const bfs = (s, t) => {
      const prev = new Map([[s, null]]);
      let frontier = [s];
      while (frontier.length && !prev.has(t)) {
        const next = [];
        for (const cur of frontier) for (const e of DEP.out.get(cur) || []) {
          if (prev.has(e.t)) continue;
          prev.set(e.t, e);
          next.push(e.t);
        }
        frontier = next;
      }
      if (!prev.has(t)) return null;
      const steps = [];
      for (let cur = t; prev.get(cur); cur = prev.get(cur).s) steps.unshift(prev.get(cur));
      return steps;
    };
    const fmt = (steps, direction, meaning) => ({
      found: true, direction, meaning,
      nodes: [steps[0].s, ...steps.map(e => e.t)],
      steps: steps.map(e => Object.assign({ from: e.s, to: e.t, edge: e.type }, e.text ? { text: e.text } : {})),
    });
    if (a === b) return { found: true, direction: "same", nodes: [a], steps: [] };
    let steps = bfs(a, b);
    if (steps) return fmt(steps, "down", `${b} depends on ${a}`);
    steps = bfs(b, a);
    if (steps) return fmt(steps, "up", `${a} depends on ${b}`);
    return { found: false, from: a, to: b, meaning: "neither depends on the other" };
  }

  function filters() {
    return {
      states: state.showStates, features: state.showFeatures, effective: state.showEffective,
      relations: state.showRelations ? [...state.relKinds].sort() : false,
      primary_only: state.primaryOnly, hide_unconnected: state.hideUnconnected,
      neighbours_only: state.neighboursOnly, all_labels: state.allLabels,
    };
  }

  function view() {
    const counts = {};
    for (const id of current.vis) { const t = byId.get(id).type; counts[t] = (counts[t] || 0) + 1; }
    return {
      focus: state.focus,
      highlight: state.highlight ? { ids: state.highlight.ids, mode: state.highlight.mode,
        numbered: !!state.highlight.labels && Object.values(state.highlight.labels).every(v => /^\d+$/.test(v)),
        labels: state.highlight.labels || null } : null,
      layout: state.layout, filters: filters(),
      visible: { nodes: counts, edges: current.E.length },
      moved: [...agentPos[state.layout].keys()],
      order: state.order.groups || state.order.first.length || state.order.last.length ? state.order : "default",
      hidden: state.hidden.size ? { count: state.hidden.size, ids: [...state.hidden].sort().slice(0, 60) } : null,
      notes: Object.fromEntries(notes),
      narration: narrationEl.hidden ? null : narrationEl.textContent,
    };
  }

  function selection() {
    const recent = eventLog.items.filter(e => e.actor === "user" && e.type === "focus").map(e => e.id).reverse();
    return {
      focus: state.focus,
      highlighted: state.highlight ? state.highlight.ids : [],
      recent_user_focus: [...new Set(recent)].slice(0, 5),
    };
  }

  // ------------------------------------------------------------------------------------------ //
  // act. Each command is checked at once, then queued. When it plays, a synchronous step changes
  // the state and lays the graph out where it ends up (nothing is painted in between); then one
  // motion takes every node from where it was drawn to where it ends up, the camera moving with
  // them. batch() plays several steps as one motion: the agent's actions in one reply.
  // ------------------------------------------------------------------------------------------ //
  const snapshot = () => new Map(nodes.filter(n => current.vis.has(n.id)).map(n => [n.id, { x: n.x, y: n.y }]));
  const sameSet = (a, b) => a.size === b.size && [...a].every(x => b.has(x));
  const litIds = () => [...new Set([...current.anchors, ...current.up, ...current.down])];
  const visibleOf = ids => ids.filter(id => current.vis.has(id));

  /** Redraw after a state change, laying the graph out again if the visible set changed. */
  function relayout() {
    const before = new Set(current.vis);
    update({ layout: "none", fitView: false });
    if (!sameSet(before, current.vis)) update({ layout: "settle", fitView: false });
  }

  /** Put nodes where the agent places them (kept across re-layouts until reset). */
  function place(targets) {
    for (const [id, p] of targets) {
      agentPos[state.layout].set(id, p);
      const n = byId.get(id);
      n.x = p.x; n.y = p.y;
      if (state.layout === "force") { n.fx = p.x; n.fy = p.y; }
    }
  }

  /** One motion from the positions drawn before the steps (from) to where they put the nodes.
   *  cameras: what each step asks to show (undefined: stay; null: everything; ids: these). */
  function animate(from, cameras) {
    const finals = snapshot(), targets = new Map();
    for (const [id, p] of finals) {
      const o = from.get(id);
      if (!o) continue;                            // newly shown: appears where it ends up
      targets.set(id, p);
      const n = byId.get(id);
      n.x = o.x; n.y = o.y;
    }
    ticked();
    const asked = cameras.filter(c => c !== undefined);
    const cam = !asked.length ? undefined : asked.some(c => c === null) ? null : [...new Set(asked.flat())];
    return Promise.all([tween(targets), cam === undefined ? null : camera(cam, finals)]);
  }

  /** A graph action from another tab first brings the graph's tab to the front. */
  function bringGraphTab() {
    if (typeof tresShell !== "undefined" && tresShell.active() && tresShell.active() !== "graph")
      asAgent(() => tresShell.show("graph", { via: "agent" }));
  }

  /** Queue one command: its step, then one motion. */
  function act(step) {
    return agentQueue.run(async alive => {
      bringGraphTab();
      const from = snapshot();
      const out = asAgent(step);
      await animate(from, [out.camera]);
      return Object.assign({ ok: true }, out.result, alive() ? {} : { interrupted: true });
    });
  }

  /** Queue several commands as one motion. makeSteps: functions that check their arguments and
   *  return a step (prepare.*), run in order; one failing does not stop the others.
   *  -> [{ok: true, result} | {ok: false, error}] in the same order. */
  function batch(makeSteps) {
    return agentQueue.run(async alive => {
      bringGraphTab();
      const from = snapshot();
      const outs = asAgent(() => makeSteps.map(make => {
        try { return Object.assign({ ok: true }, make()()); } catch (error) { return { ok: false, error }; }
      }));
      await animate(from, outs.filter(o => o.ok).map(o => o.camera));
      const cut = alive() ? {} : { interrupted: true };
      return outs.map(o => (o.ok ? { ok: true, result: Object.assign({ ok: true }, o.result, cut) } : o));
    });
  }

  // prepare.X(args): check the arguments (throws GraphError) and return the step, which changes
  // the state and returns { result, camera }.
  const prepare = {};

  prepare.highlight = (ids, { mode = "closure", numbered = false, fit = true, labels = null } = {}) => {
    const list = resolveMany(ids);
    if (!["closure", "only"].includes(mode)) throw new GraphError('mode must be "closure" or "only"');
    if (labels && numbered) throw new GraphError("give labels or numbered, not both");
    if (labels && (typeof labels !== "object" || Object.entries(labels).some(([k, v]) => !list.includes(k) || String(v).length > 6)))
      throw new GraphError("labels: {id: short text (6 characters at most)} for highlighted ids");
    return () => {
      logEvent("highlight", { ids: list, mode });
      revealNodes(list);
      state.focus = null;
      state.highlight = { ids: list, mode, labels: labels ? Object.fromEntries(Object.entries(labels).map(([k, v]) => [k, String(v)]))
        : numbered ? Object.fromEntries(list.map((id, i) => [id, String(i + 1)])) : null };
      writeHash();
      relayout();
      return { result: { highlighted: list, mode, lit: litIds().length }, camera: fit ? litIds() : undefined };
    };
  };

  prepare.focus = id => {
    const nid = resolve(id);
    return () => {
      logEvent("focus", { id: nid, via: "agent" });
      revealNodes([nid]);
      state.focus = nid;
      state.highlight = null;
      writeHash();
      relayout();
      return { result: { focus: nid, upstream: current.up.size, downstream: current.down.size }, camera: litIds() };
    };
  };

  prepare.clear = () => () => {
    logEvent("clear", { via: "agent" });
    state.focus = null;
    state.highlight = null;
    writeHash();
    relayout();
    return { result: { cleared: true } };
  };

  prepare.fit = ids => {
    const list = ids && ids.length ? resolveMany(ids) : null;
    return () => {
      logEvent("fit", { ids: list });
      if (list) revealNodes(list);
      relayout();
      return { result: { fitted: list || "all visible nodes" }, camera: list ? visibleOf(list) : null };
    };
  };

  /** Positions for ids as a row, a column or a small tree, beside `near` or around their centre. */
  function arrangeTargets(list, as, nearId, gap) {
    const ns = list.map(id => byId.get(id)), near = nearId ? byId.get(nearId) : null;
    const ax = near ? near.x : d3.mean(ns, n => n.x), ay = near ? near.y : d3.mean(ns, n => n.y);
    const width = n => (n.type === "state" ? n.w : 2 * n.r + 4 + n.lw);
    const t = new Map();
    if (as === "column") {
      const step = gap || 28;
      const x = near ? ax + rightExtent(near) + 60 + (ns[0].type === "state" ? ns[0].w / 2 : ns[0].r) : ax;
      const y0 = ay - ((ns.length - 1) * step) / 2;
      ns.forEach((n, i) => t.set(n.id, { x, y: y0 + i * step }));
    } else if (as === "row") {
      const g = gap || 24, total = d3.sum(ns, width) + g * (ns.length - 1);
      let x = ax - total / 2;
      const y = near ? ay + 60 : ay;
      for (const n of ns) { t.set(n.id, { x: x + leftExtent(n), y }); x += width(n) + g; }
    } else {                                       // a small tree of the ids' own dependencies
      const inSet = new Set(list), layer = new Map(), onStack = new Set();
      const depth = id => {
        if (layer.has(id)) return layer.get(id);
        onStack.add(id);
        let d = 0;
        for (const e of DEP.inn.get(id) || []) if (inSet.has(e.s) && e.s !== id && !onStack.has(e.s)) d = Math.max(d, depth(e.s) + 1);
        onStack.delete(id);
        layer.set(id, d);
        return d;
      };
      list.forEach(depth);
      const L = 1 + Math.max(...layer.values());
      const lr = state.layout !== "tree-td";
      const cols = Array.from({ length: L }, () => []);
      for (const n of [...ns].sort(byGroupThenName)) cols[layer.get(n.id)].push(n);
      const step = gap || (lr ? 28 : 0);
      const colX = [];                             // left → right: columns as wide as their labels
      let x = 0;
      for (let i = 0; i < L; i++) { colX[i] = x; x += (d3.max(cols[i], width) || 0) + 70; }
      const ox = near ? ax + rightExtent(near) + 80 : ax - (lr ? x - 70 : 0) / 2, oy = ay;
      cols.forEach((col, i) => {
        if (lr) col.forEach((n, j) => t.set(n.id, { x: ox + colX[i] + leftExtent(n), y: oy + (j - (col.length - 1) / 2) * step }));
        else {
          const total = d3.sum(col, width) + 20 * (col.length - 1);
          let cx = (near ? ox : ax) - total / 2;
          for (const n of col) { t.set(n.id, { x: cx + leftExtent(n), y: oy + i * 90 }); cx += width(n) + 20; }
        }
      });
    }
    return t;
  }

  prepare.arrange = (ids, { as = "column", near = null, gap = null } = {}) => {
    const list = resolveMany(ids);
    if (!["row", "column", "tree"].includes(as)) throw new GraphError('as must be "row", "column" or "tree"');
    const nearId = near ? resolve(near) : null;
    if (nearId && list.includes(nearId)) throw new GraphError("near must not be one of the ids being arranged");
    if (gap !== null && gap !== undefined && !(gap >= 8 && gap <= 300)) throw new GraphError("gap must be between 8 and 300");
    return () => {
      logEvent("arrange", { ids: list, as, near: nearId });
      revealNodes(nearId ? [...list, nearId] : list);
      for (const id of list) agentPos[state.layout].set(id, { x: byId.get(id).x, y: byId.get(id).y });  // keep them shown
      relayout();
      place(arrangeTargets(list, as, nearId, gap));
      return { result: { arranged: list, as, near: nearId }, camera: nearId ? [...list, nearId] : list };
    };
  };

  prepare.move = (id, { next_to = null, side = "right", gap = 40, dx, dy } = {}) => {
    const nid = resolve(id);
    const other = next_to ? resolve(next_to) : null;
    if (other === nid) throw new GraphError("a node cannot move next to itself");
    if (!other && dx === undefined && dy === undefined) throw new GraphError("give next_to, or dx and/or dy");
    if (!["left", "right", "above", "below"].includes(side)) throw new GraphError('side must be "left", "right", "above" or "below"');
    for (const [k, v] of [["dx", dx], ["dy", dy], ["gap", gap]])
      if (v !== undefined && (typeof v !== "number" || !isFinite(v) || Math.abs(v) > 2000)) throw new GraphError(`${k} must be a number within ±2000`);
    return () => {
      logEvent("move", { id: nid, next_to: other });
      revealNodes(other ? [nid, other] : [nid]);
      agentPos[state.layout].set(nid, { x: byId.get(nid).x, y: byId.get(nid).y });
      relayout();
      const n = byId.get(nid);
      let x = n.x + (dx || 0), y = n.y + (dy || 0);
      if (other) {
        const o = byId.get(other);
        if (side === "right") { x = o.x + rightExtent(o) + gap + leftExtent(n); y = o.y; }
        if (side === "left") { x = o.x - leftExtent(o) - gap - rightExtent(n); y = o.y; }
        if (side === "above") { x = o.x; y = o.y - gap; }
        if (side === "below") { x = o.x; y = o.y + gap; }
      }
      place(new Map([[nid, { x, y }]]));
      return { result: { moved: nid, next_to: other, side: other ? side : null } };
    };
  };

  prepare.annotate = (id, text) => {
    const nid = resolve(id);
    if (typeof text !== "string" || !text.trim()) throw new GraphError("text must be a non-empty string");
    if (!notes.has(nid) && notes.size >= MAX_NOTES) throw new GraphError(`at most ${MAX_NOTES} notes; remove one with unannotate`);
    const t = text.trim(), truncated = t.length > NOTE_LEN;
    return () => {
      logEvent("annotate", { id: nid });
      revealNodes([nid]);
      notes.set(nid, truncated ? t.slice(0, NOTE_LEN - 1) + "…" : t);
      relayout();
      drawNotes();
      return { result: Object.assign({ annotated: nid }, truncated ? { truncated_to: NOTE_LEN } : {}) };
    };
  };

  prepare.unannotate = id => {
    const nid = id ? resolve(id) : null;
    return () => {
      logEvent("unannotate", { id: nid });
      if (nid) notes.delete(nid); else notes.clear();
      relayout();
      drawNotes();
      return { result: { removed: nid || "all notes" } };
    };
  };

  prepare.narrate = text => {
    if (typeof text !== "string") throw new GraphError("text must be a string (empty to remove the caption)");
    const t = text.trim(), truncated = t.length > NARRATION_LEN;
    return () => {
      logEvent("narrate");
      narrationEl.textContent = truncated ? t.slice(0, NARRATION_LEN - 1) + "…" : t;
      narrationEl.hidden = !t;
      return { result: Object.assign({ narration: t ? "shown" : "removed" }, truncated ? { truncated_to: NARRATION_LEN } : {}) };
    };
  };

  const FILTER_KEYS = {
    states: "showStates", features: "showFeatures", effective: "showEffective", primary_only: "primaryOnly",
    hide_unconnected: "hideUnconnected", neighbours_only: "neighboursOnly", all_labels: "allLabels",
  };
  prepare.filter = (opts = {}) => {
    if (typeof opts !== "object" || opts === null || Array.isArray(opts)) throw new GraphError("filter takes an object");
    const bad = Object.keys(opts).filter(k => !(k in FILTER_KEYS) && k !== "relations");
    if (bad.length) throw new GraphError(`unknown filter${bad.length > 1 ? "s" : ""}: ${bad.join(", ")}`,
      { suggestions: [...Object.keys(FILTER_KEYS), "relations"] });
    for (const [k, v] of Object.entries(opts)) {
      if (k === "relations") {
        if (typeof v !== "boolean" && !(Array.isArray(v) && v.every(x => relKinds.includes(x))))
          throw new GraphError(`relations must be true, false or a list of kinds: ${relKinds.join(", ")}`);
      } else if (typeof v !== "boolean") throw new GraphError(`${k} must be true or false`);
    }
    return () => {
      logEvent("filter", { key: "agent", value: opts });
      for (const [k, v] of Object.entries(opts)) {
        if (k === "relations") {
          state.showRelations = v === true || Array.isArray(v);
          if (Array.isArray(v)) state.relKinds = new Set(v);
        } else state[FILTER_KEYS[k]] = v;
      }
      syncControls();
      svg.classed("all-labels", state.allLabels);
      relayout();
      return { result: { filters: filters() }, camera: current.anchors.size ? litIds() : null };
    };
  };

  prepare.setLayout = name => {
    if (!LAYOUTS.includes(name)) throw new GraphError(`layout must be one of ${LAYOUTS.join(", ")}`);
    return () => {
      logEvent("layout", { value: name });
      state.layout = name;
      for (const n of nodes) n.fx = n.fy = null;
      layoutSelect.value = name;
      writeHash();
      update({ layout: "settle", fitView: false });
      return { result: { layout: name }, camera: current.anchors.size ? litIds() : null };
    };
  };

  /** The order inside every tree layer (columns left → right, rows top → down), re-laid out with
   *  the layout's own spacing and centring. groups: listed first, in order; first / last: nodes
   *  to the top / bottom of their own layer. groups: [] alone restores the default order. */
  prepare.reorder = ({ groups = null, first = [], last = [] } = {}) => {
    if (groups !== null && (!Array.isArray(groups) || groups.some(g => !GROUPS.includes(g)) || new Set(groups).size !== groups.length))
      throw new GraphError(`groups must be distinct group names from: ${GROUPS.join(", ")}`);
    const f = first && first.length ? resolveMany(first) : [];
    const l = last && last.length ? resolveMany(last) : [];
    if (groups === null && !f.length && !l.length) throw new GraphError("give groups, first and/or last (groups: [] restores the default order)");
    if (f.some(id => l.includes(id))) throw new GraphError("a node cannot be both first and last");
    return () => {
      logEvent("reorder", { groups, first: f, last: l });
      state.order = { groups: groups && groups.length ? [...groups] : null, first: f, last: l };
      if (state.layout === "force") relayout();         // no layers to reorder
      else update({ layout: "settle", fitView: false });
      return { result: { order: view().order, applies_to: state.layout === "force"
        ? "the tree layouts (the force layout has no columns)" : state.layout === "tree-td" ? "every row" : "every column" } };
    };
  };

  /** Hide nodes for now: they and their edges leave the view and the layout closes the gaps.
   *  ids and/or groups (all the nodes of a group). Undone by unhide, reset or the user's Show all. */
  prepare.hide = ({ ids = [], groups = [] } = {}) => {
    const list = ids && ids.length ? resolveMany(ids) : [];
    if (!Array.isArray(groups) || groups.some(g => !GROUPS.includes(g)))
      throw new GraphError(`groups must be group names from: ${GROUPS.join(", ")}`);
    if (!list.length && !groups.length) throw new GraphError("give ids and/or groups to hide");
    return () => {
      const add = [...new Set([...list, ...nodes.filter(n => groups.includes(groupOf(n))).map(n => n.id)])];
      const before = state.hidden.size;
      logEvent("hide", { ids: list, groups });
      for (const id of add) state.hidden.add(id);
      if (state.focus && state.hidden.has(state.focus)) state.focus = null;
      if (state.highlight) {
        const left = state.highlight.ids.filter(id => !state.hidden.has(id));
        state.highlight = left.length ? Object.assign({}, state.highlight, { ids: left }) : null;
      }
      writeHash();
      relayout();
      return { result: { hid: state.hidden.size - before, hidden_now: state.hidden.size, visible_now: current.vis.size },
        camera: current.anchors.size ? litIds() : null };
    };
  };

  /** Show hidden nodes again: ids, groups, or all. */
  prepare.unhide = ({ ids = [], groups = [], all = false } = {}) => {
    const list = ids && ids.length ? resolveMany(ids) : [];
    if (!Array.isArray(groups) || groups.some(g => !GROUPS.includes(g)))
      throw new GraphError(`groups must be group names from: ${GROUPS.join(", ")}`);
    if (!all && !list.length && !groups.length) throw new GraphError("give ids, groups or all: true");
    return () => {
      const before = state.hidden.size;
      logEvent("unhide", { ids: list, groups, all });
      for (const id of [...state.hidden])
        if (all || list.includes(id) || groups.includes(groupOf(byId.get(id)))) state.hidden.delete(id);
      writeHash();
      relayout();
      return { result: { shown: before - state.hidden.size, hidden_now: state.hidden.size },
        camera: current.anchors.size ? litIds() : null };
    };
  };

  prepare.reset = () => () => {
    logEvent("reset");
    state.order = defaultView().order;
    state.hidden = new Set();
    for (const m of Object.values(agentPos)) m.clear();
    notes.clear();
    narrationEl.textContent = "";
    narrationEl.hidden = true;
    state.focus = null;
    state.highlight = null;
    for (const n of nodes) n.fx = n.fy = null;
    writeHash();
    update({ layout: "settle", fitView: false });
    return { result: { reset: true }, camera: null };
  };

  // the commands: check now (GraphError at once), play later
  const command = name => (...args) => act(prepare[name](...args));
  const [highlight, focus, clear, fitTo, arrange, move, annotate, unannotate, narrate, filter, setLayout, reset, reorder, hide, unhide] =
    ["highlight", "focus", "clear", "fit", "arrange", "move", "annotate", "unannotate", "narrate", "filter", "setLayout", "reset", "reorder",
      "hide", "unhide"]
      .map(command);

  return {
    // read
    find, node, neighbours, path, view, selection, suggest,
    // act
    highlight, focus, clear, fit: fitTo, arrange, move, annotate, unannotate, narrate, filter, setLayout, reset, reorder,
    hide, unhide,
    // several commands as one motion: batch([() => prepare.move(...), ...])
    prepare, batch,
    GraphError, limits: { MAX_IDS, MAX_NOTES, NOTE_LEN, NARRATION_LEN },
  };
})();
window.tresGraph = tresGraph;

// The page's internals, for the checks (tres/ui/tests/pages): the page's security policy forbids
// eval, so they read state through this object instead.
window.tresPage = {
  state, nodes, byId, eventLog, eventsSince, describeEvent, agentQueue, MOTION, agentPos, notes, meta: GRAPH.meta,
  get current() { return current; },
};
