"use strict";
// The "UNO option dependencies" tab: the option graph (data, drawing, side panel, filters,
// search, multi-select, hiding, Reset view). Its globals (state, nodes, update, …) are used by
// graph_api.js, the agent and the chat panel. startOptionGraph() builds the view; the shell
// (shell.js) shows it.
const GRAPH = /*__GRAPH_DATA__*/null;

// --------------------------------------------------------------------------- //
// Data
// --------------------------------------------------------------------------- //
const LAYER_GAP = 120;
const KIND_LABEL = { ingredient: "ingredient", discrete: "discrete", numeric: "numeric" };
const REL_DEFAULT_OFF = new Set(["sets"]);           // preset bundles fan out to ~30 options each

const nodes = GRAPH.nodes.map(n => Object.assign({}, n));
const byId = new Map(nodes.map(n => [n.id, n]));
const edges = GRAPH.edges.map((e, i) => Object.assign({ key: i, s: e.source, t: e.target }, e));
for (const n of nodes) {
  if (n.type === "option") n.r = n.cls === "ingredient" ? 11 : 7;
  else if (n.type === "state") { n.w = n.label.length * 7 + 14; n.h = 20; n.r = n.w / 2; }
  else if (n.type === "feature") n.r = 7;
  else n.r = 8;
  const labelled = n.type === "feature" || n.cls === "ingredient";
  n.cr = labelled ? Math.max(n.r + 6, n.label.length * 3.2 + 6) : n.r + 6;
}
// label widths, measured once with the page font (the tree layout reserves room for them)
const measure = document.createElement("canvas").getContext("2d");
for (const n of nodes) {
  measure.font = `${n.cls === "ingredient" ? "600 " : ""}11px system-ui, -apple-system, "Segoe UI", sans-serif`;
  n.lw = n.type === "state" ? 0 : measure.measureText(n.label).width;
}
// order of the nodes within a tree layer, from the top (left, top → down): by default solver states,
// problem features (which have their layer to themselves), ingredients, discrete options, numeric
// options, relations; alphabetical within each group. state.order changes it (the agent's reorder):
// the groups it lists come first, in that order, the others after in the default order; nodes in
// order.first go to the top of their layer, those in order.last to the bottom.
const GROUP_RANK = { state: 0, feature: 1, ingredient: 2, discrete: 3, numeric: 4, relation: 5 };
const GROUPS = Object.keys(GROUP_RANK);
const groupOf = n => (n.type === "option" ? n.cls : n.type);
const groupRank = n => {
  const order = state.order, g = groupOf(n);
  const i = order && order.groups ? order.groups.indexOf(g) : -1;
  return i >= 0 ? i - GROUPS.length : GROUP_RANK[g];
};
const pinRank = n => {
  const order = state.order;
  if (!order) return 0;
  const f = order.first.indexOf(n.id), l = order.last.indexOf(n.id);
  return f >= 0 ? f - 1000 : l >= 0 ? 1000 + l : 0;
};
const byGroupThenName = (a, b) => pinRank(a) - pinRank(b) || groupRank(a) - groupRank(b) || a.label.localeCompare(b.label, "en");
const LAYOUTS = ["tree-lr", "tree-td", "force"];
const DEFAULT_LAYOUT = "tree-lr";

const relKinds = [...new Set(nodes.filter(n => n.type === "relation").map(n => n.rkind))].sort();

/** The view the page opens with (Reset view returns to it). */
const defaultView = () => ({
  focus: null, layout: DEFAULT_LAYOUT,
  highlight: null,                                 // { ids, mode: "closure" | "only", labels: {id: "1"} }
  showStates: true, showFeatures: true, showEffective: true,
  showRelations: false, relKinds: new Set(relKinds.filter(k => !REL_DEFAULT_OFF.has(k))),
  primaryOnly: true, hideUnconnected: true, neighboursOnly: false, allLabels: false,
  order: { groups: null, first: [], last: [] },    // the order inside tree layers (see byGroupThenName)
  hidden: new Set(),                               // nodes hidden for now (the agent's hide; Show all undoes)
});
const state = defaultView();

function edgeAllowed(e) {
  if (e.type === "effective" && !state.showEffective) return false;
  if (e.type === "rel-in" || e.type === "rel-out") {
    if (!state.showRelations || !state.relKinds.has(e.rkind)) return false;
  }
  if (e.via === "state" && !state.showStates) return false;
  if (e.via === "expanded" && state.showStates) return false;
  return true;
}

function nodeAllowed(n) {
  if (n.type === "state") return state.showStates;
  if (n.type === "feature") return state.showFeatures;
  if (n.type === "relation") return state.showRelations && state.relKinds.has(n.rkind);
  return !(state.primaryOnly && !n.primary);
}

function closure(start, adj) {
  const seen = new Set();
  const stack = [start];
  while (stack.length) {
    for (const m of adj.get(stack.pop()) || []) if (!seen.has(m) && m !== start) { seen.add(m); stack.push(m); }
  }
  return seen;
}

/** The visible subgraph for the current state, plus the closure of the anchors: the focused node,
 *  or else the highlighted ones ("closure" mode lights what they depend on and what depends on
 *  them, as a click does; "only" mode lights just them). */
function compute() {
  const hl = state.highlight;
  // never hidden as "unconnected": the anchors and the nodes the agent placed or annotated
  const keep = new Set([...(state.focus ? [state.focus] : hl ? hl.ids : []),
    ...agentPos[state.layout].keys(), ...notes.keys()]);
  const allowed = new Set(nodes.filter(nodeAllowed).map(n => n.id));
  let vis = new Set([...allowed].filter(id => !state.hidden.has(id)));       // hidden nodes: not drawn
  let E = edges.filter(e => edgeAllowed(e) && vis.has(e.s) && vis.has(e.t));
  if (state.hideUnconnected) {
    // a link to a hidden node still counts, so hiding a node hides that node only
    const deg = new Set(edges.filter(e => edgeAllowed(e) && allowed.has(e.s) && allowed.has(e.t)).flatMap(e => [e.s, e.t]));
    vis = new Set([...vis].filter(id => {
      const t = byId.get(id).type;
      return deg.has(id) || (t !== "option" && t !== "relation") || keep.has(id);
    }));
  }
  if (state.focus && !vis.has(state.focus)) state.focus = null;
  const anchors = new Set(state.focus ? [state.focus] : hl ? hl.ids.filter(id => vis.has(id)) : []);
  let up = new Set(), down = new Set();
  if (anchors.size && (state.focus || hl.mode !== "only")) {
    const fwd = new Map(), back = new Map();
    for (const e of E) {
      (fwd.get(e.s) || fwd.set(e.s, []).get(e.s)).push(e.t);
      (back.get(e.t) || back.set(e.t, []).get(e.t)).push(e.s);
    }
    for (const a of anchors) {
      for (const id of closure(a, back)) up.add(id);
      for (const id of closure(a, fwd)) down.add(id);
    }
  }
  if (anchors.size && state.neighboursOnly) {
    vis = new Set([...anchors, ...up, ...down]);
    E = E.filter(e => vis.has(e.s) && vis.has(e.t));
  }
  return { vis, E, up, down, anchors };
}

