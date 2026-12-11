"use strict";
// The Results tab (plans/frontend.md, "Results"): for the chosen pool, within one comparability
// group (UNO build, time limit, threads, CPU model):
//   - the ranking (reliability, then cumulative time for a time source; or only the problems
//     every configuration finished), a table; choose configurations from it (up to 8);
//   - the grid: configurations (ranked) × problems, one cell per outcome; hover names it, a click
//     shows that solve's log;
//   - reliability against cumulative time, a dot per configuration, with the Pareto front (the best trade-offs);
//     hovering a dot says its options, clicking it highlights it (chooses it, as its tick in the ranking does); a drag
//     marks the dots in its rectangle (Shift adds to them; a click on no dot clears them): the chat sees what is marked;
//   - two chosen configurations compared problem by problem.
// Colours (validated with the dataviz skill's validator, 2026-12-06): outcomes take the first
// three categorical slots (solved blue, unsolved orange, timeout aqua: all pairs pass in light
// and dark), invalid or crash a dark neutral, not done the grid's tone; chosen configurations take the
// eight slots in fixed order, a configuration keeping its colour while it stays chosen; the front is the
// strong ink, the other dots faint. Colour never stands alone: legends with labels, direct labels on up
// to four chosen dots, hover text, and a table view of the front. Everything goes through window.tres.results, as the agent's tools do.
// Values from the server are written with textContent. window.tresResults exposes the state.

