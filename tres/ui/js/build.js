"use strict";
// The Build tab (plans/frontend.md, "Build"): problems × configurations × settings → a pool.
// Sub-tabs Problems, Configurations, Settings and Review, with the product always in view (the
// bar at the bottom: problems × configurations × repeats, and the helper's dry run: new solves,
// already done, left out, problem files missing, an estimate). Everything goes through
// window.tres.build (js/tres_api.js), as the agent's tools do; the agent fills the form with
// tres.build.fill(spec). The form starts from tres/ui/build_defaults.json; saved selections are
// the user's (~/.tres/selections on the machine serving the page, never tracked). Values from the
// server are written with textContent. window.tresBuild exposes the state to the checks.

const tresBuild = (() => {
  const $ = id => document.getElementById(id);
  const B = {
    started: false, sub: "problems", library: { sets: [], problems: [], space: null, defaults: null, bySet: {}, byPath: new Map() },
    spec: null, preview: null, previewTimer: null, setLoaded: null,
  };

  const el = (tag, text, cls) => {
    const e = document.createElement(tag);
    if (text !== undefined && text !== null) e.textContent = String(text);
    if (cls) e.className = cls;
    return e;
  };
  const fmt = n => (n === null || n === undefined ? "" : Number(n).toLocaleString("en-US"));
  function note(msg, bad) { const n = $("b-note"); n.textContent = msg || ""; n.classList.toggle("bad", !!bad); }

  // ---- the spec (what the form says) ----
  function emptySpec() {
    const d = B.library.defaults || {};
    return {
      problems: { set: (d.problems || {}).set || null, paths: null },      // paths: null = every problem of the set
      configs: normalizeConfigs(d.configs || "all"),
      settings: Object.assign({ time_limit: 20, threads: 1, repeats: 1, again: false, tag: "" }, d.settings || {}),
    };
  }

  /** The spec the form shows, as plain JSON (what tres.build.preview / add send). */
  function spec() {
    const s = B.spec || emptySpec();
    return JSON.parse(JSON.stringify(s));
  }

  // ---- problems: one set's library on the left; on the right the basket, from any sets ----
  function filters() {
    const num = id => ($(id).value === "" ? null : Number($(id).value));
    return { search: $("b-search").value.trim().toLowerCase(), nmin: num("b-nmin"), nmax: num("b-nmax"),
      mmin: num("b-mmin"), mmax: num("b-mmax"), constrained: $("b-constrained").value, cls: $("b-class").value.trim().toUpperCase(),
      subset: $("b-subset").checked };
  }

  function passes(p, f) {
    if (f.search && !p.name.toLowerCase().includes(f.search)) return false;
    if (f.nmin !== null && !(p.n >= f.nmin)) return false;
    if (f.nmax !== null && !(p.n <= f.nmax)) return false;
    if (f.mmin !== null && !(p.m >= f.mmin)) return false;
    if (f.mmax !== null && !(p.m <= f.mmax)) return false;
    if (f.constrained === "yes" && p.constrained !== true) return false;
    if (f.constrained === "no" && p.constrained !== false) return false;
    if (f.cls && !(p.class || "").includes(f.cls)) return false;
    if (f.subset && !p.uno_subset) return false;
    return true;
  }

  const setName = set => String(set || "").split("/").pop().replace(/\.json$/, "");
  const setPaths = set => (B.library.bySet[set] || []).map(p => p.path);

  /** The problems Build will use, from any sets (spec paths null = every problem of the left set). */
  const chosenPaths = () => (B.spec.problems.paths === null ? setPaths(B.spec.problems.set) : B.spec.problems.paths.slice());

  /** The basket as the spec writes it: null when it is exactly the left set. */
  function setBasket(paths) {
    const all = setPaths(B.spec.problems.set), cur = [...new Set(paths)];
    B.spec.problems.paths = all.length && cur.length === all.length && all.every(p => cur.includes(p)) ? null : cur;
  }

  /** A chosen problem's facts (its set's row), or what its path says until that set is read. */
  const problemOf = path => B.library.byPath.get(path) || { path, name: path.split("/").pop().replace(/\.nl$/, ""), set: null };

  function renderProblems() {
    const f = filters(), chosen = new Set(chosenPaths());
    const t = $("b-problems");
    t.replaceChildren();
    const head = el("tr");
    ["", "Problem", "Variables", "Constraints", "Class", "Best known", "UNO subset", "Here"].forEach(h => head.append(el("th", h)));
    t.append(head);
    let shown = 0;
    for (const p of B.library.problems) {
      if (!passes(p, f)) continue;
      shown++;
      const tr = el("tr");
      tr.dataset.path = p.path;
      const cb = el("input");
      cb.type = "checkbox";
      cb.checked = chosen.has(p.path);
      cb.dataset.path = p.path;
      cb.setAttribute("aria-label", `Build with ${p.name}`);
      cb.addEventListener("change", () => togglePaths([p.path], cb.checked, "page"));
      if (chosen.has(p.path)) tr.classList.add("in");
      tr.addEventListener("click", ev => { if (ev.target !== cb) togglePaths([p.path], !chosen.has(p.path), "page"); });
      const td = el("td");
      td.append(cb);
      tr.append(td, el("td", p.name), el("td", p.n ?? ""), el("td", p.m ?? ""), el("td", p.class || ""), el("td", p.fbest || ""),
        el("td", p.uno_subset ? "yes" : ""), el("td", p.here ? "" : "missing", p.here ? "" : "bad"));
      t.append(tr);
    }
    $("b-shown").textContent = `(${fmt(shown)} shown of ${fmt(B.library.problems.length)} in ${setName(B.setLoaded)})`;
    renderChosen();
  }

  /** The right column: every chosen problem, by set then name, with a summary. */
  function renderChosen() {
    const rows = chosenPaths().map(problemOf);
    if (rows.some(r => !r.set)) learnPaths();
    const bySet = new Map();
    rows.forEach(r => bySet.set(r.set, (bySet.get(r.set) || 0) + 1));
    const ns = rows.map(r => r.n).filter(x => x !== null && x !== undefined), missing = rows.filter(r => r.here === false).length;
    const m = (tres.pools.current() || {}).machine;
    $("b-chosen-sum").textContent = rows.length
      ? `${fmt(rows.length)} problem${rows.length === 1 ? "" : "s"}: ${[...bySet].map(([s, n]) => `${fmt(n)} from ${s ? setName(s) : "a set not read yet"}`).join(", ")}`
        + (ns.length ? ` · variables ${fmt(Math.min(...ns))}–${fmt(Math.max(...ns))}` : "")
        + (missing ? ` · ${fmt(missing)} missing on ${m && m !== "local" ? m : "this machine"}` : "")
      : "No problems yet: tick some on the left.";
    $("b-clear").disabled = !rows.length;
    const t = $("b-chosen");
    t.replaceChildren();
    const head = el("tr");
    ["Problem", "Set", "Variables", "Constraints", "Class", "Here", ""].forEach(h => head.append(el("th", h)));
    t.append(head);
    rows.sort((a, b) => setName(a.set).localeCompare(setName(b.set)) || a.name.localeCompare(b.name));
    for (const r of rows) {
      const tr = el("tr");
      tr.dataset.path = r.path;
      const rm = el("button", "×", "b-link");
      rm.type = "button";
      rm.title = `Remove ${r.name}`;
      rm.addEventListener("click", () => togglePaths([r.path], false, "page"));
      const td = el("td");
      td.append(rm);
      tr.append(el("td", r.name), el("td", r.set ? setName(r.set) : ""), el("td", r.n ?? ""), el("td", r.m ?? ""), el("td", r.class || ""),
        el("td", r.here === false ? "missing" : "", r.here === false ? "bad" : ""), td);
      t.append(tr);
    }
  }

  /** Read the other sets (once each) until every chosen problem is known: paths from a saved
   *  selection or the agent may come from sets not shown yet. */
  async function learnPaths() {
    if (B.learning) return;
    B.learning = true;
    try {
      const unknown = () => chosenPaths().some(p => !B.library.byPath.has(p));
      for (const x of B.library.sets) {
        if (!unknown()) break;
        if (B.library.bySet[x.path]) continue;
        try { remember(x.path, (await tres.build.problems({ set: x.path })).problems || []); } catch (e) { B.library.bySet[x.path] = []; }
      }
    } finally { B.learning = false; }
    if (B.spec) renderChosen();
  }

  function togglePaths(paths, on, via) {
    const cur = new Set(chosenPaths());
    for (const p of paths) { if (on) cur.add(p); else cur.delete(p); }
    setBasket([...cur]);
    changed(via);
  }

  function remember(set, rows) {
    B.library.bySet[set] = rows;
    for (const p of rows) if (!B.library.byPath.has(p.path)) B.library.byPath.set(p.path, Object.assign({ set }, p));
  }

  async function loadSet(set) {
    if (!set) return;
    if (!B.library.bySet[set] || !B.library.bySet[set].length) remember(set, (await tres.build.problems({ set })).problems || []);
    B.library.problems = B.library.bySet[set];
    B.setLoaded = set;
    $("b-set").value = set;
  }

  /** The left column shows another set; what is chosen stays. */
  async function showSet(set, via) {
    const keep = chosenPaths();
    B.spec.problems.set = set;
    await loadSet(set);
    setBasket(keep);
    changed(via);
  }

  /** For the agent's context: how many problems, from which sets. */
  function problemSummary() {
    const bySet = new Map();
    chosenPaths().map(problemOf).forEach(r => { const k = r.set ? setName(r.set) : "?"; bySet.set(k, (bySet.get(k) || 0) + 1); });
    return { count: chosenPaths().length, sets: [...bySet].map(([set, n]) => ({ set, problems: n })) };
  }

  // ---- configurations (plans/build_options.md): any UNO option, as rows of values ----
  const INGS = () => Object.keys((B.library.space || {}).ingredients || {});
  const KIND_CLS = { ingredient: "ingredient", solver: "discrete", categorical: "discrete", boolean: "discrete", string: "discrete",
    double: "numeric", integer: "numeric" };
  const NOT_VARIED = { output: "an output option: it changes what UNO prints, which the runner reads", input: "an input option (a file of options)",
    interface_only: "the preset: Build varies options, not presets (a preset's own options can be rows)", dead_in_build: "has no effect in this UNO build", single_value: "has a single value" };
  const NUM_RE = /^[+-]?(\d+\.?\d*|\.\d+)([eE][+-]?\d+)?$|^[+-]?inf$/i;

  /** An option's catalogue facts: the helper's (space.options), else the graph's node. */
  function optMeta(name) {
    const sp = B.library.space;
    if (sp && sp.options && sp.options[name]) return Object.assign({ name }, sp.options[name]);
    const n = typeof byId !== "undefined" ? byId.get(name) : null;
    if (!n || n.type !== "option") return null;
    return { name, kind: n.kind, values: n.values || null, default: n.default, group: n.group, role: n.role, availability: n.availability };
  }

  /** Whether Build may vary an option, and why not (the same rule as library.settable). */
  function settableRule(name, m, version) {
    if (!m) return { ok: false, why: "not a UNO option" };
    if (name === "time_limit") return { ok: false, why: "the time limit is set in Settings" };
    if (m.kind === "string") return { ok: false, why: "free text (a path), not varied" };
    if (NOT_VARIED[m.role]) return { ok: false, why: NOT_VARIED[m.role] };
    if (version && m.availability && !m.availability.includes(version)) return { ok: false, why: `not in UNO ${version}` };
    return { ok: true, why: null };
  }
  function settable(nodeOrName) {
    const name = typeof nodeOrName === "string" ? nodeOrName : nodeOrName && nodeOrName.id;
    const m = optMeta(name);
    if (m && m.settable !== undefined) return { ok: !!m.settable, why: m.why || null };
    const v = (B.library.space && B.library.space.uno_version) || (typeof GRAPH !== "undefined" && GRAPH.meta ? GRAPH.meta.uno_version : null);
    return settableRule(name, m, v);
  }

  /** A number written as configurations carry it (as Python's repr, less a trailing ".0"). */
  function canonNumber(x) {
    if (x === 0 || Object.is(x, -0)) return "0";
    if (!isFinite(x)) return x > 0 ? "inf" : "-inf";
    const [mant, ex] = x.toExponential().split("e");
    const e = Number(ex), neg = mant.startsWith("-"), digits = mant.replace("-", "").replace(".", "");
    let out;
    if (e < -4 || e >= 16) {
      out = (digits.length > 1 ? `${digits[0]}.${digits.slice(1)}` : digits) + `e${e < 0 ? "-" : "+"}${String(Math.abs(e)).padStart(2, "0")}`;
    } else if (e < 0) {
      out = "0." + "0".repeat(-e - 1) + digits;
    } else if (digits.length <= e + 1) {
      out = digits + "0".repeat(e + 1 - digits.length);
    } else {
      out = digits.slice(0, e + 1) + "." + digits.slice(e + 1);
    }
    return (neg ? "-" : "") + out;
  }

  /** One value of an option, checked; throws an Error with what is wrong. */
  function canonValue(name, m, v, notes) {
    if (m.kind === "double" || m.kind === "integer") {
      let x;
      if (typeof v === "number") x = v;
      else { const t = String(v).trim(); if (!NUM_RE.test(t)) throw new Error(`${name}: ${JSON.stringify(v)} is not a number`); x = Number(t.replace(/^([+-]?)inf$/i, "$1Infinity")); }
      if (Number.isNaN(x)) throw new Error(`${name}: not a number`);
      if (m.kind === "integer") {
        if (!isFinite(x)) throw new Error(`${name}: an integer, not ${v}`);
        const i = Math.floor(x + 0.5);
        if (i !== x && notes) notes.push(`${name}: ${v} rounded to ${i} (an integer option)`);
        return String(i);
      }
      return canonNumber(x);
    }
    const t = typeof v === "boolean" ? String(v) : (typeof v === "number" && Number.isInteger(v) ? String(v) : String(v).trim());
    if (m.values && !m.values.includes(t)) throw new Error(`${name}: unknown value ${JSON.stringify(t)}; one of ${m.values.join(", ")}`);
    return t;
  }

  function rangePoints(name, m, spec, notes) {
    const lim = ((B.library.space || {}).limits || {}).range_points || 100;
    if (m.kind !== "double" && m.kind !== "integer") throw new Error(`${name}: a range is for numeric options`);
    const [loS, hiS] = spec.range || [];
    const lo = Number(canonValue(name, { kind: "double" }, loS)), hi = Number(canonValue(name, { kind: "double" }, hiS));
    const n = Number(spec.n), scale = spec.scale || "linear";
    if (!Number.isInteger(n) || n < 1 || n > lim) throw new Error(`${name}: 1 to ${lim} points, not ${spec.n}`);
    if (lo > hi) throw new Error(`${name}: the range starts above its end`);
    if (scale === "log" && (lo <= 0 || hi <= 0)) throw new Error(`${name}: a log range needs both ends > 0`);
    if (!isFinite(lo) || !isFinite(hi)) throw new Error(`${name}: a range needs finite ends`);
    let pts;
    if (n === 1) pts = [lo];
    else {
      const mid = [];
      for (let i = 1; i < n - 1; i++) {
        const x = scale === "log" ? 10 ** (Math.log10(lo) + (Math.log10(hi) - Math.log10(lo)) * i / (n - 1)) : lo + (hi - lo) * i / (n - 1);
        mid.push(Number(x.toPrecision(12)));
      }
      pts = [lo, ...mid, hi];
    }
    const out = [...new Set(pts.map(x => canonValue(name, m, x)))];
    if (out.length < n && notes) notes.push(`${name}: ${n} points give ${out.length} distinct integers`);
    return out;
  }

  /** A configs spec in its current shape (the older matrix/fixed shapes converted). Build runs no
   *  presets: an older spec's presets, and its list items naming one, are dropped, each said in
   *  `notes` (when given). */
  function normalizeConfigs(c, notes = []) {
    const ings = INGS().length ? INGS() : ["constraint_relaxation_strategy", "inequality_handling_method", "hessian_model",
      "inertia_correction_strategy", "globalization_mechanism", "globalization_strategy"];
    const out = { options: {}, list: [], include_deferred: false, inactive: {} };
    const noPreset = xs => {
      const keep = xs.filter(x => !(x && typeof x === "object" && "preset" in x));
      if (keep.length < xs.length) notes.push(`${xs.length - keep.length} configuration(s) naming a preset dropped: Build runs no presets`);
      return keep;
    };
    if (c === "all" || c === undefined || c === null) { ings.forEach(k => { out.options[k] = { values: "all" }; }); return out; }
    if (Array.isArray(c)) { out.list = noPreset(c.slice()); return out; }
    if ((c.presets || []).length) notes.push(`presets ${c.presets.join(", ")} dropped: Build runs no presets (their options can be rows)`);
    out.list = (c.list || []).slice();
    out.include_deferred = !!c.include_deferred;
    Object.entries(c.inactive || {}).forEach(([k, v]) => { if (v === "merge") out.inactive[k] = "merge"; });
    const spec = v => (v && typeof v === "object" && !Array.isArray(v) && ("values" in v || "range" in v)) ? JSON.parse(JSON.stringify(v))
      : v === "all" ? { values: "all" } : Array.isArray(v) ? { values: v.slice() } : { values: [v] };
    if ("matrix" in c || "fixed" in c) {
      const noMatrix = c.matrix === null || c.matrix === undefined;        // (the fixed options went with the presets)
      if (!noMatrix) ings.forEach(k => { const v = c.matrix === "all" ? "all" : (c.matrix[k] === undefined ? "all" : c.matrix[k]); out.options[k] = { values: v }; });
      const fixed = typeof c.fixed === "string" ? Object.fromEntries(c.fixed.split("\n").map(l => l.split("#")[0].trim()).filter(Boolean)
        .map(l => { const i = l.indexOf("="); return [l.slice(0, i).trim(), l.slice(i + 1).trim()]; })) : (c.fixed || {});
      if (Object.keys(fixed).length && out.list.length) out.list = out.list.map(x => Object.assign({}, x, fixed));
      if (!noMatrix) Object.entries(fixed).forEach(([k, v]) => { out.options[k] = { values: [String(v)] }; });
      out.list = noPreset(out.list);
      return out;
    }
    Object.entries(c.options || {}).forEach(([k, v]) => { out.options[k] = spec(v); });
    out.list = noPreset(out.list);
    return out;
  }

  /** A row's values (canonical), or its errors. */
  function rowValues(name) {
    const m = optMeta(name), vs = B.spec.configs.options[name] || {}, notes = [];
    try {
      if (!m) throw new Error(`${name}: not a UNO option`);
      if (vs.range) return { values: rangePoints(name, m, vs, notes), notes };
      if (vs.values === "all" || vs.values === undefined) {
        if (!m.values) throw new Error(`${name}: give its values (a list or a range)`);
        return { values: m.values.slice(), notes };
      }
      if (!Array.isArray(vs.values) || !vs.values.length) throw new Error(`${name}: choose at least one value`);
      return { values: [...new Set(vs.values.map(v => canonValue(name, m, v, notes)))], notes };
    } catch (e) { return { values: [], error: String(e.message || e), notes }; }
  }
  const hasRow = name => !!(B.spec && B.spec.configs.options[name]);

  /** The page's count: the product, less the deferred combinations, plus the list; the helper's
   *  dry run gives the exact one. */
  function configCount() {
    const sp = B.library.space;
    if (!sp || !B.spec) return { configs: 0, deferred: 0 };
    const c = B.spec.configs, ings = new Set(INGS());
    const rows = Object.keys(c.options).map(n => [n, rowValues(n).values]);
    const prod = xs => xs.reduce((t, x) => t * x, 1);
    let P = 0, D = 0;
    if (rows.length) {
      P = prod(rows.map(([, v]) => v.length));
      if (!c.include_deferred && P) {
        const ingRows = rows.filter(([n]) => ings.has(n)), other = prod(rows.filter(([n]) => !ings.has(n)).map(([, v]) => v.length));
        let combos = [{}];
        for (const [n, vals] of ingRows) { const next = []; for (const x of combos) for (const v of vals) next.push(Object.assign({}, x, { [n]: v })); combos = next; }
        const rules = (sp.deferred || []).map(r => (r.when && r.when.all) || []);
        D = combos.filter(x => rules.some(all => all.length && all.every(y => y.option && y.option in x && (y.in || []).includes(x[y.option])))).length * other;
      }
    }
    return { configs: P - D + (c.list || []).length, deferred: D };
  }

  // ---- drawing the two columns ----
  function renderOptions() {
    const sp = B.library.space;
    const t = $("b-opt-list");
    t.replaceChildren();
    const head = el("tr");
    ["", "Option", "Kind", "Group", "Default"].forEach(h => head.append(el("th", h)));
    t.append(head);
    const q = $("b-opt-search").value.trim().toLowerCase(), g = $("b-opt-group").value, only = $("b-opt-settable").checked;
    let shown = 0, total = 0;
    for (const [name, m] of Object.entries(sp.options || {})) {
      total++;
      const cls = KIND_CLS[m.kind] || "discrete";
      if (q && !name.toLowerCase().includes(q) && !(m.group || "").toLowerCase().includes(q)) continue;
      if (g.startsWith("cls:") && cls !== g.slice(4)) continue;
      if (g.startsWith("group:") && m.group !== g.slice(6)) continue;
      if (only && !m.settable) continue;
      shown++;
      const tr = el("tr");
      tr.dataset.option = name;
      const cb = el("input");
      cb.type = "checkbox";
      cb.dataset.option = name;
      cb.checked = hasRow(name);                       // ticked = a row on the right
      cb.disabled = !m.settable;
      if (!m.settable) { tr.classList.add("off"); tr.title = m.why; }
      if (hasRow(name)) { tr.classList.add("in"); tr.title = "Building with it: untick to remove"; }
      cb.setAttribute("aria-label", `Build with ${name}`);
      cb.addEventListener("change", () => tick(name, cb.checked));
      const td = el("td");
      td.append(cb);
      tr.append(td, el("td", name), el("td", m.kind), el("td", m.group || ""), el("td", m.default ?? (m.values ? "(preset's)" : "")));
      tr.addEventListener("click", ev => { if (m.settable && ev.target !== cb) tick(name, !hasRow(name)); });
      t.append(tr);
    }
    $("b-opt-shown").textContent = `(${fmt(shown)} of ${fmt(total)} shown)`;
  }

  /** A tick on the left: the option becomes a row on the right; unticked, its row goes. */
  function tick(name, on) {
    if (on === hasRow(name)) return;
    tres.build.vary(on ? { options: [name] } : { remove: [name] }, { via: "page" }).catch(e => { note(String(e.message || e), true); renderOptions(); });
  }

  function fillGroups() {
    const s = $("b-opt-group");
    if (s.options.length) return;
    const add = (v, text, parent) => { const o = el("option", text); o.value = v; (parent || s).append(o); };
    add("", "every option");
    const k = el("optgroup"); k.label = "kind"; s.append(k);
    add("cls:ingredient", "ingredients", k); add("cls:discrete", "discrete", k); add("cls:numeric", "numeric", k);
    const gr = el("optgroup"); gr.label = "catalogue group"; s.append(gr);
    [...new Set(Object.values(B.library.space.options || {}).map(m => m.group).filter(Boolean))].sort().forEach(x => add(`group:${x}`, x, gr));
  }

  function renderRows() {
    const box = $("b-rows");
    box.replaceChildren();
    const c = B.spec.configs;
    for (const name of Object.keys(c.options)) {
      const m = optMeta(name) || { kind: "?" }, vs = c.options[name], rv = rowValues(name);
      const row = el("div", null, "b-orow");
      row.dataset.option = name;
      const head = el("div", null, "b-ohead");
      const nm = el("button", name, "b-oname b-link");
      nm.type = "button";
      nm.title = "Show it on the graph";
      nm.addEventListener("click", () => tres.build.showOnGraph({ option: name }, { via: "page" }).catch(e => note(String(e.message || e), true)));
      const rm = el("button", "×");
      rm.type = "button";
      rm.title = `Remove ${name}`;
      rm.className = "b-link";
      rm.addEventListener("click", () => { delete c.options[name]; delete c.inactive[name]; changed("page"); });
      head.append(nm, el("span", m.kind, "b-kind"), el("span", rv.error ? "no values" : `${rv.values.length} value${rv.values.length === 1 ? "" : "s"}`, "b-nvals"), rm);
      row.append(head);
      const vals = el("div", null, "b-vals");
      if (KIND_CLS[m.kind] !== "numeric") {
        const on = new Set(rv.values);
        for (const v of m.values || []) {
          const chip = el("button", v, "b-chip" + (on.has(v) ? " on" : ""));
          chip.type = "button";
          chip.dataset.option = name;
          chip.dataset.value = v;
          chip.addEventListener("click", () => toggleValue(name, v, "page"));
          vals.append(chip);
        }
      } else {
        const mode = el("select", null, "b-mode");
        [["list", "values"], ["range", "range"]].forEach(([v, t]) => { const o = el("option", t); o.value = v; mode.append(o); });
        mode.value = vs.range ? "range" : "list";
        mode.addEventListener("change", () => {
          const cur = rowValues(name).values;
          c.options[name] = mode.value === "range"
            ? { range: [cur[0] ?? m.default ?? "1", cur[cur.length - 1] ?? m.default ?? "1"], n: Math.max(2, cur.length || 3), scale: "linear" }
            : { values: cur.length ? cur : (m.default != null ? [m.default] : []) };
          changed("page");
        });
        vals.append(mode);
        if (vs.range) {
          const inp = (cls, val, w) => { const x = el("input", null, cls); x.value = val; x.size = w; return x; };
          const lo = inp("b-lo", vs.range[0], 8), hi = inp("b-hi", vs.range[1], 8), n = inp("b-n", vs.n, 3);
          n.type = "number"; n.min = 1;
          const sc = el("select", null, "b-scale");
          ["linear", "log"].forEach(v => { const o = el("option", v); o.value = v; sc.append(o); });
          sc.value = vs.scale || "linear";
          const set = () => { c.options[name] = { range: [lo.value.trim(), hi.value.trim()], n: Number(n.value), scale: sc.value }; changed("page"); };
          [lo, hi, n, sc].forEach(x => x.addEventListener("change", set));
          vals.append(el("span", "from"), lo, el("span", "to"), hi, el("span", "in"), n, el("span", "points,"), sc);
          if (!rv.error) vals.append(el("span", rv.values.join(", "), "b-points muted"));
        } else {
          const li = el("input", null, "b-list");
          li.value = (Array.isArray(vs.values) ? vs.values : []).join(", ");
          li.placeholder = "comma-separated, e.g. 1e-8, 1e-6";
          li.addEventListener("change", () => { c.options[name] = { values: li.value.split(",").map(x => x.trim()).filter(Boolean) }; changed("page"); });
          vals.append(li);
        }
      }
      row.append(vals);
      if (rv.error) row.append(el("div", rv.error, "b-err"));
      (rv.notes || []).forEach(t => row.append(el("div", t, "muted")));
      box.append(row);
    }
    if (!Object.keys(c.options).length) box.append(el("p", "No rows: tick options on the left.", "muted"));
  }

  function renderInactive() {
    const box = $("b-inactive"), pv = B.preview;
    box.replaceChildren();
    const list = (pv && !pv.error && pv.inactive) || [];
    box.hidden = !list.length;
    if (!list.length) return;
    box.append(el("strong", "UNO would ignore some options in some configurations:"));
    const ul = el("ul");
    for (const x of list) {
      const li = el("li");
      li.append(el("span", `${x.option} is ${x.reason === "no effect" ? "read but has no effect" : "not read"} in ${fmt(x.configs)} of `
        + `${fmt(x.of)} configurations${x.when ? ` (it needs: ${x.when})` : ""}`
        + (x.duplicates ? `: ${fmt(x.duplicates)} of them duplicate others in effect.` : ".")
        + (x.decision === "merge" ? ` Merged: ${fmt(x.merged)} fewer.` : "")));
      const why = el("button", "Why? show on the graph");
      why.type = "button";
      why.addEventListener("click", () => tres.build.showOnGraph({ option: x.option }, { via: "page" }).catch(e => note(String(e.message || e), true)));
      li.append(why);
      for (const [v, t] of [["keep", "keep all"], ["merge", "merge duplicates"]]) {
        const lab = el("label");
        const r = el("input");
        r.type = "radio";
        r.name = `b-inact-${x.option}`;
        r.value = v;
        r.dataset.option = x.option;
        r.checked = (B.spec.configs.inactive[x.option] || "keep") === v;
        r.addEventListener("change", () => {
          if (v === "merge") B.spec.configs.inactive[x.option] = "merge"; else delete B.spec.configs.inactive[x.option];
          changed("page");
        });
        lab.append(r, document.createTextNode(` ${t}`));
        li.append(lab);
      }
      const rm = el("button", `remove ${x.option}`);
      rm.type = "button";
      rm.addEventListener("click", () => { delete B.spec.configs.options[x.option]; delete B.spec.configs.inactive[x.option]; changed("page"); });
      li.append(rm);
      ul.append(li);
    }
    box.append(ul);
  }

  function renderConfigs() {
    const sp = B.library.space;
    if (!sp) return;
    fillGroups();
    renderOptions();
    renderRows();
    renderInactive();
    const nl = (B.spec.configs.list || []).length;
    $("b-list-note").hidden = !nl;
    $("b-list-note").textContent = nl ? `and ${nl} configuration(s) given one by one (by the agent or a saved selection)` : "";
    $("b-include-deferred").checked = !!B.spec.configs.include_deferred;
    const pv = B.preview && !B.preview.error ? B.preview : null;
    const cc = pv && pv.config_counts ? { configs: pv.config_counts.configs, deferred: pv.config_counts.deferred, merged: pv.config_counts.merged,
      refused: pv.config_counts.refused } : configCount();
    $("b-ncfg").textContent = `${fmt(cc.configs)} configuration${cc.configs === 1 ? "" : "s"}`
      + (cc.deferred ? ` (${fmt(cc.deferred)} deferred left out: UNO ${sp.uno_version} refuses them)` : "")
      + (cc.merged ? ` · ${fmt(cc.merged)} duplicates merged` : "") + (cc.refused ? ` · ${fmt(cc.refused)} refused` : "");
    const warn = [...((pv && pv.config_warnings) || []), ...((pv && pv.errors) || [])];
    $("b-warn").hidden = !warn.length;
    $("b-warn").textContent = warn.length ? `Notes: ${warn.slice(0, 4).join("; ")}${warn.length > 4 ? "; …" : ""}` : "";
  }

  function toggleValue(name, v, via) {
    const m = optMeta(name), c = B.spec.configs;
    const cur = new Set(rowValues(name).values);
    if (cur.has(v)) cur.delete(v); else cur.add(v);
    c.options[name] = { values: cur.size === (m.values || []).length ? "all" : (m.values || []).filter(x => cur.has(x)) };
    changed(via);
  }

  /** Add options as rows (discrete: every value; numeric: the default), or show those already
   *  there; then open Configurations at the first. Returns what happened. */
  async function vary(names, via = "page", { remove = [] } = {}) {
    await ensure();
    const c = B.spec.configs, out = { added: [], already: [], refused: [], removed: [] };
    for (const name of remove || []) if (c.options[name]) { delete c.options[name]; delete c.inactive[name]; out.removed.push(name); }
    for (const item of names || []) {
      const [name, spec] = typeof item === "string" ? [item, null] : Object.entries(item)[0] || [];
      const st = settable(name);
      if (!st.ok) { out.refused.push({ option: name, why: st.why }); continue; }
      const m = optMeta(name);
      if (spec) { c.options[name] = normalizeConfigs({ options: { [name]: spec } }).options[name]; out.added.push(name); continue; }
      if (c.options[name]) { out.already.push(name); continue; }
      c.options[name] = KIND_CLS[m.kind] === "numeric" ? { values: m.default != null ? [m.default] : [] } : { values: "all" };
      out.added.push(name);
    }
    if (out.added.length || out.removed.length) changed(via);
    if (via !== "agent") {
      if (typeof tresShell !== "undefined" && tresShell.active() !== "build") tresShell.show("build", { via: via === "graph" ? "graph" : "build" });
      showSub("configs");
      const first = out.added[0] || out.already[0];
      setTimeout(() => {
        const row = first && document.querySelector(`.b-orow[data-option="${first}"]`);
        if (row) { row.scrollIntoView({ block: "nearest" }); row.classList.add("flash"); setTimeout(() => row.classList.remove("flash"), 1500); }
      }, 0);
    }
    return Object.assign(out, { configs: configCount().configs });
  }

  // ---- settings ----
  function renderSettings() {
    const s = B.spec.settings;
    $("b-tl").value = s.time_limit;
    $("b-threads").value = s.threads;
    $("b-repeats").value = s.repeats;
    $("b-again").checked = !!s.again;
    $("b-tag").value = s.tag || "";
  }

  const TAG_RE = /^[A-Za-z0-9_.-]{1,64}$/;          // the helper's rule (pool_api.PoolApi._add)
  const cpu = h => (h < 1 ? `${fmt(Math.round(h * 60))} CPU minutes` : `${h.toFixed(1)} CPU hours`);

  /** Settings' right column: what the work will use, and what it means. */
  function renderSettingsSummary() {
    const s = B.spec.settings, ul = $("b-settings-sum");
    ul.replaceChildren();
    const li = (t, bad) => ul.append(el("li", t, bad ? "bad" : ""));
    const tl = Number(s.time_limit), th = Number(s.threads), r = Number(s.repeats || 1);
    li(`${fmt(tl)} s per solve: a solve still running then is a timeout, and costs the full ${fmt(tl)} s`);
    li(`${fmt(th)} thread${th === 1 ? "" : "s"} per solve; each solve ${r === 1 ? "once" : `${fmt(r)} times`}`);
    li(s.again ? "A new round: solves this pool has already done run again" : "Solves this pool has already done are skipped");
    if (!s.tag) li(`No tag given: Add tags this work ${tres.build.defaultTag()} (the date and time you add it)`);
    else if (!TAG_RE.test(s.tag)) li(`Tag ${s.tag}: only letters, digits, . _ - (at most 64)`, true);
    else li(`Tag ${s.tag}: names this work in the Queue and Results`);
    const np = chosenPaths().length, nc = configCount().configs;
    li(`${fmt(np)} problems × ${fmt(nc)} configurations × ${fmt(r)} repeat${r === 1 ? "" : "s"} = ${fmt(np * nc * r)} solves`);
    const pv = B.preview;
    if (!pv) { li("Dry run: …"); return; }
    if (pv.error) { li(`Dry run: ${pv.error}`, true); return; }
    li(`${fmt(pv.new)} new, ${fmt(pv.already_done)} already done, ${fmt(pv.already_pending)} already pending`);
    if (pv.estimate) li(`Estimate: ≈ ${cpu(pv.estimate.solve_hours)} (${pv.estimate.node_hours_improv.toFixed(2)} Improv node hours)`);
    if (pv.worst) li(worstLine(pv.worst));
  }

  // ---- the worst case: every new solve runs until it is killed ----
  const hours = w => `${fmt(w.node_hours)} ${w.caps ? "" : "Improv "}node hours`;
  const worstLine = w => `Worst case: ${hours(w)} (every new solve runs to its time limit)`;

  /** Over 100 node hours in the worst case: say how many, and add only if the person accepts. */
  function askWorst(w, to) {
    B.ask = { to, hours: w.node_hours };
    const lim = w.per_solve_s - 10;
    $("b-worst-text").replaceChildren("In the worst case, this work takes ", el("strong", hours(w)), ". Add it anyway?");
    $("b-worst-why").textContent = `That is ${fmt(w.solves)} new solves of ${fmt(w.per_solve_s)} s each (the ${fmt(lim)} s time limit, and 10 s more before a stuck solve is killed), `
      + `${fmt(w.at_once)} at once on a node. Adding them spends nothing by itself: jobs do`
      + (w.caps ? `, and this pool's job limits stop them at ${fmt(w.caps.pool)} node hours (${fmt(w.caps.all)} for all your pools).` : ".");
    $("b-worst").hidden = false;
    $("b-worst-no").focus();
  }

  function readSettings() {
    B.spec.settings = { time_limit: Number($("b-tl").value || 20), threads: Number($("b-threads").value || 1),
      repeats: Number($("b-repeats").value || 1), again: $("b-again").checked, tag: $("b-tag").value.trim() };
  }

  // ---- the product bar, the dry run, the review ----
  function renderBar() {
    const np = chosenPaths().length, c = configCount(), r = Number(B.spec.settings.repeats || 1);
    $("b-n-problems").textContent = fmt(np);
    $("b-n-configs").textContent = fmt(c.configs);
    $("b-product").textContent = `${fmt(np)} problems × ${fmt(c.configs)} configurations × ${r} repeat${r === 1 ? "" : "s"} = ${fmt(np * c.configs * r)} solves`;
    const pv = B.preview;
    if (!pv) { $("b-dry").textContent = "dry run: …"; return; }
    if (pv.error) { $("b-dry").textContent = `dry run: ${pv.error}`; return; }
    const e = pv.estimate || {};
    const far = (tres.pools.current() || {}).machine;
    $("b-push").hidden = !(pv.missing && pv.missing.length && far && far !== "local");
    $("b-push").textContent = `Push the ${pv.missing ? pv.missing.length : 0} missing problem file(s) to ${far}`;
    $("b-dry").textContent = (pv.quick ? `up to ${fmt(pv.new)} new (too many to check one by one)`
      : `${fmt(pv.new)} new, ${fmt(pv.already_done)} already done, ${fmt(pv.already_pending)} already pending`)
      + (pv.worst && pv.worst.ask ? ` · worst case ${hours(pv.worst)}` : "")
      + (pv.deferred ? ` · ${fmt(pv.deferred)} deferred left out` : "") + (pv.missing.length ? ` · ${pv.missing.length} problem files missing` : "")
      + (e.solve_hours !== undefined ? ` · ≈ ${e.solve_hours < 1 ? fmt(Math.round(e.solve_hours * 60)) + " CPU minutes" : e.solve_hours.toFixed(1) + " CPU hours"}`
        + ` (${e.node_hours_improv.toFixed(2)} Improv node hours; ${e.per_solve_s}s per solve, ${e.from})` : "");
  }

  function renderReview() {
    const pv = B.preview, box = $("b-review");
    box.replaceChildren();
    const into = tres.pools.current();
    box.append(el("p", into ? `Into ${(tres.poolInfo(into) || {}).name || into.key} (${tres.refText(into)})` : "No pool yet: add one on Mission Control."));
    if (!pv) { box.append(el("p", "The dry run comes here.", "muted")); return; }
    if (pv.error) { box.append(el("p", pv.error, "bad")); return; }
    const ul = el("ul");
    [[`Problems: ${fmt(pv.problems)}${pv.missing.length ? ` (${pv.missing.length} missing on this machine: ${pv.missing.slice(0, 8).join(", ")}${pv.missing.length > 8 ? ", …" : ""})` : ""}`],
     [`Configurations: ${fmt(pv.configs)}${pv.deferred ? `; ${fmt(pv.deferred)} deferred left out` : ""}${pv.config_counts && pv.config_counts.merged ? `; ${fmt(pv.config_counts.merged)} duplicates merged` : ""}${pv.errors.length ? `; refused: ${pv.errors.slice(0, 3).join("; ")}` : ""}`],
     ...((pv.inactive || []).map(x => [`${x.option}: ignored by UNO in ${fmt(x.configs)} of ${fmt(x.of)} configurations (${fmt(x.duplicates)} duplicates; ${x.decision === "merge" ? "merged" : "kept"})`])),
     [`Settings: ${B.spec.settings.time_limit} s, ${B.spec.settings.threads} thread(s), ${B.spec.settings.repeats} repeat(s)${B.spec.settings.again ? ", again (a new round)" : ""}, tag ${B.spec.settings.tag || `${tres.build.defaultTag()} (automatic)`}`],
     [`Solves: ${fmt(pv.solves)}: ${fmt(pv.new)} new, ${fmt(pv.already_done)} already done, ${fmt(pv.already_pending)} already pending`],
    ].forEach(([t]) => ul.append(el("li", t)));
    if (pv.estimate) ul.append(el("li", `Estimate: ${pv.estimate.solve_hours.toFixed(2)} CPU hours = ${pv.estimate.node_hours_improv.toFixed(2)} node hours on Improv (${pv.estimate.cores_improv} solves at once), ${pv.estimate.minutes_here != null ? `about ${Math.round(pv.estimate.minutes_here)} min on ${((tres.pools.current() || {}).machine || "local") === "local" ? "this machine" : (tres.pools.current() || {}).machine} (${pv.estimate.cores_here} at once)` : "no runners on that machine's login node: jobs only"}; ${pv.estimate.per_solve_s} s per solve, ${pv.estimate.from}.`));
    if (pv.worst) ul.append(el("li", worstLine(pv.worst), pv.worst.ask ? "bad" : undefined));
    [...(pv.warnings || []), ...(pv.config_warnings || [])].forEach(w => ul.append(el("li", w, "bad")));
    box.append(ul);
  }

  function render() {
    if (!B.spec) return;
    renderProblems();
    renderConfigs();
    renderSettings();
    renderSettingsSummary();
    renderBar();
    renderReview();
  }

  /** The pool the work goes into: the current one. */
  function renderInto() {
    const r = tres.pools.current(), x = r && tres.poolInfo(r), box = $("b-into");
    const m = r && ((tres.state.machines || []).find(k => k.name === r.machine) || {});
    const text = x ? ["Building into ", x.name, ` on ${m.label || r.machine}${x.status === "empty" ? " (new, no work yet)" : ""}`]
      : ["No pool to build into yet: add one on Mission Control.", "", ""];
    if (box.textContent === text.join("")) return;
    box.replaceChildren(text[0], el("strong", text[1]), text[2]);
  }

  /** The form changed (by the person or the agent): log it, redraw, ask for a dry run soon. */
  function changed(via) {
    if (via && via !== "auto") logEvent("build", { value: "changed", summary: $("b-product") ? $("b-product").textContent : "" },
      { actor: via === "agent" ? "agent" : "user" });
    B.preview = null;
    B.ask = null;
    $("b-worst").hidden = true;                      // it asked about other work
    render();
    clearTimeout(B.previewTimer);
    B.previewTimer = setTimeout(() => dryRun().catch(() => {}), 400);
  }

  async function dryRun() {
    if (!tres.pools.current() || !B.spec) return null;
    const seq = (B.dryseq = (B.dryseq || 0) + 1);
    let pv;
    try { pv = await tres.build.preview({}); }
    catch (e) { pv = { error: String(e.message || e) }; }
    if (seq !== B.dryseq) return B.preview;          // a newer dry run was asked for meanwhile
    B.preview = pv;
    renderBar();
    renderConfigs();
    renderSettingsSummary();
    renderReview();
    return B.preview;
  }

  // ---- Add: to Stage or the Queue, asked each time unless a choice is remembered (this browser) ----
  const TO_KEY = "tres-build-add-to";
  function rememberedTo() {
    try { const v = localStorage.getItem(TO_KEY); return v === "stage" || v === "queue" ? v : null; } catch (e) { return null; }
  }
  function showRemembered() {
    const v = rememberedTo();
    $("b-to-note").hidden = !v;
    $("b-to-where").textContent = v === "stage" ? "Stage" : "the Queue";
  }
  /** The choice for the next Add: the remembered one, else null (the page asks). */
  function addTo() { return rememberedTo(); }

  async function add() {
    readSettings();
    const to = rememberedTo();
    if (!to) {                            // ask: Stage or Queue (a tick box remembers the answer)
      $("b-to-remember").checked = false;
      $("b-to").hidden = false;
      return null;
    }
    return addWork(to);
  }

  /** accept: the worst-case node hours the person has just agreed to. */
  async function addWork(to, accept) {
    $("b-to").hidden = $("b-worst").hidden = true;
    B.ask = null;
    const w = B.preview && B.preview.worst;
    if (accept === undefined && w && w.ask) { askWorst(w, to); return null; }
    $("b-add").disabled = true;
    note("adding…");
    try {
      const d = await tres.build.add({ to, accept }, { via: "page" });
      note(`added to ${(tres.poolInfo(tres.pools.current()) || {}).name || "the pool"}: request ${d.id}${d.tag ? `, tag ${d.tag}` : ""}, ${fmt(d.solves)} solves, `
        + `${fmt(d.new_attempts)} new, ${d.to === "stage" ? "in Stage (move them into the Queue to run them)" : "in the Queue"}`);
      B.preview = null;
      dryRun();
      return d;
    } catch (e) {
      if (e.data && e.data.worst) { note(""); askWorst(e.data.worst, to); }
      else note(String(e.message || e), true);
      return null;
    } finally { $("b-add").disabled = false; }
  }

  function chooseTo(to) {
    if ($("b-to-remember").checked) {
      try { localStorage.setItem(TO_KEY, to); } catch (e) { /* private window: asked each time */ }
      showRemembered();
    }
    return addWork(to);
  }

  // ---- saved selections ----
  async function listSelections() {
    const d = await tres.build.selections({});
    const s = $("b-sels");
    s.replaceChildren();
    const o0 = el("option", d.selections.length ? "(saved selections)" : "(none saved)");
    o0.value = "";
    s.append(o0);
    d.selections.forEach(x => { const o = el("option", x.name); o.value = x.name; s.append(o); });
  }

  // ---- the commands' view side (tres.build.fill sets the form) ----
  /** Set the form from a spec (whole or in part). */
  async function fill(part, via) {
    await ensure();
    const s = B.spec, notes = [];
    if (part.problems) {                   // replaces the chosen problems; with add, adds to them
      const pp = part.problems, before = chosenPaths();
      if (pp.set) {
        s.problems.set = pp.set;
        await loadSet(pp.set);
      }
      let picked;                          // undefined: this part names no problems
      if ("paths" in pp) picked = pp.paths === null ? setPaths(s.problems.set) : pp.paths.slice();
      else if (pp.names) {
        const want = new Set(pp.names);
        picked = B.library.problems.filter(p => want.has(p.name)).map(p => p.path);
      } else if (pp.set) picked = setPaths(pp.set);
      if (picked !== undefined) setBasket(pp.add ? before.concat(picked) : picked);
      else setBasket(before);
    }
    if (part.configs) {
      const c = part.configs, dropped = [];
      if (c === "all" || Array.isArray(c) || "matrix" in c || "fixed" in c) s.configs = normalizeConfigs(c, dropped);   // an older shape: the whole
      else {
        const n = normalizeConfigs(c, dropped);
        for (const k of ["options", "list", "include_deferred", "inactive"]) if (k in c) s.configs[k] = n[k];
      }
      if (dropped.length) { note(dropped.join("; "), true); notes.push(...dropped); }
    }
    if (part.settings) Object.assign(s.settings, part.settings);
    changed(via);
    return notes.length ? Object.assign(spec(), { dropped: notes }) : spec();       // (said to the agent too)
  }

  /** Load the library and set the form to the defaults, once: callers at the same moment (the
   *  agent filling the form while the tab starts) share one load, so none resets another's fill. */
  function ensure() {
    if (B.spec) return Promise.resolve();
    if (!B.ensuring) B.ensuring = load().finally(() => { B.ensuring = null; });
    return B.ensuring;
  }

  async function load() {
    const [sets, sp] = await Promise.all([tres.build.sets({}), tres.build.space({})]);
    B.library.sets = sets.sets || [];
    B.library.space = sp;
    B.library.defaults = sp.defaults || {};
    const s = $("b-set");
    s.replaceChildren();
    B.library.sets.forEach(x => { const o = el("option", `${x.name} (${x.problems}${x.here < x.problems ? `, ${x.here} here` : ""})`); o.value = x.path; s.append(o); });
    B.spec = emptySpec();
    if (B.spec.problems.set) await loadSet(B.spec.problems.set);
  }

  function showSub(name) {
    B.sub = name;
    document.querySelectorAll("[data-b-sub]").forEach(b => b.setAttribute("aria-selected", String(b.dataset.bSub === name)));
    document.querySelectorAll("[data-b-view]").forEach(v => { v.hidden = v.dataset.bView !== name; });
    if (name === "review") dryRun();
  }

  async function start() {
    if (B.started || !$("b-form")) return;
    B.started = true;
    if (B.retry) { B.retry = false; render(); listSelections().catch(() => {}); return void ensure().then(() => { render(); dryRun(); }).catch(e => { note(String(e.message || e), true); B.started = false; B.retry = true; }); }
    document.querySelectorAll("[data-b-sub]").forEach(b => b.addEventListener("click", () => showSub(b.dataset.bSub)));
    $("b-set").addEventListener("change", ev => showSet(ev.target.value, "page").catch(e => note(String(e.message || e), true)));
    $("b-clear").addEventListener("click", () => { B.spec.problems.paths = []; changed("page"); });
    for (const id of ["b-search", "b-nmin", "b-nmax", "b-mmin", "b-mmax", "b-class"]) $(id).addEventListener("input", renderProblems);
    for (const id of ["b-constrained", "b-subset"]) $(id).addEventListener("change", renderProblems);
    $("b-all").addEventListener("click", () => togglePaths(B.library.problems.filter(p => passes(p, filters())).map(p => p.path), true, "page"));
    $("b-none").addEventListener("click", () => togglePaths(B.library.problems.filter(p => passes(p, filters())).map(p => p.path), false, "page"));
    $("b-opt-search").addEventListener("input", renderOptions);
    for (const id of ["b-opt-group", "b-opt-settable"]) $(id).addEventListener("change", renderOptions);
    $("b-include-deferred").addEventListener("change", ev => { B.spec.configs.include_deferred = ev.target.checked; changed("page"); });
    for (const id of ["b-tl", "b-threads", "b-repeats", "b-again", "b-tag"]) $(id).addEventListener("change", () => { readSettings(); changed("page"); });
    $("b-graph").addEventListener("click", () => tres.build.showOnGraph({}, { via: "page" }).catch(e => note(String(e.message || e), true)));
    $("b-add").addEventListener("click", add);
    document.querySelectorAll("[data-b-to]").forEach(x => x.addEventListener("click", () => chooseTo(x.dataset.bTo)));
    $("b-to-cancel").addEventListener("click", () => { $("b-to").hidden = true; });
    $("b-worst-yes").addEventListener("click", () => { if (B.ask) addWork(B.ask.to, B.ask.hours); });
    $("b-worst-no").addEventListener("click", () => { B.ask = null; $("b-worst").hidden = true; note("nothing added"); });
    $("b-to-change").addEventListener("click", () => {
      try { localStorage.removeItem(TO_KEY); } catch (e) { /* none */ }
      showRemembered();
      note("the next Add asks again: Stage or Queue");
    });
    showRemembered();
    $("b-dryrun").addEventListener("click", () => dryRun());
    $("b-push").addEventListener("click", async () => {
      const missing = new Set((B.preview && B.preview.missing) || []);
      const paths = chosenPaths().filter(p => missing.has(problemOf(p).name));
      try {
        const d = await tres.build.pushMissing({ paths }, { via: "page" });
        note(`pushed ${d.files} problem file(s) to ${d.machine}`);
        dryRun();
      } catch (e) { note(String(e.message || e), true); }
    });
    $("b-save").addEventListener("click", async () => {
      try { await tres.build.save({ name: $("b-selname").value.trim() }, { via: "page" }); note("saved"); listSelections(); }
      catch (e) { note(String(e.message || e), true); }
    });
    $("b-load").addEventListener("click", async () => {
      try { if ($("b-sels").value) { await tres.build.load({ name: $("b-sels").value }, { via: "page" }); note(`loaded ${$("b-sels").value}`); } }
      catch (e) { note(String(e.message || e), true); }
    });
    $("b-delete").addEventListener("click", async () => {
      try { if ($("b-sels").value) { await tres.build.remove({ name: $("b-sels").value }, { via: "page" }); listSelections(); } }
      catch (e) { note(String(e.message || e), true); }
    });
    tres.on("pool", () => { renderInto(); B.preview = null; if (B.spec) changed("auto"); });
    tres.on("pools", renderInto);
    renderInto();
    try { await ensure(); render(); showSub(B.sub || "problems"); listSelections().catch(() => {}); dryRun(); }
    catch (e) { note(String(e.message || e), true); B.started = false; B.retry = true; }   // shown again: try again
  }

  return { B, start, spec, fill, render, dryRun, showSub, ensure, chosenPaths, problemSummary, showSet, configCount, add, chooseTo, addTo, TO_KEY,
    vary, settable, settableRule, hasRow, rowValues, canonNumber, canonValue, rangePoints, normalizeConfigs, optMeta };
})();
window.tresBuild = tresBuild;
registerEventDescriber("build", e => `changed the Build form (now ${e.summary || "…"})`);
registerEventDescriber("build-vary", e => `added ${(e.added || []).join(", ") || "no option"} to Build's configurations${(e.refused || []).length ? ` (refused: ${e.refused.join(", ")})` : ""}`);
registerEventDescriber("build-why", e => `showed on the graph why UNO ignores ${e.option}`);
// after tresAgent.boot() (same script as tresShell.start()) has stored the session token
tresShell.onShow("build", () => setTimeout(() => tresBuild.start(), 0));
tresShell.sub("build", () => document.querySelector(`[data-b-sub="${tresBuild.B.sub}"]`).firstChild.textContent.trim());