// --------------------------------------------------------------------------- //
// Drawing
// --------------------------------------------------------------------------- //
const svg = d3.select("#graph");
const defs = svg.append("defs");
for (const [id, cls] of [["arrow", "arrow-base"], ["arrow-up", "arrow-up"], ["arrow-down", "arrow-down"],
                         ["arrow-between", "arrow-between"]]) {
  defs.append("marker").attr("id", id).attr("viewBox", "0 -4 8 8").attr("refX", 8).attr("refY", 0)
    .attr("markerWidth", 7).attr("markerHeight", 7).attr("orient", "auto")
    .append("path").attr("d", "M0,-4L8,0L0,4Z").attr("class", cls);
}
const root = svg.append("g");
const linkLayer = root.append("g").attr("class", "links");
const nodeLayer = root.append("g").attr("class", "nodes");
const noteLayer = root.append("g").attr("class", "notes");
const tooltip = document.getElementById("tooltip");
// where the agent placed nodes, per layout (kept across re-layouts; a double-click or reset
// returns a node to its own place), and the notes it pinned beside nodes
const agentPos = Object.fromEntries(LAYOUTS.map(l => [l, new Map()]));
const notes = new Map();
const canvas = document.querySelector(".canvas");

let cameraTouched = false;                         // the user panned or zoomed: no automatic re-fit
const zoom = d3.zoom().scaleExtent([0.1, 6]).on("zoom", ev => {
  root.attr("transform", ev.transform);
  svg.classed("zoomed", ev.transform.k >= 1.4);
  if (ev.sourceEvent) cameraTouched = true;
});
svg.call(zoom).on("dblclick.zoom", null);

/** The space for the graph changed (the chat appeared, folded or was resized; the window was
 *  resized): fit again, as at start, unless the user has framed the view themselves. */
function refitAfterResize() {
  if (cameraTouched || !current.vis.size) return;
  if (state.focus) fitFocus(false);
  else if (current.anchors.size) fit(false, new Set([...current.anchors, ...current.up, ...current.down]));
  else fit(false);
}
window.addEventListener("tres:resized", refitAfterResize);
window.addEventListener("resize", refitAfterResize);
svg.on("click", ev => { if (ev.target === svg.node() && (state.focus || state.highlight)) setFocus(null, { via: "background" }); });

const lcg = d3.randomLcg(42);
for (const n of nodes) { n.x = (lcg() - 0.5) * 900; n.y = n.layer * LAYER_GAP + (lcg() - 0.5) * 40; }

const sim = d3.forceSimulation()
  .randomSource(d3.randomLcg(7))
  .force("link", d3.forceLink().id(d => d.id)
    .distance(l => (l.type === "defines" ? 45 : 70)).strength(0.2))
  .force("charge", d3.forceManyBody().strength(-170).distanceMax(450))
  .force("collide", d3.forceCollide(d => d.cr))
  .force("y", d3.forceY(d => d.layer * LAYER_GAP).strength(0.55))
  .force("x", d3.forceX(0).strength(0.03))
  .on("tick", ticked)
  .stop();

let linkSel = linkLayer.selectAll("path");
let nodeSel = nodeLayer.selectAll("g.node");
let noteSel = noteLayer.selectAll("g.note");
let current = { vis: new Set(), E: [], up: new Set(), down: new Set(), anchors: new Set() };

/** Distance from a node's centre to its outline along (ux, uy). */
function boundary(n, ux, uy) {
  if (n.type === "state") return Math.min(n.w / 2 / Math.max(Math.abs(ux), 1e-6), n.h / 2 / Math.max(Math.abs(uy), 1e-6));
  if (n.type === "feature") return Math.min(n.r / Math.max(Math.abs(ux), 1e-6), n.r / Math.max(Math.abs(uy), 1e-6));
  if (n.type === "relation") return n.r / Math.max(Math.abs(ux) + Math.abs(uy), 1e-6);
  return n.r;
}

// extent of a node (with its label, which sits to its right) along the left-to-right axis
const rightExtent = n => (n.type === "state" ? n.w / 2 : n.r + 4 + n.lw);
const leftExtent = n => (n.type === "state" ? n.w / 2 : n.r);

/** Edge geometry: a curve leaving after the source's label (left → right) or below the
 *  source (top → down) when the target lies ahead; otherwise a straight shortened line. */
function linkPath(l) {
  const s = l.source, t = l.target;
  if (state.layout === "tree-lr" && t.x - leftExtent(t) > s.x + rightExtent(s) + 4) {
    const x1 = s.x + rightExtent(s) + 3, x2 = t.x - leftExtent(t) - 2, mx = (x1 + x2) / 2;
    return `M${x1},${s.y}C${mx},${s.y} ${mx},${t.y} ${x2},${t.y}`;
  }
  if (state.layout === "tree-td" && t.y > s.y + 1) {
    const y1 = s.y + boundary(s, 0, 1), y2 = t.y - boundary(t, 0, 1) - 2, my = (y1 + y2) / 2;
    return `M${s.x},${y1}C${s.x},${my} ${t.x},${my} ${t.x},${y2}`;
  }
  const dx = t.x - s.x, dy = t.y - s.y, d = Math.hypot(dx, dy) || 1;
  const ux = dx / d, uy = dy / d;
  const a = boundary(s, ux, uy), b = boundary(t, ux, uy) + 2;
  return `M${s.x + ux * a},${s.y + uy * a}L${t.x - ux * b},${t.y - uy * b}`;
}

function ticked() {
  linkSel.attr("d", linkPath);
  nodeSel.attr("transform", d => `translate(${d.x},${d.y})`);
  noteSel.attr("transform", d => { const n = byId.get(d.id); return `translate(${n.x + 8},${n.y - 14})`; });
}

