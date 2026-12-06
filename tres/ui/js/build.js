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
    started: false, sub: "problems", library: { sets: [], problems: [], space: null, defaults: null },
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
      configs: { matrix: "all", presets: [], fixed: "", include_deferred: false, list: [] },
      settings: Object.assign({ time_limit: 20, threads: 1, repeats: 1, again: false, tag: "" }, d.settings || {}),
    };
  }

  /** The spec the form shows, as plain JSON (what tres.build.preview / add send). */
  function spec() {
    const s = B.spec || emptySpec();
    return JSON.parse(JSON.stringify(s));
  }

  // ---- problems ----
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

  const chosenPaths = () => {
    const all = B.library.problems.map(p => p.path);
    return B.spec.problems.paths === null ? all : B.spec.problems.paths.filter(p => all.includes(p));
  };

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
      const cb = el("input");
      cb.type = "checkbox";
      cb.checked = chosen.has(p.path);
      cb.dataset.path = p.path;
      cb.addEventListener("change", () => togglePaths([p.path], cb.checked, "page"));
      const td = el("td");
      td.append(cb);
      tr.append(td, el("td", p.name), el("td", p.n ?? ""), el("td", p.m ?? ""), el("td", p.class || ""), el("td", p.fbest || ""),
        el("td", p.uno_subset ? "yes" : ""), el("td", p.here ? "" : "missing", p.here ? "" : "bad"));
      t.append(tr);
    }
    $("b-shown").textContent = `${fmt(chosen.size)} of ${fmt(B.library.problems.length)} chosen; ${fmt(shown)} shown`;
  }

  function togglePaths(paths, on, via) {
    const cur = new Set(chosenPaths());
    for (const p of paths) { if (on) cur.add(p); else cur.delete(p); }
    B.spec.problems.paths = cur.size === B.library.problems.length ? null : [...cur];
    changed(via);
  }

  async function loadSet(set) {
    if (!set) return;
    const d = await tres.build.problems({ set });
    B.library.problems = d.problems || [];
    B.setLoaded = set;
    $("b-set").value = set;
  }

  // ---- configurations ----
  function matrixValues(ing) {
    const m = B.spec.configs.matrix;
    if (m === null) return [];
    if (m === "all" || !m || m[ing] === undefined || m[ing] === "all") return B.library.space.ingredients[ing].slice();
    return m[ing].slice();
  }

  function deferredCount(combos) {
    // the deferred rules are option-only ("all" of "option in"): count the combinations they catch
    const rules = (B.library.space.deferred || []).map(r => (r.when && r.when.all) || []);
    return combos.filter(c => rules.some(all => all.length && all.every(x => x.option && (x.in || []).includes(c[x.option])))).length;
  }

  function configCount() {
    const sp = B.library.space;
    if (!sp) return { configs: 0, deferred: 0 };
    let combos = [];
    if (B.spec.configs.matrix !== null) {
      combos = [{}];
      for (const ing of Object.keys(sp.ingredients)) {
        const vals = matrixValues(ing), next = [];
        for (const c of combos) for (const v of vals) next.push(Object.assign({}, c, { [ing]: v }));
        combos = next;
      }
    }
    const deferred = B.spec.configs.include_deferred ? 0 : deferredCount(combos);
    const n = combos.length - deferred + (B.spec.configs.presets || []).length + (B.spec.configs.list || []).length;
    return { configs: n, deferred };
  }

  function renderConfigs() {
    const sp = B.library.space;
    if (!sp) return;
    const box = $("b-matrix");
    box.replaceChildren();
    const useMatrix = B.spec.configs.matrix !== null;
    $("b-usematrix").checked = useMatrix;
    for (const [ing, values] of Object.entries(sp.ingredients)) {
      const row = el("div", null, "b-row");
      row.append(el("span", ing, "b-ing"));
      const on = new Set(matrixValues(ing));
      for (const v of values) {
        const chip = el("button", v, "b-chip" + (useMatrix && on.has(v) ? " on" : ""));
        chip.type = "button";
        chip.disabled = !useMatrix;
        chip.dataset.ing = ing;
        chip.dataset.value = v;
        chip.addEventListener("click", () => toggleValue(ing, v, "page"));
        row.append(chip);
      }
      box.append(row);
    }
    const pr = $("b-presets");
    pr.replaceChildren();
    for (const name of Object.keys(sp.presets).sort()) {
      const lab = el("label", null, "b-preset");
      const cb = el("input");
      cb.type = "checkbox";
      cb.checked = (B.spec.configs.presets || []).includes(name);
      cb.dataset.preset = name;
      cb.addEventListener("change", () => {
        const s = new Set(B.spec.configs.presets || []);
        if (cb.checked) s.add(name); else s.delete(name);
        B.spec.configs.presets = [...s].sort();
        changed("page");
      });
      lab.append(cb, document.createTextNode(` ${name}`));
      pr.append(lab);
    }
    $("b-fixed").value = typeof B.spec.configs.fixed === "string" ? B.spec.configs.fixed
      : Object.entries(B.spec.configs.fixed || {}).map(([k, v]) => `${k}=${v}`).join("\n");
    $("b-include-deferred").checked = !!B.spec.configs.include_deferred;
    const c = configCount();
    $("b-ncfg").textContent = `${fmt(c.configs)} configuration${c.configs === 1 ? "" : "s"}`
      + (c.deferred ? ` (${fmt(c.deferred)} deferred left out: UNO ${sp.uno_version} refuses them)` : "");
  }

  function toggleValue(ing, v, via) {
    const sp = B.library.space;
    let m = B.spec.configs.matrix;
    if (m === "all" || !m) m = Object.fromEntries(Object.keys(sp.ingredients).map(k => [k, "all"]));
    const cur = new Set(m[ing] === "all" || m[ing] === undefined ? sp.ingredients[ing] : m[ing]);
    if (cur.has(v)) cur.delete(v); else cur.add(v);
    m[ing] = cur.size === sp.ingredients[ing].length ? "all" : sp.ingredients[ing].filter(x => cur.has(x));
    B.spec.configs.matrix = Object.values(m).every(x => x === "all") ? "all" : m;
    changed(via);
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
    $("b-dry").textContent = `${fmt(pv.new)} new, ${fmt(pv.already_done)} already done, ${fmt(pv.already_pending)} already pending`
      + (pv.deferred ? ` · ${fmt(pv.deferred)} deferred left out` : "") + (pv.missing.length ? ` · ${pv.missing.length} problem files missing` : "")
      + (e.solve_hours !== undefined ? ` · ≈ ${e.solve_hours < 1 ? fmt(Math.round(e.solve_hours * 60)) + " CPU minutes" : e.solve_hours.toFixed(1) + " CPU hours"}`
        + ` (${e.node_hours_improv.toFixed(2)} Improv node hours; ${e.per_solve_s}s per solve, ${e.from})` : "");
  }

  function renderReview() {
    const pv = B.preview, box = $("b-review");
    box.replaceChildren();
    const into = tres.pools.current();
    box.append(el("p", into ? `Into ${(tres.poolInfo(into) || {}).name || into.key} (${tres.refText(into)})` : "No pool chosen: choose one in the TRES bar, or create one above."));
    if (!pv) { box.append(el("p", "The dry run comes here.", "muted")); return; }
    if (pv.error) { box.append(el("p", pv.error, "bad")); return; }
    const ul = el("ul");
    [[`Problems: ${fmt(pv.problems)}${pv.missing.length ? ` (${pv.missing.length} missing on this machine: ${pv.missing.slice(0, 8).join(", ")}${pv.missing.length > 8 ? ", …" : ""})` : ""}`],
     [`Configurations: ${fmt(pv.configs)}${pv.deferred ? `; ${fmt(pv.deferred)} deferred left out` : ""}${pv.errors.length ? `; refused: ${pv.errors.slice(0, 3).join("; ")}` : ""}`],
     [`Settings: ${B.spec.settings.time_limit} s, ${B.spec.settings.threads} thread(s), ${B.spec.settings.repeats} repeat(s)${B.spec.settings.again ? ", again (a new round)" : ""}, tag ${B.spec.settings.tag || "(none yet)"}`],
     [`Solves: ${fmt(pv.solves)}: ${fmt(pv.new)} new, ${fmt(pv.already_done)} already done, ${fmt(pv.already_pending)} already pending`],
    ].forEach(([t]) => ul.append(el("li", t)));
    if (pv.estimate) ul.append(el("li", `Estimate: ${pv.estimate.solve_hours.toFixed(2)} CPU hours = ${pv.estimate.node_hours_improv.toFixed(2)} node hours on Improv (${pv.estimate.cores_improv} solves at once), ${pv.estimate.minutes_here != null ? `about ${Math.round(pv.estimate.minutes_here)} min on ${((tres.pools.current() || {}).machine || "local") === "local" ? "this machine" : (tres.pools.current() || {}).machine} (${pv.estimate.cores_here} at once)` : "no runners on that machine's login node: jobs only"}; ${pv.estimate.per_solve_s} s per solve, ${pv.estimate.from}.`));
    (pv.warnings || []).forEach(w => ul.append(el("li", w, "bad")));
    box.append(ul);
  }

  function render() {
    if (!B.spec) return;
    renderProblems();
    renderConfigs();
    renderSettings();
    renderBar();
    renderReview();
  }

  /** The form changed (by the person or the agent): log it, redraw, ask for a dry run soon. */
  function changed(via) {
    if (via && via !== "auto") logEvent("build", { value: "changed", summary: $("b-product") ? $("b-product").textContent : "" },
      { actor: via === "agent" ? "agent" : "user" });
    B.preview = null;
    render();
    clearTimeout(B.previewTimer);
    B.previewTimer = setTimeout(() => dryRun().catch(() => {}), 400);
  }

  async function dryRun() {
    if (!tres.pools.current() || !B.spec) return null;
    try { B.preview = await tres.build.preview({}); }
    catch (e) { B.preview = { error: String(e.message || e) }; }
    renderBar();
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

  async function addWork(to) {
    $("b-to").hidden = true;
    try {
      const d = await tres.build.add({ to }, { via: "page" });
      note(`added to ${(tres.poolInfo(tres.pools.current()) || {}).name || "the pool"}: request ${d.id}, ${fmt(d.solves)} solves, `
        + `${fmt(d.new_attempts)} new, ${d.to === "stage" ? "in Stage (move them into the Queue to run them)" : "in the Queue"}`);
      B.preview = null;
      dryRun();
      return d;
    } catch (e) { note(String(e.message || e), true); return null; }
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
    const s = B.spec;
    if (part.problems) {
      if (part.problems.set && part.problems.set !== B.setLoaded) {
        s.problems.set = part.problems.set;
        await loadSet(part.problems.set);
      }
      if ("paths" in part.problems) s.problems.paths = part.problems.paths === null ? null : part.problems.paths.slice();
      if (part.problems.names) {
        const want = new Set(part.problems.names);
        s.problems.paths = B.library.problems.filter(p => want.has(p.name)).map(p => p.path);
      }
    }
    if (part.configs) Object.assign(s.configs, JSON.parse(JSON.stringify(part.configs)));
    if (part.settings) Object.assign(s.settings, part.settings);
    changed(via);
    return spec();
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
    $("b-set").addEventListener("change", async ev => { B.spec.problems.set = ev.target.value; B.spec.problems.paths = null; await loadSet(ev.target.value); changed("page"); });
    for (const id of ["b-search", "b-nmin", "b-nmax", "b-mmin", "b-mmax", "b-class"]) $(id).addEventListener("input", renderProblems);
    for (const id of ["b-constrained", "b-subset"]) $(id).addEventListener("change", renderProblems);
    $("b-all").addEventListener("click", () => togglePaths(B.library.problems.filter(p => passes(p, filters())).map(p => p.path), true, "page"));
    $("b-none").addEventListener("click", () => togglePaths(B.library.problems.filter(p => passes(p, filters())).map(p => p.path), false, "page"));
    $("b-usematrix").addEventListener("change", ev => { B.spec.configs.matrix = ev.target.checked ? "all" : null; changed("page"); });
    $("b-fixed").addEventListener("change", ev => { B.spec.configs.fixed = ev.target.value; changed("page"); });
    $("b-include-deferred").addEventListener("change", ev => { B.spec.configs.include_deferred = ev.target.checked; changed("page"); });
    for (const id of ["b-tl", "b-threads", "b-repeats", "b-again", "b-tag"]) $(id).addEventListener("change", () => { readSettings(); changed("page"); });
    $("b-graph").addEventListener("click", () => tres.build.showOnGraph({}, { via: "page" }).catch(e => note(String(e.message || e), true)));
    $("b-add").addEventListener("click", add);
    document.querySelectorAll("[data-b-to]").forEach(x => x.addEventListener("click", () => chooseTo(x.dataset.bTo)));
    $("b-to-cancel").addEventListener("click", () => { $("b-to").hidden = true; });
    $("b-to-change").addEventListener("click", () => {
      try { localStorage.removeItem(TO_KEY); } catch (e) { /* none */ }
      showRemembered();
      note("the next Add asks again: Stage or Queue");
    });
    showRemembered();
    $("b-dryrun").addEventListener("click", () => dryRun());
    $("b-push").addEventListener("click", async () => {
      const missing = new Set((B.preview && B.preview.missing) || []);
      const paths = B.library.problems.filter(p => missing.has(p.name)).map(p => p.path);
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
    $("b-create").addEventListener("click", async () => {
      try {
        const d = await tres.pools.create({ name: $("b-newpool").value.trim() }, { via: "page" });
        note(`created the pool ${d.name}${d.shared ? " (shared with its group)" : ""}`);
      } catch (e) { note(String(e.message || e), true); }
    });
    tres.on("pool", () => { B.preview = null; if (B.spec) changed("auto"); });
    try { await ensure(); render(); showSub("problems"); listSelections().catch(() => {}); dryRun(); }
    catch (e) { note(String(e.message || e), true); B.started = false; B.retry = true; }   // shown again: try again
  }

  return { B, start, spec, fill, render, dryRun, showSub, ensure, chosenPaths, configCount, add, chooseTo, addTo, TO_KEY };
})();
window.tresBuild = tresBuild;
registerEventDescriber("build", e => `changed the Build form (now ${e.summary || "…"})`);
// after tresAgent.boot() (same script as tresShell.start()) has stored the session token
tresShell.onShow("build", () => setTimeout(() => tresBuild.start(), 0));
