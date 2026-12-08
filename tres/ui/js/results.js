"use strict";
// The Results tab (plans/frontend.md, "Results"): for the chosen pool, within one comparability
// group (UNO build, time limit, threads, CPU model):
//   - the ranking (reliability, then cumulative time for a time source; or only the problems
//     every configuration finished), a table; choose configurations from it (up to 8);
//   - the grid: configurations (ranked) × problems, one cell per outcome; hover names it, a click
//     shows that solve's log;
//   - performance profiles (Dolan and Moré) of the chosen configurations;
//   - two chosen configurations compared problem by problem.
// Colours (validated with the dataviz skill's validator, 2026-12-06): outcomes take the first
// three categorical slots (solved blue, unsolved orange, timeout aqua: all pairs pass in light
// and dark), invalid or crash a dark neutral, not done the grid's tone; profile lines take the
// eight slots in fixed order, a configuration keeping its colour while it stays chosen. Colour
// never stands alone: legends with labels, direct labels on up to four lines, hover text, and a
// table view of every chart. Everything goes through window.tres.results, as the agent's tools do.
// Values from the server are written with textContent. window.tresResults exposes the state.

const tresResults = (() => {
  const $ = id => document.getElementById(id);
  const SVG = "http://www.w3.org/2000/svg";
  const R = { shown: false, group: null, source: "cpu", common: false, chosen: [], slots: new Map(), ranking: null, grid: null, profile: null };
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
    loadCharts();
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
      cb.title = "compare and profile";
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

  // ---- performance profiles (SVG, log tau) ----
  function drawProfile() {
    const box = $("r-profile");
    box.replaceChildren();
    const pf = R.profile;
    $("r-profile-wrap").hidden = !pf || !pf.series.length;
    if (!pf || !pf.series.length) return;
    const W = Math.max(360, box.clientWidth || 700), H = 300, m = { l: 44, r: 150, t: 10, b: 34 };
    const x = tau => m.l + (Math.log10(tau) / Math.log10(pf.taus[pf.taus.length - 1])) * (W - m.l - m.r);
    const y = v => m.t + (1 - v) * (H - m.t - m.b);
    const s = svg("svg", { width: W, height: H, viewBox: `0 0 ${W} ${H}`, role: "img", "aria-label": "performance profiles" });
    for (const v of [0, 0.25, 0.5, 0.75, 1]) {
      s.append(svg("line", { x1: m.l, x2: W - m.r, y1: y(v), y2: y(v), stroke: css("--grid"), "stroke-width": 1 }));
      const t = svg("text", { x: m.l - 6, y: y(v) + 4, "text-anchor": "end", class: "r-axis" }); t.textContent = `${Math.round(v * 100)}%`; s.append(t);
    }
    const top = pf.taus[pf.taus.length - 1] * 1.0001;
    let ticks = [0, 1, 2, 3, 4].flatMap(k => [1, 2, 5].map(b => b * 10 ** k)).filter(t => t <= top);
    if (ticks.length > 9) ticks = ticks.filter(t => Math.log10(t) % 1 === 0);
    for (const tau of ticks) {
      const t = svg("text", { x: x(tau), y: H - m.b + 16, "text-anchor": "middle", class: "r-axis" }); t.textContent = `${tau}×`; s.append(t);
    }
    const xl = svg("text", { x: (m.l + W - m.r) / 2, y: H - 4, "text-anchor": "middle", class: "r-axis" });
    xl.textContent = `within τ × the best ${pf.time_source} time (log scale)`;
    s.append(xl);
    const ends = [];
    for (const sr of pf.series) {
      const d = pf.taus.map((tau, i) => `${i ? "L" : "M"}${x(tau).toFixed(1)},${y(sr.values[i]).toFixed(1)}`).join("");
      s.append(svg("path", { d, fill: "none", stroke: css(`--series-${slotOf(sr.config_id)}`), "stroke-width": 2, "stroke-linejoin": "round" }));
      ends.push({ y: y(sr.values[sr.values.length - 1]), label: sr.label, slot: slotOf(sr.config_id) });
    }
    if (pf.series.length <= 4) {                         // direct labels, nudged apart
      ends.sort((a, b) => a.y - b.y);
      for (let i = 1; i < ends.length; i++) ends[i].y = Math.max(ends[i].y, ends[i - 1].y + 13);
      for (const e of ends) { const t = svg("text", { x: W - m.r + 6, y: e.y + 4, class: "r-direct" }); t.textContent = e.label; s.append(t); }
    }
    const cross = svg("line", { y1: m.t, y2: H - m.b, stroke: css("--ink-2"), "stroke-width": 1, visibility: "hidden" });
    s.append(cross);
    const hit = svg("rect", { x: m.l, y: m.t, width: W - m.l - m.r, height: H - m.t - m.b, fill: "transparent" });
    hit.addEventListener("mousemove", ev => {
      const rect = s.getBoundingClientRect(), px = ev.clientX - rect.left;
      const i = Math.max(0, Math.min(pf.taus.length - 1, Math.round(((px - m.l) / (W - m.l - m.r)) * (pf.taus.length - 1))));
      cross.setAttribute("x1", x(pf.taus[i])); cross.setAttribute("x2", x(pf.taus[i])); cross.setAttribute("visibility", "visible");
      tip(`τ = ${pf.taus[i]}: ` + pf.series.map(sr => `${sr.label} ${(100 * sr.values[i]).toFixed(1)}%`).join(" · "), ev.clientX, ev.clientY);
    });
    hit.addEventListener("mouseleave", () => { cross.setAttribute("visibility", "hidden"); tip(null); });
    s.append(hit);
    box.append(s);
    legend("r-profile-legend", pf.series.map(sr => [`${sr.label} (solved ${sr.solved})`, `--series-${slotOf(sr.config_id)}`]));
    $("r-profile-legend").append(el("span", `· out of the ${pf.problems} problems at least one of these solved`, "muted"));
    const t = $("r-profile-table");
    t.replaceChildren();
    const marks = [1, 2, 4, 10, 100];
    const head = el("tr");
    head.append(el("th", "Configuration"));
    marks.forEach(mk => head.append(el("th", `τ ≤ ${mk}`)));
    t.append(head);
    for (const sr of pf.series) {
      const tr = el("tr");
      tr.append(el("td", sr.label));
      marks.forEach(mk => { const i = pf.taus.findIndex(tau => tau >= mk); tr.append(el("td", i < 0 ? "" : `${(100 * sr.values[i]).toFixed(1)}%`)); });
      t.append(tr);
    }
  }

  function tip(text, cx, cy) {
    const t = $("r-tip");
    if (!text) { t.hidden = true; return; }
    t.textContent = text;
    t.hidden = false;
    t.style.left = `${cx + 12}px`;
    t.style.top = `${cy + 12}px`;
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
      renderRanking();
      R.grid = await tres.results.grid({ group: R.group, time_source: R.source });
      drawGrid();
      legend("r-grid-legend", OUTCOMES.filter(o => o[0] !== "c").map(([, label, v]) => [label === "invalid" ? "invalid or crash" : label, v]));
      await loadCharts();
    } catch (e) { note(String(e.message || e), true); }
  }

  async function loadCharts() {
    try {
      R.profile = R.chosen.length ? await tres.results.profile({ group: R.group, time_source: R.source, configs: R.chosen }) : null;
      drawProfile();
      R.compare = R.chosen.length === 2 ? await tres.results.compare({ group: R.group, time_source: R.source, a: R.chosen[0], b: R.chosen[1] }) : null;
      renderCompare();
    } catch (e) { note(String(e.message || e), true); }
  }

  /** The view as the agent (or a link) asks: group, time source, common, chosen configurations. */
  async function show({ group, time_source, common, configs } = {}) {
    if (group) R.group = group;
    if (time_source) { R.source = time_source; $("r-source").value = time_source; }
    if (common !== undefined) { R.common = !!common; $("r-common").checked = R.common; }
    if (Array.isArray(configs)) { R.chosen = []; R.slots.clear(); configs.slice(0, 8).forEach(c => { R.chosen.push(c); slotOf(c); }); }
    await load();
    return { group: R.group, time_source: R.source, common: R.common, chosen: R.chosen.slice() };
  }

  function start() {
    if (R.started || !$("r-body")) return;
    R.started = true;
    $("r-group").addEventListener("change", ev => { R.group = ev.target.value; R.chosen = []; R.slots.clear(); load(); });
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
    window.addEventListener("resize", () => { if (R.shown) { drawGrid(); drawProfile(); } });
    tres.on("pool", ref => {               // another pool: a fresh view (the first, automatic choice keeps a link's)
      const k = ref ? tres.refText(ref) : null;
      if (R.pool != null && k !== R.pool) { R.group = null; R.chosen = []; R.slots.clear(); if (R.shown) load(); }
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
  return { R, load, show, drawGrid, drawProfile };
})();
window.tresResults = tresResults;
registerEventDescriber("results", e => `${e.value} ${e.config} on the Results tab`);