/** The agent's notes: a small box above and to the right of the node, following it. */
function drawNotes() {
  const data = [...notes].filter(([id]) => current.vis.has(id)).map(([id, text]) => ({ id, text }));
  noteSel = noteLayer.selectAll("g.note").data(data, d => d.id)
    .join(enter => enter.append("g").attr("class", "note"))
    .each(function (d) {
      const g = d3.select(this);
      g.selectAll("*").remove();
      const lines = wrapText(d.text, 38, 5);
      const rect = g.append("rect").attr("rx", 4);
      const text = g.append("text");
      lines.forEach((line, i) => text.append("tspan").attr("x", 6).attr("y", -6 - (lines.length - 1 - i) * 13).text(line));
      measure.font = `11px system-ui, -apple-system, "Segoe UI", sans-serif`;
      const w = Math.max(...lines.map(l => measure.measureText(l).width)) + 12;
      rect.attr("x", 0).attr("y", -lines.length * 13 - 6).attr("width", w).attr("height", lines.length * 13 + 6);
    });
  noteSel.raise();
}

/** Greedy word wrap into at most maxLines lines of about width characters. */
function wrapText(text, width, maxLines) {
  const lines = [];
  let line = "";
  for (const word of String(text).split(/\s+/).filter(Boolean)) {
    if (line && (line + " " + word).length > width) { lines.push(line); line = word; }
    else line = line ? `${line} ${word}` : word;
  }
  if (line) lines.push(line);
  if (lines.length > maxLines) { lines.length = maxLines; lines[maxLines - 1] += " …"; }
  return lines.length ? lines : [""];
}

/** Put the nodes the agent placed back where it placed them (after a re-layout). */
function applyAgentPositions(visNodes) {
  const placed = agentPos[state.layout];
  for (const n of visNodes) {
    const p = placed.get(n.id);
    if (!p) continue;
    n.x = p.x; n.y = p.y;
    if (state.layout === "force") { n.fx = p.x; n.fy = p.y; }
  }
}

/** Layered tree layout of the visible subgraph. Problem features form the first layer on their own;
 *  every other node sits one layer past its deepest dependency, and no earlier than the second layer,
 *  so the other sources (nothing points at them) are packed together there. Each layer is packed in
 *  byGroupThenName order, from the top (left, top → down), and centred on the middle. */
function layoutTree(visNodes, E) {
  const lr = state.layout === "tree-lr";
  const preds = new Map(visNodes.map(n => [n.id, []]));
  for (const e of E) {
    if (e.type === "rel-out") continue;          // a relation hangs after its inputs, not before its targets
    if (e.s === e.t) continue;                   // "effective when x≠0" on x itself: no ordering
    preds.get(e.t).push(e.s);
  }
  // problem features get the first layer to themselves: every other node starts at the second
  const hasFeatures = visNodes.some(n => n.type === "feature");
  const first = new Map(visNodes.map(n => [n.id, hasFeatures && n.type !== "feature" ? 1 : 0]));
  const layer = new Map(), onStack = new Set();
  const depth = id => {                          // longest path from a source; cycle-guarded
    if (layer.has(id)) return layer.get(id);
    onStack.add(id);
    let d = first.get(id);
    for (const p of preds.get(id)) if (!onStack.has(p)) d = Math.max(d, depth(p) + 1);
    onStack.delete(id);
    layer.set(id, d);
    return d;
  };
  visNodes.forEach(n => depth(n.id));
  const nLayers = 1 + Math.max(0, ...layer.values());
  const layers = Array.from({ length: nLayers }, () => []);
  for (const n of [...visNodes].sort(byGroupThenName)) layers[layer.get(n.id)].push(n);

  // room a node needs before / after its centre along the layer. Left → right, labels sit beside
  // the node so rows can be tight; top → down, an always-shown label extends to the right.
  const room = n => {
    if (lr) { const h = n.type === "state" ? 14 : n.cls === "ingredient" ? 15 : 10; return [h, h]; }
    if (n.type === "state") return [n.w / 2 + 7, n.w / 2 + 7];
    if (n.type === "feature" || n.cls === "ingredient") return [n.r + 6, n.r + 4 + n.lw + 12];
    return [n.r + 7, n.r + 7];
  };
  const pos = new Map();
  for (const ns of layers) {                      // packed in layer order, centred on the middle
    let c = 0;
    const at = ns.map(n => { const [lo, hi] = room(n); const w = c + lo; c += lo + hi; return w; });
    const mid = at.length ? (at[0] + at[at.length - 1]) / 2 : 0;
    ns.forEach((n, i) => pos.set(n.id, at[i] - mid));
  }

  const along = [];                               // position of each layer on the layer axis
  if (lr) {
    let x = 0;
    for (let L = 0; L < nLayers; L++) {
      if (L > 0) x += d3.max(layers[L], leftExtent) || 0;
      along[L] = x;
      x += (d3.max(layers[L], rightExtent) || 0) + 90;
    }
  } else {
    for (let L = 0; L < nLayers; L++) along[L] = L * 120;
  }
  for (const n of visNodes) {
    const a = along[layer.get(n.id)], b = pos.get(n.id);
    if (lr) { n.x = a; n.y = b; } else { n.x = b; n.y = a; }
    n.tx = n.x; n.ty = n.y;
    n.fx = n.fy = null;
  }
  nodeSel.classed("pinned", false);
}

function drawShape(g, n) {
  // click / hover area: the shape plus a small margin, never into the next row of a tree layer
  // (rows are at least 20 px apart, 24 px next to a solver state; see room() in layoutTree)
  if (n.type === "state") {
    g.append("rect").attr("class", "hit").attr("x", -n.w / 2 - 4).attr("y", -n.h / 2 - 3)
      .attr("width", n.w + 8).attr("height", n.h + 6);
  } else {
    g.append("circle").attr("class", "hit").attr("r", n.cls === "ingredient" ? 14 : 10);
  }
  if (n.type === "option") {
    g.append("circle").attr("class", "shape").attr("r", n.r);
  } else if (n.type === "state") {
    g.append("rect").attr("class", "shape").attr("x", -n.w / 2).attr("y", -n.h / 2)
      .attr("width", n.w).attr("height", n.h).attr("rx", 4);
  } else if (n.type === "feature") {
    g.append("rect").attr("class", "shape").attr("x", -n.r).attr("y", -n.r)
      .attr("width", 2 * n.r).attr("height", 2 * n.r).attr("rx", 1.5);
  } else {
    g.append("path").attr("class", "shape").attr("d", `M0,${-n.r}L${n.r},0L0,${n.r}L${-n.r},0Z`);
  }
  const label = g.append("text").attr("class", "label").text(n.label);
  if (n.type === "state") label.attr("text-anchor", "middle").attr("dy", "0.35em");
  else label.attr("x", n.r + 4).attr("dy", "0.35em");
}

