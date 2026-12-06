"use strict";
// The Queue tab (plans/frontend.md, "Queue"): the chosen pool's order (tiers, parked
// selections, first lists, pause/stop) with buttons to change it, what runs next, the requests
// and their progress, the history of the order (who, from where, what), and a form to add work
// (Build replaces it in Phase 2). Everything goes through window.tres, as the agent's tools do.
// Values from the server are written with textContent, never as HTML. window.tresQueue exposes
// the state to the checks.

const tresQueue = (() => {
  const $ = id => document.getElementById(id);
  const Q = { shown: false, data: null, setsFilled: false };

  const el = (tag, text, cls) => {
    const e = document.createElement(tag);
    if (text !== undefined && text !== null) e.textContent = String(text);
    if (cls) e.className = cls;
    return e;
  };

  function table(id, head, rows) {
    const t = $(id);
    t.replaceChildren();
    const tr = el("tr");
    head.forEach(h => tr.append(el("th", h)));
    t.append(tr);
    for (const cells of rows) {
      const row = el("tr");
      cells.forEach(c => row.append(c instanceof Node ? Object.assign(el("td"), {}).appendChild(c).parentNode || el("td") : el("td", c)));
      t.append(row);
    }
    if (!rows.length) { const row = el("tr"); const td = el("td", "none", "muted"); td.colSpan = head.length; row.append(td); t.append(row); }
  }

  function note(msg, bad) {
    const n = $("q-note");
    n.textContent = msg || "";
    n.classList.toggle("bad", !!bad);
  }

  /** The selector the form describes (tags, problems, a problem set, config labels, option=value). */
  function selector() {
    const sel = {};
    const words = id => ($(id).value || "").split(/[\s,]+/).filter(Boolean);
    if (words("q-tags").length) sel.tags = words("q-tags");
    const pr = {};
    if (words("q-names").length) pr.names = words("q-names");
    if ($("q-sel-set").value) pr.set = $("q-sel-set").value;
    if (Object.keys(pr).length) sel.problems = pr;
    const co = {};
    if (words("q-labels").length) co.labels = words("q-labels");
    const where = {};
    words("q-where").forEach(kv => { const i = kv.indexOf("="); if (i > 0) where[kv.slice(0, i)] = kv.slice(i + 1); });
    if (Object.keys(where).length) co.where = where;
    if (Object.keys(co).length) sel.configs = co;
    return sel;
  }

  function renderOrder(st) {
    const p = (st && st.priority) || {};
    const o = $("q-order");
    o.replaceChildren();
    if (p.pause) o.append(el("div", "PAUSED: runners finish what they run and start nothing new", "bad"));
    if (p.stop) o.append(el("div", "STOP: runners stop as soon as they can", "bad"));
    (p.tiers || []).forEach((t, i) => o.append(el("div",
      `tier ${i + 1}${t.name ? " (" + t.name + ")" : ""}: ${JSON.stringify(Object.fromEntries(Object.entries(t).filter(([k]) => k !== "name")))}`)));
    (p.park || []).forEach(x => o.append(el("div", `parked: ${JSON.stringify(x)}`)));
    if (p.first) o.append(el("div", `first list: ${p.first}`));
    if (!o.childNodes.length) o.append(el("div", "base order (problem by problem), nothing parked", "muted"));
    ((st && st.priority_errors) || []).forEach(e => o.append(el("div", `error: ${e}`, "bad")));
    $("q-summary").textContent = st ? `${st.name}: order version ${p.version || 0}, ${st.pending} to go` : "";
  }

  function bar(done, total) {
    const wrap = el("span", null, "q-bar");
    const fill = el("span", null, "q-fill");
    fill.style.width = total ? `${Math.round(100 * done / total)}%` : "0%";
    wrap.append(fill);
    const box = el("span");
    box.append(wrap, el("span", ` ${done} / ${total}`, "muted"));
    return box;
  }

  async function load() {
    const r = tres.pools.current();
    if (!r) return;
    try {
      const [nxt, hist, reqs] = await Promise.all([tres.queue.next({ pool: r, limit: 50 }),
        tres.queue.history({ pool: r }), tres.queue.requests({ pool: r })]);
      if (!tres.sameRef(r, tres.pools.current())) return;
      Q.data = { next: nxt.pending || [], history: hist.history || [], requests: reqs.requests || [] };
      table("q-next", ["Problem", "Configuration", "Tier", "Attempt"],
        Q.data.next.map(x => [x.problem, x.config, x.tier + (x.parked ? " (parked)" : ""), x.attempt]));
      table("q-requests", ["Request", "Tags", "Problems × configs × repeats", "Settings", "Done", "By"],
        Q.data.requests.slice().reverse().map(x => [x.round + (x.again ? " (again)" : ""), (x.tags || []).join(" "),
          `${x.problems} × ${x.configs} × ${x.repeats}`, `${x.time_limit} s, ${x.threads} thread${x.threads === 1 ? "" : "s"}`,
          bar(x.done, x.solves), `${tres.who(x.by)}${x.via ? " via " + x.via : ""}`]));
      const h = $("q-history");
      h.replaceChildren();
      Q.data.history.slice(-50).reverse().forEach(x => h.append(el("li",
        `v${x.version} ${x.time || ""} ${tres.who(x.user)}${x.via ? " via " + x.via : ""}: ${x.change || ""}${x.valid === false ? " (invalid)" : ""}`)));
    } catch (e) { note(String(e.message || e), true); }
  }

  async function op(name) {
    const body = { pool: tres.pools.current(), op: name };
    if (["first", "park", "unpark"].includes(name)) body.selector = selector();
    if (name === "first" && $("q-name").value.trim()) body.name = $("q-name").value.trim();
    try {
      const d = await tres.queue.order(body, { via: "page" });
      note(`order version ${d.version}: ${d.change}`);
      load();
    } catch (e) { note(String(e.message || e), true); }
  }

  async function addWork() {
    let configs = ($("q-add-configs").value || "").trim();
    try {
      configs = configs === "" || configs === "all" ? "all" : JSON.parse(configs);
      const d = await tres.queue.add({ pool: tres.pools.current(), problem_set: $("q-add-set").value, configs,
        tag: $("q-add-tag").value.trim(), time_limit: Number($("q-add-tl").value || 20),
        threads: Number($("q-add-threads").value || 1), repeats: Number($("q-add-repeats").value || 1),
        again: $("q-add-again").checked }, { via: "page" });
      note(`request ${d.id}: ${d.solves} solves, ${d.new_attempts} new` + ((d.warnings || []).length ? `; ${d.warnings.join("; ")}` : ""));
      load();
    } catch (e) { note(String(e.message || e), true); }
  }

  async function fillSets() {
    if (Q.setsFilled || !tres.pools.current()) return;
    const d = await tres.queue.sets({ pool: tres.pools.current() });
    for (const id of ["q-add-set", "q-sel-set"]) {
      const s = $(id);
      s.replaceChildren();
      if (id === "q-sel-set") { const o = el("option", "(any problem set)"); o.value = ""; s.append(o); }
      (d.sets || []).forEach(x => { const o = el("option", x); o.value = x; s.append(o); });
    }
    Q.setsFilled = true;
  }

  function onOverview(o) {
    $("q-nopool").hidden = !!o;
    $("q-pool").hidden = !o;
    if (!o) return;
    renderOrder(o.status);
    if (Q.shown) { if (!Q.setsFilled) fillSets().catch(() => {}); load(); }
  }

  function start() {
    if (!$("q-pool")) return;
    document.querySelectorAll("[data-q-op]").forEach(b => b.addEventListener("click", () => op(b.dataset.qOp)));
    $("q-add").addEventListener("click", addWork);
    tres.on("overview", o => onOverview(o));
    tres.on("pool", () => { Q.setsFilled = false; Q.data = null; });
    tresShell.onShow("queue", () => { Q.shown = true; fillSets().catch(() => {}); load(); });
    if (tresShell.active() === "queue") Q.shown = true;      // opened on the Queue (#tab=queue): load with the first overview
    tresShell.onShow("home", () => { Q.shown = false; });
    for (const t of ["build", "results", "graph"]) tresShell.onShow(t, () => { Q.shown = false; });
  }

  return { Q, start, load, op, selector };
})();
window.tresQueue = tresQueue;
window.addEventListener("load", () => tresQueue.start());
