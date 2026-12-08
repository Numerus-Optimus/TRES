"use strict";
// The TRES front end's tabs: Mission Control (home), then, after the current pool's drop-down
// (js/pools.js), UNO options (the graph), Build, Queue and Results.
// show() brings a tab to the front; a switch after start-up is logged (by the user, or by the
// agent when its graph actions bring the graph tab forward), so the agent sees it and a user
// switch stops the agent's animations. start() opens the tab the URL names: #tab=…, else the
// graph when the URL holds graph parameters (#focus=, #sel=, …), else Mission Control; Build,
// Queue and Results write #tab=<id> so a link or a reload opens them again. The chat
// (chat_ui.js) sits below every tab and stays put.

const tresShell = (() => {
  const TABS = [{ id: "home", label: "Mission Control" }, { id: "graph", label: "UNO options" }, { id: "build", label: "Build" },
    { id: "queue", label: "Queue" }, { id: "results", label: "Results" }];            // in the bar's order
  const GRAPH_PARAMS = ["focus", "sel", "mode", "hide", "layout"];
  const shown = new Map();                          // tab id -> [listeners, called when it is shown]
  const subs = new Map();                           // tab id -> the label of its open sub-tab
  let current = null;

  const label = id => (TABS.find(t => t.id === id) || { label: id }).label;
  const active = () => current;

  /** A tab with sub-tabs: f() is the label of the one that is open. */
  function sub(id, f) { subs.set(id, f); }

  /** Where the user is, in words ("Build, sub-tab Configurations"); of another tab, when one is given. */
  function where(id = current) {
    const s = subs.has(id) ? subs.get(id)() : "";
    return label(id) + (s ? `, sub-tab ${s}` : "");
  }

  /** Call f each time the tab id is brought to the front. */
  function onShow(id, f) { (shown.get(id) || shown.set(id, []).get(id)).push(f); }

  /** Bring a tab to the front. via: click, keyboard, card, agent, start. */
  function show(id, { via = "click" } = {}) {
    if (!TABS.some(t => t.id === id) || id === current) return;
    const first = current === null;
    current = id;
    for (const b of document.querySelectorAll("#app-tabs button[data-tab]")) {
      const on = b.dataset.tab === id;
      b.setAttribute("aria-selected", String(on));
      b.tabIndex = on ? 0 : -1;
    }
    for (const v of document.querySelectorAll("[data-tab-view]")) v.hidden = v.dataset.tabView !== id;
    if (!first) logEvent("tab", { value: id, label: label(id), via });
    if (id !== "graph") {                           // the graph writes its own URL; home is the default
      try { history.replaceState(null, "", location.pathname + location.search + (id === "home" ? "" : `#tab=${id}`)); }
      catch (e) { /* file:// */ }
    }
    for (const f of shown.get(id) || []) f({ first });
  }

  /** Open the tab the URL names. */
  function start() {
    const h = new URLSearchParams(location.hash.slice(1));
    const want = h.get("tab");
    show(TABS.some(t => t.id === want) ? want : GRAPH_PARAMS.some(k => h.has(k)) ? "graph" : "home", { via: "start" });
  }

  const tabs = document.getElementById("app-tabs");
  tabs.addEventListener("click", ev => {
    const b = ev.target.closest("button[data-tab]");
    if (b) show(b.dataset.tab, { via: "click" });
  });
  tabs.addEventListener("keydown", ev => {               // ← / → move between tabs
    if ((ev.key !== "ArrowLeft" && ev.key !== "ArrowRight") || !ev.target.closest("button[data-tab]")) return;   // (the pool's drop-down is in the bar too)
    const i = TABS.findIndex(t => t.id === current), j = (i + (ev.key === "ArrowRight" ? 1 : -1) + TABS.length) % TABS.length;
    show(TABS[j].id, { via: "keyboard" });
    tabs.querySelector(`button[data-tab="${TABS[j].id}"]`).focus();
  });
  for (const b of document.querySelectorAll("[data-goto]")) b.addEventListener("click", () => show(b.dataset.goto, { via: "card" }));

  return { TABS, show, start, active, label, onShow, sub, where };
})();
window.tresShell = tresShell;