/** Re-join the visible subgraph. layout: "settle" (new subset: settle, then fit unless fitView is
 *  false), "nudge" (same subset: brief reheat) or "none" (same subset: just restyle). */
function update({ layout = "settle", animate = true, fitView = true } = {}) {
  current = compute();
  const visNodes = nodes.filter(n => current.vis.has(n.id));
  const links = current.E.map(e => ({ e, key: e.key, type: e.type, source: byId.get(e.s), target: byId.get(e.t) }));

  linkSel = linkLayer.selectAll("path").data(links, l => l.key)
    .join("path")
    .attr("class", l => {
      const e = l.e;
      const cls = ["link", e.type === "rel-in" || e.type === "rel-out" ? "rel" : e.type];
      if (e.via === "expanded") cls.push("expanded");
      return cls.join(" ");
    });

  nodeSel = nodeLayer.selectAll("g.node").data(visNodes, d => d.id)
    .join(enter => {
      const g = enter.append("g")
        .attr("class", d => ["node", d.type, d.cls || "", d.type === "option" ? d.kind : ""].join(" "))
        .attr("tabindex", 0).attr("role", "button")
        .attr("aria-label", d => `${d.label} (${describeType(d)})`)
        .attr("transform", d => `translate(${d.x},${d.y})`);
      g.each(function (d) { drawShape(d3.select(this), d); });
      g.on("click", (ev, d) => {
        ev.stopPropagation();
        if (ev.shiftKey || ev.ctrlKey || ev.metaKey) toggleSelect(d.id, "click");   // add to / remove from the highlight
        else setFocus(d.id, { via: "click" });
      })
        .on("dblclick", (ev, d) => {
          ev.stopPropagation();
          logEvent("restore", { id: d.id });
          agentPos[state.layout].delete(d.id);
          if (state.layout !== "force") { d.x = d.tx; d.y = d.ty; ticked(); return; }   // back to its tree slot
          d.fx = d.fy = null; d3.select(ev.currentTarget).classed("pinned", false); sim.alpha(0.3).restart();
        })
        .on("pointerenter", (ev, d) => showTooltip(d, ev))
        .on("pointermove", (ev, d) => showTooltip(d, ev))
        .on("pointerleave", hideTooltip)
        .on("focus", (ev, d) => showTooltip(d, null, ev.currentTarget))
        .on("blur", hideTooltip)
        .on("keydown", (ev, d) => {
          if (ev.key !== "Enter" && ev.key !== " ") return;
          ev.preventDefault();
          if (ev.shiftKey) toggleSelect(d.id, "keyboard");
          else setFocus(d.id, { via: "keyboard" });
        })
        .call(d3.drag()
          .on("start", (ev, d) => { d.moved = false; })
          .on("drag", (ev, d) => {
            if (!d.moved) logEvent("drag", { id: d.id });
            if (state.layout !== "force") { d.moved = true; d.x = ev.x; d.y = ev.y; ticked(); return; }
            if (!d.moved) { d.moved = true; sim.alphaTarget(0.2).restart(); }
            d.fx = ev.x; d.fy = ev.y;
          })
          .on("end", function (ev, d) {
            if (!d.moved || state.layout !== "force") return;
            sim.alphaTarget(0);
            d3.select(this).classed("pinned", true);
          }));
      return g;
    });

  sim.nodes(visNodes);
  sim.force("link").links(links);
  applyFocusClasses();
  svg.classed("all-labels", state.allLabels);
  renderPanel();
  renderHiddenBar();
  svg.classed("tree-lr", state.layout === "tree-lr");
  svg.classed("tree-td", state.layout === "tree-td");
  drawNotes();
  if (state.layout !== "force") {
    sim.stop();
    if (layout !== "none") { layoutTree(visNodes, current.E); applyAgentPositions(visNodes); }
    ticked();
    if (layout === "settle" && fitView) state.focus ? fitFocus(animate) : fit(animate);
  } else if (layout === "settle") {
    applyAgentPositions(visNodes);
    sim.alpha(0.9);
    for (let i = 0; i < 250; i++) sim.tick();
    ticked();
    if (fitView) state.focus ? fitFocus(animate) : fit(animate);
    sim.alpha(0.05).restart();
  } else if (layout === "nudge") {
    sim.alpha(0.3).restart();
  } else {
    ticked();
  }
}

/** Light the anchors (the focus, or the highlighted nodes) and their closure; fade the rest. */
function applyFocusClasses() {
  const { up, down, anchors } = current;
  const on = anchors.size > 0;
  const only = on && !state.focus && state.highlight && state.highlight.mode === "only";
  svg.classed("has-focus", on);
  nodeSel.classed("focus", d => d.id === state.focus)
    .classed("selected", d => !state.focus && anchors.has(d.id))
    .classed("lit", d => on && (anchors.has(d.id) || up.has(d.id) || down.has(d.id)))
    .classed("faded", d => on && !anchors.has(d.id) && !up.has(d.id) && !down.has(d.id));
  linkSel.each(function (l) {
    const s = l.e.s, t = l.e.t;
    const isUp = on && !only && (anchors.has(t) || up.has(t)) && up.has(s);
    const isDown = on && !only && (anchors.has(s) || down.has(s)) && down.has(t);
    const between = only && anchors.has(s) && anchors.has(t);
    const faded = on && !isUp && !isDown && !between;
    this.classList.toggle("up", isUp);
    this.classList.toggle("down", isDown && !isUp);
    this.classList.toggle("between", between);
    this.classList.toggle("faded", faded);
    if (faded) this.removeAttribute("marker-end");
    else this.setAttribute("marker-end", isUp ? "url(#arrow-up)" : isDown ? "url(#arrow-down)"
      : between ? "url(#arrow-between)" : "url(#arrow)");
  });
  // numbered badges, for a step-by-step explanation
  const labels = (!state.focus && state.highlight && state.highlight.labels) || {};
  nodeSel.selectAll("g.badge").remove();
  nodeSel.filter(d => labels[d.id] !== undefined).each(function (d) {
    const b = d3.select(this).append("g").attr("class", "badge")
      .attr("transform", `translate(${-(d.type === "state" ? d.w / 2 : d.r) - 4},${-(d.type === "state" ? d.h / 2 : d.r) - 4})`);
    const t = String(labels[d.id]);
    if (t.length <= 2) b.append("circle").attr("r", 7);     // a number; a longer label (e.g. ×12) gets a pill
    else { const w = 6 * t.length + 6; b.append("rect").attr("x", -w / 2).attr("y", -7).attr("width", w).attr("height", 14).attr("rx", 7); }
    b.append("text").text(t);
  });
  if (on) nodeSel.filter(d => anchors.has(d.id)).raise();
}