const tresResults = (() => {
  const $ = id => document.getElementById(id);
  const SVG = "http://www.w3.org/2000/svg";
  const R = { shown: false, group: null, source: "cpu", common: false, chosen: [], slots: new Map(), marked: new Set(), ranking: null, grid: null, pareto: null };
  const OUTCOMES = [["s", "solved", "--o-solved"], ["u", "unsolved", "--o-unsolved"], ["t", "timeout", "--o-timeout"],
    ["i", "invalid", "--o-failed"], ["c", "crash", "--o-failed"], ["-", "not done", "--o-none"]];
  const css = v => getComputedStyle(document.querySelector(".viz-root")).getPropertyValue(v).trim();
  const fmt = n => (n === null || n === undefined ? "" : Number(n).toLocaleString("en-US", { maximumFractionDigits: 2 }));
  const fmtT = n => (n === null || n === undefined ? "" : Number(n).toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 }));
  const el = (tag, text, cls) => { const e = document.createElement(tag); if (text !== undefined && text !== null) e.textContent = String(text); if (cls) e.className = cls; return e; };
  const svg = (tag, attrs = {}) => { const e = document.createElementNS(SVG, tag); for (const [k, v] of Object.entries(attrs)) e.setAttribute(k, v); return e; };
  function note(msg, bad) { const n = $("r-note"); n.textContent = msg || ""; n.classList.toggle("bad", !!bad); }

  // a configuration keeps its colour slot while chosen (colour follows the entity, never its rank)
  function slotOf(cid) {
    if (!R.slots.has(cid)) {
      const used = new Set(R.slots.values());
      for (let i = 1; i <= 8; i++) if (!used.has(i)) { R.slots.set(cid, i); break; }
    }
    return R.slots.get(cid);
  }

  function choose(cid, on) {
    const i = R.chosen.indexOf(cid);
    if (on && i < 0) {
      if (R.chosen.length >= 8) { note("at most 8 configurations at once", true); return; }
      R.chosen.push(cid);
      slotOf(cid);
    } else if (!on && i >= 0) {
      R.chosen.splice(i, 1);
      R.slots.delete(cid);
    }
    logEvent("results", { value: on ? "chose" : "dropped", config: (R.ranking.rows.find(r => r.config_id === cid) || {}).label || cid }, { actor: "user" });
    renderRanking();
    drawGrid();
    drawPareto();
    loadCharts();
  }

  /** Mark configurations on the chart (any number; colours stay for the chosen): ids, adding to the marks or not. */
  function mark(ids, { add = false, via = "page" } = {}) {
    const before = R.marked.size;
    if (!add) R.marked.clear();
    for (const c of ids) R.marked.add(c);
    if (via !== "auto" && (R.marked.size || before))
      logEvent("results", { value: R.marked.size ? "marked" : "cleared the marks", config: R.marked.size ? `${R.marked.size} configuration(s) on the chart` : "" },
        { actor: via === "agent" ? "agent" : "user" });
    drawPareto();
  }

  // ---- the ranking ----
  function renderRanking() {
    const t = $("r-ranking");
    t.replaceChildren();
    const rk = R.ranking;
    if (!rk) return;
    const head = el("tr");
    ["", "#", "Configuration", "Done", "Solved", "Reliability", `Time (${rk.time_source}, s)`, "Unsolved", "Timeout", "Invalid", "Crash", "Rewritten"]
      .forEach((h, i) => head.append(el("th", h, i === 2 || i === 0 ? null : "r-num")));
    t.append(head);
    for (const r of rk.rows) {
      const tr = el("tr");
      const cb = el("input");
      cb.type = "checkbox";
      cb.checked = R.chosen.includes(r.config_id);
      cb.dataset.config = r.config_id;
      cb.title = "highlight it (on the chart above too); two are compared";
      cb.addEventListener("change", () => choose(r.config_id, cb.checked));
      const td = el("td");
      td.append(cb);
      if (cb.checked) { const sw = el("span", null, "r-swatch"); sw.style.background = css(`--series-${slotOf(r.config_id)}`); td.append(sw); }
      const num = v => el("td", v, "r-num");
      tr.append(td, num(r.rank), el("td", r.label), num(fmt(r.n_done)), num(fmt(r.n_solved)),
        num(`${(100 * r.reliability).toFixed(1)}%`), num(fmtT(r.cum_time)), num(fmt(r.n_unsolved)), num(fmt(r.n_timeout)),
        num(fmt(r.n_invalid)), num(fmt(r.n_crash)), num(fmt(r.n_rewritten)));
      t.append(tr);
    }
    const more = (rk.configs || 0) > rk.rows.length;            // only the best are listed
    $("r-summary").textContent = `${more ? `the best ${fmt(rk.rows.length)} of ${fmt(rk.configs)}` : fmt(rk.rows.length)} configurations, ${fmt(rk.problems)} problems` + (rk.common ? `; only the ${fmt(rk.common_problems)} every configuration finished`
      : `; ${fmt(rk.common_problems)} finished by every configuration`) + "; complete configurations first, then reliability, then time"
      + (rk.note ? `. ${rk.note}` : "");
  }

  // ---- the grid (canvas: up to 130,000 cells) ----
  function drawGrid() {
    const g = R.grid, cv = $("r-grid");
    if (!g || !g.rows.length) { cv.hidden = true; $("r-grid-empty").hidden = false; return; }
    cv.hidden = false;
    $("r-grid-empty").hidden = true;
    const W = Math.max(300, cv.parentElement.clientWidth - 6), np = g.problems.length, nc = g.rows.length;
    const ch = nc <= 30 ? 16 : nc <= 60 ? 12 : nc <= 120 ? 5 : 3;
    const ctx0 = cv.getContext("2d");
    ctx0.font = "11px system-ui, sans-serif";
    // labels in a gutter when the rows are tall enough to read them; else hover names the row
    const left = ch >= 12 ? Math.min(220, 14 + Math.max(...g.configs.map(c => ctx0.measureText(c.label).width))) : 0;
    const cw = Math.max(1, Math.floor((W - left) / np));            // whole pixels: even gaps (wider grids scroll)
    const gx = cw >= 4 ? 1 : 0, gy = ch >= 5 ? 1 : 0;              // a surface gap when there is room
    const width = left + np * cw, dpr = window.devicePixelRatio || 1;
    cv.width = Math.round(width * dpr); cv.height = Math.round(nc * ch * dpr);
    cv.style.width = `${width}px`; cv.style.height = `${nc * ch}px`;
    const ctx = cv.getContext("2d");
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    const color = Object.fromEntries(OUTCOMES.map(([c, , v]) => [c, css(v)]));
    if (left) {
      ctx.font = "11px system-ui, sans-serif";
      ctx.textBaseline = "middle";
      ctx.fillStyle = css("--ink-1");
      g.configs.forEach((c, r) => {
        let t = c.label;
        while (t.length > 4 && ctx.measureText(t).width > left - 16) t = t.slice(0, -2);
        ctx.fillText(t === c.label ? t : `${t}…`, 8, r * ch + ch / 2);
      });
    }
    for (let r = 0; r < nc; r++) {
      const row = g.rows[r], cid = g.configs[r].config_id;
      if (R.chosen.includes(cid)) {                                 // a chosen configuration: its colour, at the row's start
        ctx.fillStyle = css(`--series-${slotOf(cid)}`);
        ctx.fillRect(0, r * ch + gy, 4, ch - 2 * gy);
      }
      for (let p = 0; p < np; p++) {
        ctx.fillStyle = color[row[p]] || color["-"];
        ctx.fillRect(left + p * cw, r * ch, cw - gx, ch - gy);
      }
    }
    R.gridGeom = { cw, ch, np, nc, left };
  }

  function gridHit(ev) {
    const g = R.grid, geo = R.gridGeom;
    if (!g || !geo) return null;
    const rect = $("r-grid").getBoundingClientRect();
    const p = Math.floor((ev.clientX - rect.left - geo.left) / geo.cw), r = Math.floor((ev.clientY - rect.top) / geo.ch);
    if (p < 0 || r < 0 || p >= geo.np || r >= geo.nc) return null;
    const code = g.rows[r][p];
    return { problem: g.problems[p], config: g.configs[r], outcome: (OUTCOMES.find(o => o[0] === code) || OUTCOMES[5])[1], x: ev.clientX - rect.left, y: ev.clientY - rect.top };
  }

  function legend(id, items) {
    const box = $(id);
    box.replaceChildren();
    for (const [label, colorVar] of items) {
      const it = el("span", null, "r-legend-item");
      const sw = el("span", null, "r-swatch");
      sw.style.background = css(colorVar);
      it.append(sw, document.createTextNode(label));
      box.append(it);
    }
  }

  // ---- reliability against time: a dot per configuration, the Pareto front drawn (SVG, time on a log scale) ----
  const TIME = { cpu: "CPU time", solve: "solve time", wall: "wall time" };
  const pct = v => `${(100 * v).toFixed(1)}%`;
  const secs = t => (t >= 100 ? fmt(Math.round(t)) : t >= 1 ? t.toFixed(2) : t.toPrecision(2));

  /** What the hover says of a configuration: its name, how it did, its UNO options. */
  function describe(p, pp) {
    const opts = Object.entries(p.options || {}).map(([k, v]) => `${k} = ${v}`);
    return [`${p.label}${p.front ? "  (on the front)" : ""}`,
      `solved ${p.n_solved} of ${pp.problems} (${pct(p.reliability)}) · ${TIME[pp.time_source] || pp.time_source} ${secs(p.cum_time)} s`,
      ...opts, R.chosen.includes(p.config_id) ? "click: no longer highlighted" : "click: highlight it"].join("\n");
  }

  function drawPareto() {
    const box = $("r-pareto"), pp = R.pareto, pts = (pp && pp.points) || [];
    box.replaceChildren();
    $("r-pareto-wrap").hidden = !pp || !(pp.group || pp.old || pp.error);
    if (pp && (pp.old || pp.error)) {
      $("r-pareto-note").textContent = pp.old ? `${pp.old}'s helper runs older TRES, without this chart. Push the code there `
        + "(python -m tres.core.push code), then restart Mission Control here: it restarts the one there." : `Not drawn: ${pp.error}`;
      $("r-pareto-legend").replaceChildren();
      $("r-pareto-table").replaceChildren();
      return;
    }
    if (!pp || !pp.group) return;
    const time = TIME[pp.time_source] || pp.time_source, others = pp.configs - pp.not_finished - pts.length;
    $("r-pareto-note").textContent = (pts.length ? `${fmt(pp.configs - pp.not_finished)} configurations over ${pp.common ? "the " : "all "}${fmt(pp.problems)} problems`
      + `${pp.common ? " every configuration finished" : ""}; ${fmt(pp.front)} on the front (the line)` : "Nothing to draw yet")
      + (others > 0 ? `; with the front, the ${fmt(pts.length - pp.front)} most reliable of the others are drawn` : "")
      + (pp.not_finished && !pp.common ? `. ${fmt(pp.not_finished)} configuration(s) have not finished every problem: tick "only the problems every configuration finished" to compare them all on those.` : ".")
      + (pp.note ? ` ${pp.note}.` : "");
    const marked = pts.filter(p => R.marked.has(p.config_id));
    $("r-pareto-marks").hidden = !marked.length;
    $("r-pareto-marks-text").textContent = `${fmt(marked.length)} marked: the chat sees them with your next message`;
    const mt = $("r-pareto-marked");
    mt.replaceChildren();
    if (marked.length) {
      const h = el("tr");
      ["Configuration", "Solved", "Reliability", `${time} (s)`].forEach((x, i) => h.append(el("th", x, i ? "r-num" : null)));
      mt.append(h);
      for (const p of marked.slice().sort((u, v) => v.reliability - u.reliability || u.cum_time - v.cum_time)) {
        const tr = el("tr");
        tr.append(el("td", p.label), el("td", fmt(p.n_solved), "r-num"), el("td", pct(p.reliability), "r-num"), el("td", fmtT(p.cum_time), "r-num"));
        mt.append(tr);
      }
    }
    legend("r-pareto-legend", [["on the front: no other is as reliable in less time", "--ink-1"], ["the others", "--ink-2"],
      ...R.chosen.filter(c => pts.some(p => p.config_id === c)).map(c => [pts.find(p => p.config_id === c).label, `--series-${slotOf(c)}`])]);
    const t = $("r-pareto-table");
    t.replaceChildren();
    const head = el("tr");
    ["Configuration", "Solved", "Reliability", `${time} (s)`].forEach((h, i) => head.append(el("th", h, i ? "r-num" : null)));
    t.append(head);
    for (const p of pts.filter(q => q.front)) {
      const tr = el("tr");
      tr.append(el("td", p.label), el("td", fmt(p.n_solved), "r-num"), el("td", pct(p.reliability), "r-num"), el("td", fmtT(p.cum_time), "r-num"));
      t.append(tr);
    }
    if (!pts.length) return;

    const W = Math.max(420, box.clientWidth || 800), H = 340, m = { l: 48, r: 24, t: 12, b: 40 }, pw = W - m.l - m.r, ph = H - m.t - m.b;
    const lt = p => Math.log10(Math.max(p.cum_time, 1e-6));
    let a = Math.min(...pts.map(lt)), b = Math.max(...pts.map(lt));
    if (b - a < 0.5) { const c = (a + b) / 2; a = c - 0.25; b = c + 0.25; }
    const pad = 0.04 * (b - a);
    a -= pad; b += pad;
    const low = Math.min(...pts.map(p => p.reliability)), span = 1 - low;
    const step = span <= 0.08 ? 0.02 : span <= 0.2 ? 0.05 : span <= 0.5 ? 0.1 : 0.2;
    const y0 = Math.min(1 - step, Math.max(0, Math.floor(low / step + 1e-9) * step)), y1 = 1 + step * 0.06;
    const x = tm => m.l + ((Math.log10(Math.max(tm, 1e-6)) - a) / (b - a)) * pw;
    const y = v => m.t + (1 - (v - y0) / (y1 - y0)) * ph;
    const s = svg("svg", { width: W, height: H, viewBox: `0 0 ${W} ${H}`, role: "img",
      "aria-label": `reliability against cumulative ${time}: a dot per configuration; the front as a table below` });
    for (let v = y0; v <= 1 + 1e-9; v += step) {
      s.append(svg("line", { x1: m.l, x2: W - m.r, y1: y(v), y2: y(v), stroke: css("--grid"), "stroke-width": 1 }));
      const tx = svg("text", { x: m.l - 6, y: y(v) + 4, "text-anchor": "end", class: "r-axis" });
      tx.textContent = `${Math.round(v * 100)}%`;
      s.append(tx);
    }
    let ticks = [];
    for (let k = Math.floor(a) - 1; k <= Math.ceil(b) + 1; k++) for (const f of [1, 2, 5]) ticks.push(f * 10 ** k);
    ticks = ticks.filter(v => Math.log10(v) >= a && Math.log10(v) <= b);
    if (ticks.length > 8) ticks = ticks.filter(v => Math.abs(Math.log10(v) - Math.round(Math.log10(v))) < 1e-9);
    for (const v of ticks) {
      s.append(svg("line", { x1: x(v), x2: x(v), y1: m.t, y2: H - m.b, stroke: css("--grid"), "stroke-width": 1 }));
      const tx = svg("text", { x: x(v), y: H - m.b + 16, "text-anchor": "middle", class: "r-axis" });
      tx.textContent = String(+v.toPrecision(1));
      s.append(tx);
    }
    const xl = svg("text", { x: m.l + pw / 2, y: H - 4, "text-anchor": "middle", class: "r-axis" });
    xl.textContent = `cumulative ${time} over the ${fmt(pp.problems)} problems (s, log scale): further left is faster`;
    const yl = svg("text", { x: 12, y: m.t + ph / 2, "text-anchor": "middle", class: "r-axis", transform: `rotate(-90 12 ${m.t + ph / 2})` });
    yl.textContent = "reliability (solved)";
    s.append(xl, yl);
    const dot = (p, r, attrs) => svg("circle", Object.assign({ cx: x(p.cum_time).toFixed(1), cy: y(p.reliability).toFixed(1), r }, attrs));
    for (const p of pts.filter(q => !q.front))                     // the others, faint, under the front
      s.append(dot(p, 4, { fill: css("--ink-2"), "fill-opacity": 0.35, class: "r-dot" }));
    const fr = pts.filter(q => q.front).sort((p, q) => p.cum_time - q.cum_time);
    const path = fr.map((p, i) => (i ? `H${x(p.cum_time).toFixed(1)}V${y(p.reliability).toFixed(1)}` : `M${x(p.cum_time).toFixed(1)},${y(p.reliability).toFixed(1)}`)).join("") + `H${W - m.r}`;
    s.append(svg("path", { d: path, fill: "none", stroke: css("--ink-1"), "stroke-width": 2, "stroke-linejoin": "round", class: "r-front" }));
    for (const p of fr) s.append(dot(p, 4.5, { fill: css("--ink-1"), stroke: css("--page"), "stroke-width": 1.5, class: "r-dot r-onfront" }));
    for (const p of marked)                                        // marked: a ring, whatever the dot
      s.append(dot(p, 7.5, { fill: "none", stroke: css("--ink-1"), "stroke-width": 2, class: "r-mark" }));
    const chosen = R.chosen.map(c => pts.find(p => p.config_id === c)).filter(Boolean);
    for (const p of chosen)
      s.append(dot(p, 6.5, { fill: css(`--series-${slotOf(p.config_id)}`), stroke: css("--page"), "stroke-width": 2, class: "r-dot r-chosen" }));
    if (chosen.length <= 4) {                                       // direct labels over their dots' right (left near the edge: off the front's line), nudged apart
      const labels = chosen.map(p => ({ p, at: y(p.reliability) - 6, right: x(p.cum_time) + 10 + 6.2 * p.label.length < W }))
        .sort((u, v) => u.at - v.at);
      for (let i = 1; i < labels.length; i++) labels[i].at = Math.max(labels[i].at, labels[i - 1].at + 14);
      for (const { p, at, right } of labels) {
        const tx = svg("text", { x: x(p.cum_time) + (right ? 8 : -8), y: at, "text-anchor": right ? "start" : "end", class: "r-direct" });
        tx.textContent = p.label;
        s.append(tx);
      }
    }
    const ring = svg("circle", { r: 10, fill: "none", stroke: css("--ink-2"), "stroke-width": 1.5, visibility: "hidden", "pointer-events": "none" });
    const brush = svg("rect", { fill: css("--ink-1"), "fill-opacity": 0.06, stroke: css("--ink-2"), "stroke-dasharray": "4 3", visibility: "hidden", "pointer-events": "none", class: "r-brush" });
    const hit = svg("rect", { x: 0, y: 0, width: W, height: H - m.b + 6, fill: "transparent", class: "r-hit" });
    s.append(ring, brush, hit);
    const near = ev => {                                            // the dot nearest the pointer, within 12 px
      const r = s.getBoundingClientRect(), px = ev.clientX - r.left, py = ev.clientY - r.top;
      let best = null, bd = 144;
      for (const p of pts) { const d = (x(p.cum_time) - px) ** 2 + (y(p.reliability) - py) ** 2; if (d < bd) { bd = d; best = p; } }
      return best;
    };
    hit.addEventListener("mousemove", ev => {
      const p = near(ev);
      hit.style.cursor = p ? "pointer" : "default";
      if (!p) { ring.setAttribute("visibility", "hidden"); tip(null); return; }
      ring.setAttribute("cx", x(p.cum_time)); ring.setAttribute("cy", y(p.reliability)); ring.setAttribute("visibility", "visible");
      tip(describe(p, pp), ev.clientX, ev.clientY);
    });
    hit.addEventListener("mouseleave", () => { ring.setAttribute("visibility", "hidden"); tip(null); });
    hit.addEventListener("click", ev => {
      if (performance.now() - (R.dragEnd || -1e9) < 400) return;    // (the click that ends a drag is not a click; the chart may be new by then)
      const p = near(ev);
      tip(null);
      if (p) choose(p.config_id, !R.chosen.includes(p.config_id));
      else if (R.marked.size) mark([]);                              // on no dot: the marks go
    });
    hit.addEventListener("pointerdown", ev => {                    // a drag: a rectangle, and the dots in it marked
      if (ev.button) return;
      ev.preventDefault();                                         // (no text selected on the way)
      const r = s.getBoundingClientRect(), at = e => [Math.min(Math.max(e.clientX - r.left, m.l), W - m.r), Math.min(Math.max(e.clientY - r.top, m.t), H - m.b)];
      const [x0, y0] = at(ev);
      let box = null;
      const move = e => {
        const [x1, y1] = at(e);
        if (!box && Math.hypot(x1 - x0, y1 - y0) < 5) return;
        box = [Math.min(x0, x1), Math.min(y0, y1), Math.abs(x1 - x0), Math.abs(y1 - y0)];
        tip(null);
        ring.setAttribute("visibility", "hidden");
        Object.entries({ x: box[0], y: box[1], width: box[2], height: box[3], visibility: "visible" }).forEach(([k, v]) => brush.setAttribute(k, v));
      };
      const up = e => {
        window.removeEventListener("pointermove", move);
        window.removeEventListener("pointerup", up);
        brush.setAttribute("visibility", "hidden");
        if (!box) return;
        R.dragEnd = performance.now();
        const [bx, by, bw, bh] = box, inside = pts.filter(p => { const px = x(p.cum_time), py = y(p.reliability); return px >= bx - 4 && px <= bx + bw + 4 && py >= by - 4 && py <= by + bh + 4; });
        mark(inside.map(p => p.config_id), { add: e.shiftKey });
      };
      window.addEventListener("pointermove", move);
      window.addEventListener("pointerup", up);
    });
    box.append(s);
  }

  function tip(text, cx, cy) {
    const t = $("r-tip");
    if (!text) { t.hidden = true; return; }
    t.textContent = text;
    t.hidden = false;
    const w = t.offsetWidth, h = t.offsetHeight;                  // (kept in the window: beside the pointer, or before it)
    t.style.left = `${cx + 12 + w > window.innerWidth - 4 ? Math.max(4, cx - 12 - w) : cx + 12}px`;
    t.style.top = `${cy + 12 + h > window.innerHeight - 4 ? Math.max(4, cy - 12 - h) : cy + 12}px`;
  }

  // ---- two configurations ----
  function renderCompare() {
    const c = R.compare, box = $("r-compare");
    box.replaceChildren();
    $("r-compare-wrap").hidden = !c;
    if (!c) return;
    const s = c.summary;
    box.append(el("p", `${c.a.label} vs ${c.b.label}, on the ${s.both + s.a_only + s.b_only + s.neither} problems both finished: `
      + `both solved ${s.both} (${c.a.label} faster on ${s.a_faster}, ${c.b.label} on ${s.b_faster}); only ${c.a.label} ${s.a_only}; `
      + `only ${c.b.label} ${s.b_only}; neither ${s.neither}.`));
    const t = el("table");
    const head = el("tr");
    ["Problem", c.a.label, "time", c.b.label, "time"].forEach(h => head.append(el("th", h)));
    t.append(head);
    c.rows.filter(r => r.a !== r.b).slice(0, 200).forEach(r => {
      const tr = el("tr");
      [r.problem, r.a, fmt(r.a_time), r.b, fmt(r.b_time)].forEach(v => tr.append(el("td", v)));
      t.append(tr);
    });
    box.append(el("h4", "Where they differ"), t);
  }

  // ---- the saved reports (python -m tres.core.pool report) ----
  function renderReports(o) {
    const list = ((o && o.reports) || []).slice(-15).reverse(), sig = JSON.stringify([tres.refText(tres.pools.current()), list]);
    if (sig === R.reports) return;
    R.reports = sig;
    $("r-saved").hidden = !list.length;
    $("r-report").hidden = true;
    $("r-reports").replaceChildren(...list.map(r => {
      const li = el("li"), b = el("button", `${r.name} ${r.stamp}`, "linkish");
      b.type = "button";
      b.addEventListener("click", async () => {
        try {
          $("r-report").textContent = (await tres.pools.report({ name: r.name, stamp: r.stamp })).markdown;
          $("r-report").dataset.about = `the saved report ${r.name} of ${r.stamp}`;
          $("r-report").hidden = false;
        } catch (e) { note(String(e.message || e), true); }
      });
      li.append(b);
      return li;
    }));
  }

  // ---- loading ----
  async function load() {
    if (!R.shown || !tres.pools.current()) return;
    try {
      const gs = await tres.results.groups({});
      const sel = $("r-group");
      sel.replaceChildren();
      for (const g of gs.groups) {
        const o = el("option", `${g.uno_build}, ${g.time_limit} s, ${g.threads} thread(s), ${g.cpu_model} (${fmt(g.solves)} solves)`);
        o.value = g.key;
        sel.append(o);
      }
      $("r-empty").hidden = !!gs.groups.length;
      $("r-body").hidden = !gs.groups.length;
      note(gs.reading != null ? `reading the results: ${Math.round(100 * gs.reading)}% so far` : "");
      if (!gs.groups.length) return;
      if (!gs.groups.some(g => g.key === R.group)) R.group = gs.groups[0].key;
      sel.value = R.group;
      R.ranking = await tres.results.ranking({ group: R.group, time_source: R.source, common: R.common });
      R.chosen = R.chosen.filter(c => R.ranking.rows.some(r => r.config_id === c));
      const known = new Set(R.ranking.rows.map(r => r.config_id));
      renderRanking();
      const ref = tres.pools.current(), m = (tres.state.machines || []).find(x => x.name === ref.machine);
      try {                                                        // (a machine of older TRES has no such chart; the rest still loads)
        R.pareto = m && !(m.features || []).includes("results-pareto") ? { old: ref.machine }
          : await tres.results.pareto({ group: R.group, time_source: R.source, common: R.common });
      } catch (e) { R.pareto = { error: String(e.message || e) }; }
      if (R.pareto.points) { R.pareto.points.forEach(p => known.add(p.config_id)); R.marked = new Set([...R.marked].filter(c => known.has(c))); }
      drawPareto();
      R.grid = await tres.results.grid({ group: R.group, time_source: R.source });
      drawGrid();
      legend("r-grid-legend", OUTCOMES.filter(o => o[0] !== "c").map(([, label, v]) => [label === "invalid" ? "invalid or crash" : label, v]));
      await loadCharts();
    } catch (e) { note(String(e.message || e), true); }
  }

  async function loadCharts() {
    try {
      R.compare = R.chosen.length === 2 ? await tres.results.compare({ group: R.group, time_source: R.source, a: R.chosen[0], b: R.chosen[1] }) : null;
      renderCompare();
    } catch (e) { note(String(e.message || e), true); }
  }

  /** The view as the agent (or a link) asks: group, time source, common, chosen configurations. */
  async function show({ group, time_source, common, configs, marked } = {}) {
    if (group) R.group = group;
    if (time_source) { R.source = time_source; $("r-source").value = time_source; }
    if (common !== undefined) { R.common = !!common; $("r-common").checked = R.common; }
    if (Array.isArray(configs)) { R.chosen = []; R.slots.clear(); configs.slice(0, 8).forEach(c => { R.chosen.push(c); slotOf(c); }); }
    if (Array.isArray(marked)) R.marked = new Set(marked);
    await load();
    return { group: R.group, time_source: R.source, common: R.common, chosen: R.chosen.slice(), marked: [...R.marked] };
  }

  function start() {
    if (R.started || !$("r-body")) return;
    R.started = true;
    $("r-group").addEventListener("change", ev => { R.group = ev.target.value; R.chosen = []; R.slots.clear(); R.marked.clear(); load(); });
    $("r-pareto-clear").addEventListener("click", () => mark([]));
    $("r-source").addEventListener("change", ev => { R.source = ev.target.value; load(); });
    $("r-common").addEventListener("change", ev => { R.common = ev.target.checked; load(); });
    const cv = $("r-grid");
    cv.addEventListener("mousemove", ev => { const h = gridHit(ev); tip(h ? `${h.config.label} × ${h.problem}: ${h.outcome}` : null, ev.clientX, ev.clientY); });
    cv.addEventListener("mouseleave", () => tip(null));
    cv.addEventListener("click", async ev => {
      const h = gridHit(ev);
      if (!h || h.outcome === "not done") return;
      try {
        const c = await tres.results.cell({ group: R.group, config: h.config.config_id, problem: h.problem });
        const d = await tres.pools.log({ attempt: c.attempt });
        $("r-log").textContent = `${h.config.label} × ${h.problem} (${h.outcome}, attempt ${c.attempt})\n\n` + ((d.logs || [])[0] || {}).text;
        $("r-log").dataset.about = `the log of ${h.config.label} × ${h.problem} (${h.outcome}), attempt ${c.attempt}`;    // (highlight.js)
        $("r-log").hidden = false;
      } catch (e) { note(String(e.message || e), true); }
    });
    window.addEventListener("resize", () => { if (R.shown) { drawGrid(); drawPareto(); } });
    tres.on("pool", ref => {               // another pool: a fresh view (the first, automatic choice keeps a link's)
      const k = ref ? tres.refText(ref) : null;
      if (R.pool != null && k !== R.pool) { R.group = null; R.chosen = []; R.slots.clear(); R.marked.clear(); if (R.shown) load(); }
      R.pool = k;
    });
    tres.on("overview", renderReports);
    renderReports(tres.state.overview);
    tres.on("overview", o => {             // reload only when solves finished since the last look
      const done = o && o.status ? o.status.done : null;
      if (R.shown && done !== R.lastDone) { R.lastDone = done; load(); }
    });
  }

  // a link to a view: #tab=results&group=…&time=cpu|solve|wall&common=1&configs=id,id (read once, at the first show)
  const LINK = (() => { const h = new URLSearchParams(location.hash.slice(1)); return h.get("tab") === "results" ? h : null; })();
  tresShell.onShow("results", () => {
    R.shown = true;
    setTimeout(() => {
      start();
      if (LINK && !R.linked) {
        R.linked = true;
        const t = LINK.get("time");
        show({ group: LINK.get("group") || undefined, time_source: ["cpu", "solve", "wall"].includes(t) ? t : undefined,
          common: LINK.has("common") ? LINK.get("common") === "1" : undefined,
          configs: LINK.get("configs") ? LINK.get("configs").split(",").filter(Boolean) : undefined });
      } else load();
    }, 0);
  });
  for (const t of ["home", "build", "queue", "graph"]) tresShell.onShow(t, () => { R.shown = false; });
  return { R, load, show, mark, drawGrid, drawPareto };
})();
window.tresResults = tresResults;
registerEventDescriber("results", e => `${e.value}${e.config ? ` ${e.config}` : ""} on the Results tab`);
