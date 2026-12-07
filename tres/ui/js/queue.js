"use strict";
// The Queue tab (plans/queue_board.md): the chosen pool's solves on a board of three columns,
// Stage (held back), Queue (what runs next, in order; running ones first) and Completed (newest
// first), a page each with a filter. Drag cards (pointer events) to arrange them:
//   - within the Queue: a new place in the order;
//   - Stage -> Queue (at the drop) and Queue -> Stage: release or hold back;
//   - Completed -> Queue or Stage: run that solve again, exactly.
// Click selects, Ctrl/Cmd-click adds, Shift-click takes a range; a dragged selection moves as one
// block; the buttons do the same for far moves (and the keyboard: arrows, Space, Escape). Running
// solves are never moved. Every change goes through window.tres (as the agent's tools do). While a
// drag or a change is in progress the board is not redrawn; what arrives meanwhile is drawn after.
// Values from the server are written with textContent, never as HTML. window.tresQueue exposes the
// state and the drop logic to the checks.

const tresQueue = (() => {
  const $ = id => document.getElementById(id);
  const COLS = ["stage", "queue", "completed"];
  const Q = { shown: false, data: null, extra: null, offsets: { stage: 0, queue: 0, completed: 0 }, filter: "", limit: 100,
    sel: { col: null, ids: new Set(), anchor: null }, focus: null, drag: null, armed: null, busy: false, pending: null, seq: 0 };

  const el = (tag, text, cls) => {
    const e = document.createElement(tag);
    if (text !== undefined && text !== null) e.textContent = String(text);
    if (cls) e.className = cls;
    return e;
  };
  const fmt = n => (n === null || n === undefined ? "" : Number(n).toLocaleString("en-US"));
  const listEl = col => $(`q-list-${col}`);
  const colEl = col => document.querySelector(`.q-col[data-col="${col}"]`);
  const cardEl = sid => document.querySelector(`.q-card[data-solve="${sid}"]`);

  function note(msg, bad) {
    const n = $("q-note");
    n.textContent = msg || "";
    n.classList.toggle("bad", !!bad);
  }

  function table(id, head, rows) {
    const t = $(id);
    t.replaceChildren();
    const tr = el("tr");
    head.forEach(h => tr.append(el("th", h)));
    t.append(tr);
    for (const cells of rows) {
      const row = el("tr");
      cells.forEach(c => { const td = el("td"); if (c instanceof Node) td.append(c); else td.textContent = c == null ? "" : String(c); row.append(td); });
      t.append(row);
    }
    if (!rows.length) { const row = el("tr"); const td = el("td", "none", "muted"); td.colSpan = head.length; row.append(td); t.append(row); }
  }

  function bar(done, total) {
    const wrap = el("span", null, "q-bar");
    const fill = el("span", null, "q-fill");
    fill.style.width = total ? `${Math.round(100 * done / total)}%` : "0%";
    wrap.append(fill);
    const box = el("span");
    box.append(wrap, el("span", ` ${fmt(done)} / ${fmt(total)}`, "muted"));
    return box;
  }

  // ---- loading: the board, the requests and the history; never redrawn under a drag ----
  async function load() {
    const r = tres.pools.current();
    if (!r || !Q.shown) return;
    const seq = ++Q.seq;
    try {
      const [b, hist, reqs] = await Promise.all([
        tres.queue.board({ pool: r, filter: Q.filter, limit: Q.limit, offsets: Q.offsets }),
        tres.queue.history({ pool: r }), tres.queue.requests({ pool: r })]);
      if (seq !== Q.seq || !tres.sameRef(r, tres.pools.current())) return;     // a newer load, or another pool
      Q.extra = { history: hist.history || [], requests: reqs.requests || [] };
      $("q-old").hidden = true;
      if (Q.drag || Q.busy) { Q.pending = b; renderExtras(); return; }
      Q.data = b;
      render();
      renderExtras();
    } catch (e) {
      if (seq !== Q.seq) return;
      if (e.status === 404 && /board/.test(String(e.message))) {
        $("q-old").hidden = false;
        $("q-old").textContent = `${r.machine}'s helper runs older TRES, without the board: push the code there (python -m tres.core.push code).`;
      } else note(String(e.message || e), true);
    }
  }

  /** Another pool was chosen: nothing of the last one stays in view while the new one is read. */
  function blank() {
    if (Q.drag) cancelDrag();
    Object.assign(Q, { data: null, pending: null, extra: null, filter: "", focus: null, offsets: { stage: 0, queue: 0, completed: 0 } });
    $("q-filter").value = "";
    $("q-summary").textContent = "Loading…";
    note("");
    for (const id of ["q-state", "q-old"]) $(id).hidden = true;
    for (const col of COLS) { listEl(col).replaceChildren(); $(`q-count-${col}`).textContent = ""; $(`q-pager-${col}`).replaceChildren(); }
    for (const id of ["q-requests", "q-history"]) $(id).replaceChildren();
    clearSelection();
  }

  function flushPending() {
    if (Q.pending && !Q.drag && !Q.busy) {
      Q.data = Q.pending;
      Q.pending = null;
      render();
    }
  }

  // ---- drawing ----
  function sub(card, col) {
    const bits = [card.settings];
    if (card.repeat) bits.push(`repeat ${card.repeat + 1}`);
    if (col === "queue") {
      if (card.running) bits.push(`running on ${card.running}`);
      else if (card.tier === "first") bits.push("placed by hand");
      else if (card.tier && card.tier !== "base order") bits.push(card.tier);
    } else if (col === "stage") {
      if (card.parked && card.parked.startsWith("rule: ")) bits.push(`parked by the rule ${card.parked.slice(6)}`);
    } else {
      bits.push(card.outcome || "");
      if (card.finished) bits.push(card.finished.replace("T", " ").slice(5, 16));
      if (card.rounds > 1) bits.push(`run ${card.rounds} times`);
    }
    return bits.filter(Boolean).join(" · ");
  }

  function makeCard(card, col) {
    const li = el("li", null, "q-card");
    li.dataset.solve = card.solve;
    li.dataset.col = col;
    li.setAttribute("role", "option");
    li.append(el("div", `${card.problem} × ${card.config}`), el("div", sub(card, col), "q-sub"));
    li.title = `${card.problem} × ${card.config} (${card.settings}; solve ${card.solve}, round ${card.round})`;
    if (card.running && col === "queue") li.classList.add("running");
    if (col === "completed" && card.outcome)
      li.classList.add(`o-${["invalid", "crash"].includes(card.outcome) ? "failed" : card.outcome}`);
    const on = Q.sel.col === col && Q.sel.ids.has(card.solve);
    li.classList.toggle("sel", on);
    li.setAttribute("aria-selected", on ? "true" : "false");
    if (Q.focus === card.solve) li.classList.add("focus");
    return li;
  }

  function pager(col, c) {
    const box = $(`q-pager-${col}`);
    box.replaceChildren();
    if (c.total <= Q.limit && !c.offset) return;
    const from = c.total ? c.offset + 1 : 0, to = Math.min(c.offset + Q.limit, c.total);
    box.append(el("span", `${fmt(from)}–${fmt(to)} of ${fmt(c.total)}`, "muted"));
    const go = (label, off, ok) => {
      const b = el("button", label);
      b.type = "button";
      b.disabled = !ok;
      b.addEventListener("click", () => { Q.offsets[col] = Math.max(0, off); load(); });
      box.append(b);
    };
    go("Prev", c.offset - Q.limit, c.offset > 0);
    go("Next", c.offset + Q.limit, to < c.total);
  }

  function render() {
    const d = Q.data;
    if (!d) return;
    const name = (tres.poolInfo(tres.pools.current()) || {}).name || "";
    const k = d.counts || {};
    $("q-summary").textContent = `${name}: ${fmt(k.queue)} in the Queue (${fmt(k.running)} running), ${fmt(k.stage)} in Stage, `
      + `${fmt(k.completed)} completed; order version ${d.version}${d.filter ? `; filter “${d.filter}”` : ""}`;
    $("q-state").hidden = !(d.pause || d.stop);
    $("q-state-text").textContent = d.stop ? "STOP: runners stop as soon as they can; nothing new starts until you resume."
      : "PAUSED: runners finish what they run and start nothing new.";
    if ((d.old_runners || []).length) {
      $("q-old").hidden = false;
      $("q-old").textContent = `${d.old_runners.length} runner(s) run older TRES and ignore Stage and runs again: `
        + `${d.old_runners.slice(0, 4).join(", ")}. Drain them and start new ones on this code.`;
    }
    for (const col of COLS) {
      const c = (d.columns || {})[col] || { total: 0, offset: 0, cards: [] };
      const list = listEl(col);
      const top = list.scrollTop;
      list.replaceChildren(...c.cards.map(x => makeCard(x, col)));
      if (!c.cards.length) list.append(el("li", d.filter ? "nothing matches the filter" : "empty", "muted"));
      list.scrollTop = top;
      $(`q-count-${col}`).textContent = d.filter && c.total !== k[col] ? `${fmt(c.total)} of ${fmt(k[col])}` : fmt(k[col]);
      pager(col, c);
    }
    renderSelbar();
  }

  function renderExtras() {
    const x = Q.extra;
    if (!x) return;
    table("q-requests", ["Request", "Tags", "Size", "Settings", "Done", "By"],
      x.requests.slice().reverse().map(r => [r.round + (r.again && r.kind !== "rerun" ? " (again)" : ""), (r.tags || []).join(" "),
        r.kind === "rerun" ? `run again: ${fmt(r.solves_listed)} solve(s)` : `${r.problems} × ${r.configs} × ${r.repeats}`,
        `${r.time_limit} s, ${r.threads} thread${r.threads === 1 ? "" : "s"}`, bar(r.done, r.solves),
        `${tres.who(r.by)}${r.via ? " via " + r.via : ""}`]));
    const h = $("q-history");
    h.replaceChildren();
    x.history.slice(-50).reverse().forEach(v => h.append(el("li",
      `v${v.version} ${v.time || ""} ${tres.who(v.user)}${v.via ? " via " + v.via : ""}: ${v.change || ""}`
      + (v.pruned ? " (its lists pruned)" : v.valid === false ? " (invalid)" : ""))));
  }

  // ---- selection ----
  function cardsOf(col) { return [...listEl(col).querySelectorAll(".q-card")]; }
  function idsOf(col) { return cardsOf(col).map(c => c.dataset.solve); }
  function cardData(sid) {
    for (const col of COLS) {
      const x = (((Q.data || {}).columns || {})[col] || { cards: [] }).cards.find(c => c.solve === sid);
      if (x) return x;
    }
    return null;
  }

  function select(col, sid, { add = false, range = false } = {}) {
    if (Q.sel.col !== col) Q.sel = { col, ids: new Set(), anchor: null };
    if (range && Q.sel.anchor) {
      const ids = idsOf(col), a = ids.indexOf(Q.sel.anchor), b = ids.indexOf(sid);
      if (a >= 0 && b >= 0) ids.slice(Math.min(a, b), Math.max(a, b) + 1).forEach(x => Q.sel.ids.add(x));
    } else if (add) {
      if (Q.sel.ids.has(sid)) Q.sel.ids.delete(sid); else Q.sel.ids.add(sid);
      Q.sel.anchor = sid;
    } else {
      Q.sel.ids = new Set([sid]);
      Q.sel.anchor = sid;
    }
    Q.focus = sid;
    paintSelection();
  }

  function clearSelection() {
    Q.sel = { col: null, ids: new Set(), anchor: null };
    paintSelection();
  }

  function paintSelection() {
    for (const c of document.querySelectorAll(".q-card")) {
      const on = Q.sel.col === c.dataset.col && Q.sel.ids.has(c.dataset.solve);
      c.classList.toggle("sel", on);
      c.setAttribute("aria-selected", on ? "true" : "false");
      c.classList.toggle("focus", Q.focus === c.dataset.solve);
    }
    renderSelbar();
  }

  function renderSelbar() {
    const n = Q.sel.ids.size, col = Q.sel.col;
    $("q-selbar").hidden = !n;
    if (!n) return;
    $("q-seltext").textContent = `${n} selected in ${col === "queue" ? "the Queue" : col === "stage" ? "Stage" : "Completed"}:`;
    const show = { top: col !== "completed", up: col === "queue", down: col === "queue", stage: col === "queue",
      rerun: col === "completed", "rerun-stage": col === "completed", none: true };
    document.querySelectorAll("[data-q-act]").forEach(b => { b.hidden = !show[b.dataset.qAct]; });
  }

  /** The selection in display order (or just `sid` when it is not part of it). */
  function moving(col, sid) {
    if (Q.sel.col === col && Q.sel.ids.has(sid)) return idsOf(col).filter(x => Q.sel.ids.has(x));
    return [sid];
  }

  // ---- changes, through window.tres ----
  async function act(f, ok) {
    Q.busy = true;
    try {
      const d = await f();
      note(ok(d));
      clearSelection();
      return d;
    } catch (e) {
      note(String(e.message || e), true);
      return null;
    } finally {
      Q.busy = false;
      Q.pending = null;
      load();
    }
  }

  const moved = d => `${d.change || `moved ${d.moved}`}${d.moved === 0 ? ": nothing moved" : ""}`
    + (Object.values(d.skipped || {}).some(x => x.length) ? ` (skipped: ${Object.entries(d.skipped).filter(([, x]) => x.length)
      .map(([k, x]) => `${x.length} ${k}`).join(", ")})` : "");
  const again = d => `${fmt(d.solves)} solve(s) to run again${(d.refused || {}).not_done && d.refused.not_done.length
    ? ` (${d.refused.not_done.length} still to run)` : ""}`;

  /** Apply a drop: `ids` from column `from` onto `target` (dropTarget's answer). */
  function drop(from, ids, target) {
    if (!target || target.col === "completed") { note("drop on Stage or the Queue", true); return null; }
    const where = target.before.length || target.after.length ? { before: target.before, after: target.after } : { position: "top" };
    if (from === "completed")
      return act(() => tres.queue.rerun(Object.assign({ solves: ids, to: target.col }, target.col === "queue" ? where : {}), { via: "page" }), again);
    if (target.col === "stage") {
      if (from === "stage") return null;
      return act(() => tres.queue.move({ solves: ids, to: "stage" }, { via: "page" }), moved);
    }
    return act(() => tres.queue.move(Object.assign({ solves: ids, to: "queue" }, where), { via: "page" }), moved);
  }

  /** Where a drop at (x, y) lands: the column, and the solves around the insertion point
   *  (before: those after it, nearest first; after: those before it, nearest first). */
  function dropTarget(x, y, dragged = []) {
    for (const col of COLS) {
      const r = colEl(col).getBoundingClientRect();
      if (x < r.left || x > r.right || y < r.top || y > r.bottom) continue;
      if (col === "completed") return { col, before: [], after: [], index: 0 };
      const cards = cardsOf(col).filter(c => !dragged.includes(c.dataset.solve) && !c.classList.contains("running"));
      let index = cards.length;
      for (let i = 0; i < cards.length; i++) {
        const cr = cards[i].getBoundingClientRect();
        if (y < cr.top + cr.height / 2) { index = i; break; }
      }
      const ids = cards.map(c => c.dataset.solve);
      return { col, index, before: ids.slice(index, index + 5), after: ids.slice(Math.max(0, index - 5), index).reverse(), cards };
    }
    return null;
  }

  async function action(name) {
    const ids = idsOf(Q.sel.col).filter(x => Q.sel.ids.has(x));
    if (!ids.length) return;
    if (name === "none") return clearSelection();
    if (name === "top") return act(() => tres.queue.move({ solves: ids, to: "queue", position: "top" }, { via: "page" }), moved);
    if (name === "stage") return act(() => tres.queue.move({ solves: ids, to: "stage" }, { via: "page" }), moved);
    if (name === "rerun" || name === "rerun-stage")
      return act(() => tres.queue.rerun({ solves: ids, to: name === "rerun" ? "queue" : "stage", position: "top" }, { via: "page" }), again);
    const order = cardsOf("queue").filter(c => !c.classList.contains("running")).map(c => c.dataset.solve);
    if (name === "up") {
      const i = order.indexOf(ids[0]);
      const prev = order.slice(0, i).filter(x => !Q.sel.ids.has(x)).reverse();
      const where = prev.length ? { before: prev.slice(0, 5) } : { position: "top" };
      return act(() => tres.queue.move(Object.assign({ solves: ids, to: "queue" }, where), { via: "page" }), moved);
    }
    if (name === "down") {
      const j = order.indexOf(ids[ids.length - 1]);
      const next = order.slice(j + 1).filter(x => !Q.sel.ids.has(x));
      if (!next.length) return null;
      return act(() => tres.queue.move({ solves: ids, to: "queue", after: next.slice(0, 5) }, { via: "page" }), moved);
    }
    return null;
  }

  // ---- dragging: pointer events (mouse, pen, touch) on window, hit-tested by rectangles ----
  function onPointerDown(ev) {
    const card = ev.target.closest && ev.target.closest(".q-card");
    if (!card || ev.button !== 0 || Q.busy) return;
    Q.armed = { x: ev.clientX, y: ev.clientY, sid: card.dataset.solve, col: card.dataset.col, id: ev.pointerId,
      running: card.classList.contains("running"), mods: { add: ev.ctrlKey || ev.metaKey, range: ev.shiftKey } };
    try { card.setPointerCapture(ev.pointerId); } catch (e) { /* synthetic pointers may not be capturable */ }
    window.addEventListener("pointermove", onPointerMove);
    window.addEventListener("pointerup", onPointerUp);
    window.addEventListener("pointercancel", cancelDrag);
    ev.preventDefault();
  }

  function startDrag(a) {
    const ids = moving(a.col, a.sid);
    const c = cardEl(a.sid);
    const ghost = el("div", ids.length > 1 ? `${ids.length} solves` : c ? c.firstChild.textContent : a.sid, "q-ghost");
    document.body.append(ghost);
    document.body.classList.add("q-dragging");
    Q.drag = { col: a.col, ids, ghost, target: null };
    for (const col of COLS) colEl(col).classList.toggle("drop-no", col === "completed" || (a.col === "stage" && col === "stage"));
  }

  function paintTarget(t) {
    document.querySelectorAll(".q-card.drop-before").forEach(c => c.classList.remove("drop-before"));
    document.querySelectorAll(".q-list.drop-end").forEach(c => c.classList.remove("drop-end"));
    document.querySelectorAll(".q-col.drop-on").forEach(c => c.classList.remove("drop-on"));
    if (!t || t.col === "completed") return;
    colEl(t.col).classList.add("drop-on");
    if (t.col === "queue" && t.cards) {
      if (t.index < t.cards.length) t.cards[t.index].classList.add("drop-before"); else listEl(t.col).classList.add("drop-end");
    }
  }

  function onPointerMove(ev) {
    const a = Q.armed;
    if (!a) return;
    if (!Q.drag) {
      if (Math.hypot(ev.clientX - a.x, ev.clientY - a.y) < 5 || a.running) return;
      startDrag(a);
    }
    Q.drag.ghost.style.transform = `translate(${ev.clientX + 12}px, ${ev.clientY + 8}px)`;
    Q.drag.target = dropTarget(ev.clientX, ev.clientY, Q.drag.ids);
    paintTarget(Q.drag.target);
    if (Q.drag.target && Q.drag.target.col !== "completed") {        // scroll a list when near its edges
      const list = listEl(Q.drag.target.col), r = list.getBoundingClientRect();
      if (ev.clientY < r.top + 30) list.scrollTop -= 12;
      else if (ev.clientY > r.bottom - 30) list.scrollTop += 12;
    }
  }

  function endDrag() {
    window.removeEventListener("pointermove", onPointerMove);
    window.removeEventListener("pointerup", onPointerUp);
    window.removeEventListener("pointercancel", cancelDrag);
    if (Q.drag) Q.drag.ghost.remove();
    document.body.classList.remove("q-dragging");
    paintTarget(null);
    COLS.forEach(col => colEl(col).classList.remove("drop-no"));
  }

  function onPointerUp(ev) {
    const a = Q.armed, d = Q.drag;
    endDrag();
    Q.armed = null;
    Q.drag = null;
    if (!a) return;
    if (!d) {                                    // a click: select
      select(a.col, a.sid, a.mods);
      flushPending();
      return;
    }
    const t = dropTarget(ev.clientX, ev.clientY, d.ids);
    if (!drop(d.col, d.ids, t)) flushPending();
  }

  function cancelDrag() {
    endDrag();
    Q.armed = null;
    Q.drag = null;
    flushPending();
  }

  // ---- the keyboard: arrows move the focus, Space selects, Escape clears or cancels ----
  function onKey(ev) {
    const col = ev.currentTarget.id.replace("q-list-", "");
    const ids = idsOf(col);
    if (!ids.length) return;
    let i = ids.indexOf(Q.focus);
    if (ev.key === "ArrowDown" || ev.key === "ArrowUp") {
      i = i < 0 ? 0 : Math.max(0, Math.min(ids.length - 1, i + (ev.key === "ArrowDown" ? 1 : -1)));
      Q.focus = ids[i];
      if (ev.shiftKey) select(col, ids[i], { range: true }); else paintSelection();
      const c = cardEl(ids[i]);
      if (c && c.scrollIntoView) c.scrollIntoView({ block: "nearest" });
      ev.preventDefault();
    } else if (ev.key === " " && Q.focus && ids.includes(Q.focus)) {
      select(col, Q.focus, { add: true });
      ev.preventDefault();
    } else if (ev.key === "Escape") {
      clearSelection();
    }
  }

  function start() {
    if (!$("q-pool")) return;
    for (const col of COLS) {
      listEl(col).addEventListener("pointerdown", onPointerDown);
      listEl(col).addEventListener("keydown", onKey);
    }
    document.querySelectorAll("[data-q-act]").forEach(b => b.addEventListener("click", () => action(b.dataset.qAct)));
    window.addEventListener("keydown", ev => { if (ev.key === "Escape" && Q.drag) cancelDrag(); });
    let t = null;
    $("q-filter").addEventListener("input", () => {
      clearTimeout(t);
      t = setTimeout(() => { Q.filter = $("q-filter").value.trim(); Q.offsets = { stage: 0, queue: 0, completed: 0 }; clearSelection(); load(); }, 250);
    });
    $("q-resume").addEventListener("click", () => act(() => tres.queue.order({ op: "unpause" }, { via: "page" }),
      d => `order version ${d.version}: ${d.change}`));
    tres.on("overview", o => {
      $("q-nopool").hidden = !!o;
      $("q-pool").hidden = !o;
      if (o && Q.shown) load();
    });
    tres.on("pool", blank);
    tresShell.onShow("queue", () => { Q.shown = true; load(); });
    if (tresShell.active() === "queue") Q.shown = true;      // opened on the Queue (#tab=queue): load with the first overview
    for (const tab of ["home", "build", "results", "graph"]) tresShell.onShow(tab, () => { Q.shown = false; });
  }

  return { Q, start, load, render, dropTarget, drop, cardEl, act, select, action, clearSelection };
})();
window.tresQueue = tresQueue;
window.addEventListener("load", () => tresQueue.start());