/** Pan and zoom to the visible nodes (or those in `only`), at their positions in `at` when given
 *  (Map id -> {x, y}: where a motion running alongside takes them). Resolves when it is over. */
let pendingFit = null;                             // a fit asked for while the graph's tab was hidden
function fit(animate, only, at) {
  const vis = nodes.filter(n => current.vis.has(n.id) && (!only || only.has(n.id)));
  if (!vis.length) return Promise.resolve();
  const box = svg.node().getBoundingClientRect();
  if (!box.width || !box.height) { pendingFit = { only: only ? new Set(only) : null }; return Promise.resolve(); }
  const pos = n => (at && at.get(n.id)) || n;
  const [x0, x1] = d3.extent(vis, n => pos(n).x), [y0, y1] = d3.extent(vis, n => pos(n).y);
  const { width, height } = svg.node().getBoundingClientRect();
  const pad = 60;
  const k = Math.min(only ? 1.8 : 2.2, (width - 2 * pad) / Math.max(x1 - x0, 1), (height - 2 * pad) / Math.max(y1 - y0, 1));
  const t = d3.zoomIdentity.translate(width / 2, height / 2).scale(k).translate(-(x0 + x1) / 2, -(y0 + y1) / 2);
  if (!animate || !MOTION.ms) { svg.interrupt(); svg.call(zoom.transform, t); return Promise.resolve(); }
  return svg.transition().duration(MOTION.ms).call(zoom.transform, t).end().catch(() => {});
}

/** Zoom to the focused node and everything lit with it (upstream + downstream). */
function fitFocus(animate = true) {
  if (!state.focus) return Promise.resolve();
  return fit(animate, new Set([state.focus, ...current.up, ...current.down]));
}

// --------------------------------------------------------------------------- //
// Text helpers (textContent only: labels are data, never markup)
// --------------------------------------------------------------------------- //
/** Replace a node's children, flattening nested arrays and dropping null / false. */
function setChildren(node, ...children) {
  node.replaceChildren(...children.flat(Infinity).filter(c => c !== null && c !== undefined && c !== false)
    .map(c => (c instanceof Node ? c : document.createTextNode(String(c)))));
}

function el(tag, attrs, ...children) {
  const node = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (v === undefined || v === null || v === false) continue;
    if (k === "class") node.className = v;
    else if (k.startsWith("on")) node.addEventListener(k.slice(2), v);
    else node.setAttribute(k, v);
  }
  for (const c of children.flat(Infinity)) {
    if (c === null || c === undefined || c === false) continue;
    node.append(c instanceof Node ? c : document.createTextNode(String(c)));
  }
  return node;
}

function describeType(n) {
  if (n.type === "option") return `${n.kind} option`;
  if (n.type === "relation") return `relation: ${n.rkind}`;
  return n.type === "state" ? "solver state" : "problem feature";
}

/** The node's symbol (shape + colour, as drawn in the graph) for use beside its name in text. */
function symbol(n) {
  return el("span", { class: `sym ${n.type} ${n.cls || ""}`, "aria-hidden": "true" });
}

function nodeLink(id, extra) {
  const n = byId.get(id);
  return el("button", { class: "link", type: "button", title: describeType(n),
    onclick: ev => (ev.shiftKey || ev.ctrlKey || ev.metaKey ? toggleSelect(id, "panel") : setFocus(id, { center: true, via: "panel" })) },
    symbol(n), n.label, extra ? el("span", { class: "rule" }, ` — ${extra}`) : null);
}

// --------------------------------------------------------------------------- //
// Tooltip
// --------------------------------------------------------------------------- //
function showTooltip(n, ev, target) {
  setChildren(tooltip,
    el("strong", null, symbol(n), n.label),
    el("div", { class: "muted" }, describeType(n)),
    n.type === "option" ? el("div", null, "read when: ", el("code", null, n.active)) : null,
    n.type === "option" && n.effective ? el("div", null, "effective when: ", el("code", null, n.effective)) : null,
    n.type === "state" ? el("div", null, "= ", el("code", null, n.def)) : null,
    n.type === "relation" && n.when ? el("div", null, "when: ", el("code", null, n.when)) : null,
    n.type === "feature" ? el("div", null, n.desc) : null,
  );
  tooltip.hidden = false;
  const box = canvas.getBoundingClientRect();
  let x, y;
  if (ev) { x = ev.clientX - box.left + 14; y = ev.clientY - box.top + 14; }
  else { const r = target.getBoundingClientRect(); x = r.right - box.left + 8; y = r.top - box.top; }
  x = Math.min(x, box.width - tooltip.offsetWidth - 8);
  y = Math.min(y, box.height - tooltip.offsetHeight - 8);
  tooltip.style.left = `${Math.max(4, x)}px`;
  tooltip.style.top = `${Math.max(4, y)}px`;
}
function hideTooltip() { tooltip.hidden = true; }

// --------------------------------------------------------------------------- //
// Side panel
// --------------------------------------------------------------------------- //
const panel = document.getElementById("panel");

function renderPanel() {
  if (state.focus) return renderDetail(byId.get(state.focus));
  const vis = nodes.filter(n => current.vis.has(n.id))
    .sort((a, b) => a.layer - b.layer || a.type.localeCompare(b.type) || a.label.localeCompare(b.label));
  const counts = d3.rollup(vis, v => v.length, n => n.type);
  const hl = state.highlight;
  setChildren(panel,
    el("h2", null, "UNO option dependencies"),
    hl ? el("section", { class: "highlighted" },
      el("h3", null, `Highlighted (${hl.ids.length})`),
      el("div", { class: "hl-mode", role: "radiogroup", "aria-label": "What to light" },
        [["closure", "with dependencies"], ["only", "only these"]].map(([mode, text]) =>
          el("label", { title: mode === "closure" ? "Also light what they depend on and what depends on them"
            : "Light only these nodes and the links between them" },
            el("input", { type: "radio", name: "hl-mode", value: mode, checked: hl.mode === mode ? "" : null,
              onchange: () => setHighlightMode(mode) }), text))),
      el("ul", { class: "hl-list" }, hl.ids.filter(id => byId.has(id)).map(id =>
        el("li", null, hl.labels && hl.labels[id] !== undefined ? (/^\d+$/.test(hl.labels[id]) ? `${hl.labels[id]}. ` : `${hl.labels[id]} `) : null, nodeLink(id),
          el("button", { class: "remove", type: "button", title: `Remove ${byId.get(id).label} from the highlight`,
            "aria-label": `Remove ${byId.get(id).label}`, onclick: () => toggleSelect(id, "panel") }, "×")))),
      el("p", { class: "muted hint" }, "Shift-click (or Ctrl/⌘-click) nodes to add or remove them."),
      el("button", { class: "link", type: "button", onclick: clearHighlight }, "Clear highlight"),
      varyButton(hl.ids.filter(id => byId.has(id)), "Vary these in Build")) : null,
    state.hidden.size ? el("section", { class: "hidden-nodes" },
      el("h3", null, `Hidden (${state.hidden.size})`),
      el("ul", { class: "hidden-list" }, [...state.hidden].filter(id => byId.has(id))
        .sort((a, b) => byId.get(a).label.localeCompare(byId.get(b).label)).slice(0, 60).map(id =>
          el("li", null, nodeLink(id), el("button", { class: "show", type: "button", title: `Show ${byId.get(id).label} again`,
            onclick: () => unhideNodes([id], "panel") }, "Show")))),
      state.hidden.size > 60 ? el("p", { class: "muted" }, `and ${state.hidden.size - 60} more`) : null,
      el("button", { class: "link", type: "button", onclick: () => unhideNodes([...state.hidden], "panel") }, "Show all")) : null,
    el("p", null, "Click a node to see what it depends on and what depends on it. ",
      "Arrows point from a dependency to the option UNO reads only when that dependency holds. ",
      "Shift-click (or Ctrl/⌘-click) to highlight several nodes at once. ",
      "Drag a node to move it (double-click puts it back); Esc clears the focus; Reset view puts everything back. ",
      "The layout menu switches between a left-to-right tree, a top-down tree and a force layout."),
    el("p", { class: "muted" }, `${vis.length} nodes shown: `,
      [...counts].map(([t, c]) => `${c} ${t}${c === 1 ? "" : "s"}`).join(", "),
      `; ${current.E.length} edges.`),
    el("h3", null, "Table view"),
    el("table", null,
      el("thead", null, el("tr", null, el("th", null, "Node"), el("th", null, "Read when / definition"))),
      el("tbody", null, vis.map(n => el("tr", null,
        el("td", { class: "name" }, nodeLink(n.id),
          el("div", { class: "muted" }, n.type === "option" ? n.kind : n.type === "relation" ? `relation: ${n.rkind}` : n.type)),
        el("td", { class: "rule" }, n.type === "option" ? n.active : n.type === "state" ? `= ${n.def}` : n.when || "")))))
  );
}

function neighbourList(id, dir) {
  const items = current.E.filter(e => (dir === "in" ? e.t === id : e.s === id))
    .map(e => {
      const id = dir === "in" ? e.s : e.t;
      const text = e.text === byId.get(e.s).label || e.text === byId.get(e.t).label ? "" : e.text;
      return { id, text: [e.type === "effective" ? "effective" : null, text].filter(Boolean).join(": ") };
    })
    .sort((a, b) => byId.get(a.id).label.localeCompare(byId.get(b.id).label));
  return items.length ? el("ul", null, items.map(i => el("li", null, nodeLink(i.id, i.text)))) : el("p", { class: "muted" }, "none shown");
}

function renderDetail(n) {
  const rows = [];
  const add = (k, v) => { if (v !== null && v !== undefined && v !== "" && !(Array.isArray(v) && !v.length)) rows.push(el("dt", null, k), el("dd", null, v)); };
  if (n.type === "option") {
    let def = n.default_source === "preset" ? "set by preset" : (n.default === null || n.default === "" ? "—" : n.default);
    const older = Object.entries(n.defaults_by_version || {}).map(([v, d]) => `${v}: ${d}`).join("; ");
    add("Default", el("code", null, def + (older ? `  (${older})` : "")));
    add("Values", n.values.length ? el("code", null, n.values.join(", ")) : null);
    add("Available in", n.availability.join(", "));
    add("Group", n.group);
    add("Role", n.role);
    add("Read when", el("code", null, n.active));
    add("Effective when", n.effective ? el("code", null, n.effective) : null);
    add("Special values", n.special.length ? n.special.join("; ") : null);
  } else if (n.type === "state") {
    add("Definition", el("code", null, n.def));
  } else if (n.type === "relation") {
    add("Kind", n.rkind);
    add("Status", n.status);
    add("Observed on", n.observed_on ? `UNO ${n.observed_on}` : null);
    add("When", n.when ? el("code", null, n.when) : null);
  }
  const rels = n.type === "option"
    ? [...new Set(edges.filter(e => (e.s === n.id && e.type === "rel-in") || (e.t === n.id && e.type === "rel-out")).map(e => e.type === "rel-in" ? e.t : e.s))]
    : [];
  setChildren(panel,
    el("button", { class: "link", type: "button", onclick: () => setFocus(null, { via: "panel" }) }, "← all nodes"),
    el("h2", null, symbol(n), n.label),
    el("div", { class: "chips" }, el("span", { class: "chip" }, describeType(n)),
      n.type === "option" ? el("span", { class: "chip" }, symbol(n), KIND_LABEL[n.cls]) : null,
      typeof tresAgent !== "undefined" && tresAgent.enabled
        ? el("button", { class: "link ask", type: "button", onclick: () => chatUI.ask(n) }, "Ask about this") : null,
      n.type === "option" ? varyButton([n.id], "Vary in Build") : null),
    n.desc ? el("p", null, n.desc) : null,
    n.note ? el("p", { class: "muted" }, n.note) : null,
    rows.length ? el("dl", null, rows) : null,
    n.type === "relation" && n.details.length ? [el("h3", null, "Details"), el("ul", null, n.details.map(d => el("li", null, el("code", null, d))))] : null,
    el("h3", null, el("span", { class: "key-up" }, "Depends on"), ` (${current.up.size} upstream in view)`),
    neighbourList(n.id, "in"),
    el("h3", null, el("span", { class: "key-down" }, "Needed by"), ` (${current.down.size} downstream in view)`),
    neighbourList(n.id, "out"),
    rels.length ? [el("h3", null, "Relations involving it"), el("ul", null, rels.map(r => el("li", null, nodeLink(r, byId.get(r).rkind))))] : null,
    n.evidence && n.evidence.length ? [el("h3", null, "Evidence"),
      el("ul", null, n.evidence.map(ev => el("li", null,
        ev.href ? el("a", { href: ev.href, target: "_blank", rel: "noopener",
          onclick: () => logEvent("open-evidence", { id: n.id, href: ev.href }) }, ev.text) : el("code", null, ev.text))))] : null,
  );
  panel.scrollTop = 0;
}

// --------------------------------------------------------------------------- //
// Focus, controls, hash
// --------------------------------------------------------------------------- //
/** Keep the URL hash in step: #focus=<id> or #sel=<id>,<id>[&mode=only], then &layout=<mode>
 *  (all optional), so a view can be shared as a link. */
function writeHash() {
  if (typeof tresShell !== "undefined" && tresShell.active() && tresShell.active() !== "graph") return;   // another tab's URL
  const p = new URLSearchParams();
  if (state.focus) p.set("focus", state.focus);
  else if (state.highlight) {
    p.set("sel", state.highlight.ids.join(","));
    if (state.highlight.mode === "only") p.set("mode", "only");
  }
  if (state.layout !== DEFAULT_LAYOUT) p.set("layout", state.layout);
  if (state.hidden.size) p.set("hide", [...state.hidden].sort().join(","));
  const h = p.toString() || (typeof tresShell !== "undefined" && tresShell.active() === "graph" ? "tab=graph" : "");
  try {
    history.replaceState(null, "", h ? `#${h}` : location.pathname + location.search);
  } catch (err) { /* some browsers refuse history changes on file:// pages */ }
}

/** Switch on whatever filter would hide these nodes. */
function revealNodes(ids) {
  for (const id of ids) {
    const n = byId.get(id);
    if (!n) continue;
    state.hidden.delete(id);                       // a node asked for is shown again
    if (n.type === "state") state.showStates = true;
    if (n.type === "feature") state.showFeatures = true;
    if (n.type === "relation") { state.showRelations = true; state.relKinds.add(n.rkind); }
    if (n.type === "option" && !n.primary) state.primaryOnly = false;
  }
  syncControls();
}

/** Focus a node (null: clear the focus), first switching on whatever filter would hide it.
 *  Replaces any highlight. via says how the focus came about (click, panel, search, …). */
/** "Vary in Build" (plans/build_options.md): the options that Build can vary, added to its
 *  Configurations (or shown there when already in); nothing on a page without Build or a helper. */
function varyButton(ids, text) {
  if (typeof window.tresBuild === "undefined" || typeof window.tres === "undefined" || !tres.state.helper) return null;
  const ok = ids.filter(id => tresBuild.settable(byId.get(id)).ok);
  if (!ok.length) return null;
  const all = ok.every(id => tresBuild.hasRow(id));
  return el("button", { class: "vary", type: "button", title: all ? "Open Build's Configurations at it"
      : `Add ${ok.length === 1 ? "it" : `these ${ok.length} options`} to Build's Configurations (values to vary)`,
    onclick: () => tres.build.vary({ options: ok }, { via: "page" }).catch(e => console.warn(e)) },
    all ? (ok.length === 1 ? "In Build ›" : "In Build ›") : text);
}

function setFocus(id, { center = false, via = "click" } = {}) {
  if (id && !byId.get(id)) return;
  logEvent(id ? "focus" : "clear", { id, via });
  if (id) revealNodes([id]);
  const changedSubset = ((state.neighboursOnly && (id || state.focus || state.highlight))
    || (id && !current.vis.has(id)));
  state.focus = id;
  state.highlight = null;
  writeHash();
  update({ layout: changedSubset ? "settle" : "none" });
  if (id && center) fitFocus();
}

function clearHighlight() {
  if (!state.highlight) return;
  logEvent("clear-highlight");
  const changedSubset = state.neighboursOnly;
  state.highlight = null;
  writeHash();
  update({ layout: changedSubset ? "settle" : "none" });
}

/** Show hidden nodes again (the panel's Show, the bar's Show all). */
function unhideNodes(ids, via = "panel") {
  const list = ids.filter(id => state.hidden.has(id));
  if (!list.length) return;
  logEvent("unhide", { ids: list.slice(0, 20), count: list.length, all: list.length === state.hidden.size, via });
  for (const id of list) state.hidden.delete(id);
  writeHash();
  update({ layout: "settle" });
}

/** The bar on the graph that says nodes are hidden, with Show all. */
function renderHiddenBar() {
  const bar = document.getElementById("hidden-bar"), k = state.hidden.size;
  bar.hidden = !k;
  document.getElementById("hidden-count").textContent = `${k} node${k === 1 ? "" : "s"} hidden`;
}
document.getElementById("show-hidden").addEventListener("click", () => unhideNodes([...state.hidden], "bar"));

const MAX_SELECTED = 40;                           // as many as a #sel= link carries

/** Shift / Ctrl / ⌘-click: add a node to the highlight, or remove it if it is there. A focused
 *  node becomes the first of the highlight. Editing the set drops the agent's step numbers. */
function toggleSelect(id, via = "click") {
  if (!byId.has(id)) return;
  const hl = state.highlight;
  const ids = hl ? [...hl.ids] : state.focus ? [state.focus] : [];
  const removing = ids.includes(id);
  if (!removing && ids.length >= MAX_SELECTED) return;
  logEvent("select", { id, value: removing ? "removed" : "added", via });
  const changedSubset = state.neighboursOnly || !current.vis.has(id);
  if (!removing) revealNodes([id]);
  const next = removing ? ids.filter(x => x !== id) : [...ids, id];
  state.focus = null;
  state.highlight = next.length ? { ids: next, mode: hl ? hl.mode : "closure", labels: null } : null;
  writeHash();
  update({ layout: changedSubset ? "settle" : "none" });
}

/** The highlight's mode: "closure" (with what they depend on and what depends on them) or "only". */
function setHighlightMode(mode) {
  if (!state.highlight || state.highlight.mode === mode) return;
  logEvent("highlight-mode", { value: mode });
  state.highlight = Object.assign({}, state.highlight, { mode });
  writeHash();
  update({ layout: state.neighboursOnly ? "settle" : "none" });
}

const controls = {
  "show-states": "showStates", "show-features": "showFeatures", "show-effective": "showEffective",
  "primary-only": "primaryOnly", "hide-unconnected": "hideUnconnected",
  "neighbours-only": "neighboursOnly", "all-labels": "allLabels",
};
const CONTROL_NAMES = {
  showStates: "Solver states", showFeatures: "Features", showEffective: "“Effective” edges",
  primaryOnly: "primary version only", hideUnconnected: "Hide unconnected", neighboursOnly: "Neighbours only",
  allLabels: "All labels", showRelations: "relation nodes",
};
for (const [elId, key] of Object.entries(controls)) {
  document.getElementById(elId).addEventListener("change", ev => {
    state[key] = ev.target.checked;
    logEvent("filter", { key: CONTROL_NAMES[key], value: state[key] });
    if (key === "allLabels") svg.classed("all-labels", state.allLabels);
    else update();
  });
}

const kindsBox = document.getElementById("relation-kinds");
const relCount = d3.rollup(nodes.filter(n => n.type === "relation"), v => v.length, n => n.rkind);
const relMaster = el("input", { type: "checkbox", id: "show-relations" });
kindsBox.append(el("label", null, relMaster, el("strong", null, "Show relation nodes")), el("hr"));
relMaster.addEventListener("change", ev => {
  state.showRelations = ev.target.checked;
  logEvent("filter", { key: CONTROL_NAMES.showRelations, value: state.showRelations });
  update();
});
for (const k of relKinds) {
  const box = el("input", { type: "checkbox", "data-kind": k });
  box.addEventListener("change", ev => {
    ev.target.checked ? state.relKinds.add(k) : state.relKinds.delete(k);
    logEvent("relation-kind", { kind: k, value: ev.target.checked });
    if (state.showRelations) update();
  });
  kindsBox.append(el("label", null, box, `${k} `, el("span", { class: "muted" }, `(${relCount.get(k)})`)));
}

function syncControls() {
  for (const [elId, key] of Object.entries(controls)) document.getElementById(elId).checked = state[key];
  relMaster.checked = state.showRelations;
  for (const box of kindsBox.querySelectorAll("input[data-kind]")) box.checked = state.relKinds.has(box.dataset.kind);
}

const layoutSelect = document.getElementById("layout-mode");
layoutSelect.addEventListener("change", ev => {
  state.layout = ev.target.value;
  logEvent("layout", { value: state.layout });
  for (const n of nodes) n.fx = n.fy = null;
  writeHash();
  update();
});
document.getElementById("fit").addEventListener("click", () => { logEvent("fit"); fit(true); });

/** Back to the starting view: default filters and layout, no focus or highlight, the nodes the
 *  user dragged or the agent placed back in their slots, no agent notes or caption, all in view. */
function resetView() {
  logEvent("reset-view");                          // a user action: stops any agent animation first
  Object.assign(state, defaultView());
  for (const m of Object.values(agentPos)) m.clear();
  notes.clear();
  const narration = document.getElementById("narration");
  narration.textContent = "";
  narration.hidden = true;
  for (const n of nodes) n.fx = n.fy = null;
  layoutSelect.value = state.layout;
  syncControls();
  svg.classed("all-labels", state.allLabels);
  writeHash();
  update({ layout: "settle" });
}
document.getElementById("reset-view").addEventListener("click", resetView);
document.addEventListener("keydown", ev => {
  if (ev.key !== "Escape" || document.activeElement === search) return;
  if (state.focus) setFocus(null, { via: "escape" });
  else if (state.highlight) clearHighlight();
});

const search = document.getElementById("search");
const names = document.getElementById("names");
for (const n of [...nodes].sort((a, b) => a.label.localeCompare(b.label))) {
  names.append(el("option", { value: n.label }, describeType(n)));
}
function findNode(q) {
  q = q.trim().toLowerCase();
  if (!q) return null;
  return nodes.find(n => n.label.toLowerCase() === q) || nodes.find(n => n.label.toLowerCase().startsWith(q))
    || nodes.find(n => n.label.toLowerCase().includes(q));
}
search.addEventListener("input", ev => {          // a pick from the datalist arrives as one replacement
  if (ev.inputType && ev.inputType !== "insertReplacementText") return;
  const n = nodes.find(m => m.label === search.value);
  if (n) setFocus(n.id, { center: true, via: "search" });
});
search.addEventListener("keydown", ev => {
  if (ev.key === "Enter") { const n = findNode(search.value); if (n) setFocus(n.id, { center: true, via: "search" }); }
});

/** Build the graph view from the URL (#focus=, #sel=, #hide=, #layout=). It is drawn even while
 *  its tab is hidden; fit() waits until the tab is shown. */
function startOptionGraph() {
  // --------------------------------------------------------------------------- //
  // Start
  // --------------------------------------------------------------------------- //
  const meta = GRAPH.meta;
  document.getElementById("primary-label").textContent = `UNO ${meta.uno_version} only`;
  document.getElementById("subtitle").textContent =
    `UNO ${meta.uno_version}${meta.uno_commit ? ` (${meta.uno_commit})` : ""} · generated from ${meta.catalogue} · `
    + `${nodes.filter(n => n.type === "option").length} options, versions ${meta.versions.join(", ")}`;
  syncControls();

  // the legend (top right of the graph) folds; the page remembers whether it was folded
  const legend = document.getElementById("legend");
  try { if (localStorage.getItem("tres-legend") === "folded") legend.open = false; } catch (e) { /* no storage */ }
  legend.addEventListener("toggle", () => {
    try { localStorage.setItem("tres-legend", legend.open ? "open" : "folded"); } catch (e) { /* no storage */ }
  });

  const hash = new URLSearchParams(location.hash.slice(1));
  const initial = hash.get("focus") ? (byId.get(hash.get("focus")) || findNode(hash.get("focus"))) : null;
  const initialSel = (hash.get("sel") || "").split(",").filter(id => byId.has(id)).slice(0, 40);
  state.hidden = new Set((hash.get("hide") || "").split(",").filter(id => byId.has(id)));
  if (LAYOUTS.includes(hash.get("layout"))) state.layout = hash.get("layout");
  layoutSelect.value = state.layout;
  if (initial) revealNodes([initial.id]);
  else if (initialSel.length) {
    revealNodes(initialSel);
    state.highlight = { ids: initialSel, mode: hash.get("mode") === "only" ? "only" : "closure", labels: null };
  }
  if (state.layout === "force") {
    update({ layout: "none" });                        // join nodes + links into the simulation
    sim.alpha(1);
    for (let i = 0; i < 400; i++) sim.tick();          // settle before the first paint
    ticked();
    fit(false);
  } else {
    update({ layout: "settle", animate: false });
  }
  if (initial) setFocus(initial.id, { center: true, via: "hash" });
  else if (state.highlight) fit(false, new Set([...current.anchors, ...current.up, ...current.down]));
  // shown (again): the fit it could not do while hidden, and its URL
  tresShell.onShow("graph", () => {
    const f = pendingFit;
    pendingFit = null;
    if (f) fit(false, f.only);
    writeHash();
  });
}
