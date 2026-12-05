// Shared by the check pages: loads the graph page in a same-origin iframe, collects checks and
// posts them to the test runner (python -m tres.ui.tests.run). Never calls a real model.
"use strict";
const T = {
  results: [],
  page: location.pathname.split("/").pop().replace(/\.html$/, ""),
  token: new URLSearchParams(location.search).get("token") || "",
  w: null, d: null,
  sleep: ms => new Promise(r => setTimeout(r, ms)),

  /** Record one check; detail is shown only when it fails. */
  check(name, ok, detail) {
    let text = "";
    if (!ok) { try { text = typeof detail === "string" ? detail : JSON.stringify(detail); } catch (e) { text = String(detail); } }
    this.results.push([name, !!ok, (text || "").slice(0, 500)]);
    return !!ok;
  },

  /** Load (or reload) the front end; resolves once it has drawn. hash is e.g. "#focus=x"; the
   *  default opens the graph tab, "" opens the page as a user would (Mission Control). */
  async load(hash = "#tab=graph", { width = 1400, height = 900, query = "" } = {}) {
    let f = document.getElementById("graph-frame");
    if (f) f.remove();
    f = document.createElement("iframe");
    f.id = "graph-frame";
    f.width = width; f.height = height;
    f.style.cssText = "position:absolute;left:0;top:0;border:0";
    const q = new URLSearchParams(query);
    if (this.token) q.set("token", this.token);
    const qs = q.toString();
    f.src = "/" + (qs ? `?${qs}` : "") + hash;
    const loaded = new Promise(r => f.addEventListener("load", r, { once: true }));
    document.body.append(f);
    await loaded;
    this.w = f.contentWindow; this.d = this.w.document;
    this.errors = [];
    this.w.addEventListener("error", ev => this.errors.push(String(ev.message)));
    await this.sleep(300);
    return this.w;
  },

  // --- page helpers -------------------------------------------------------------------------
  nodes() { return [...this.d.querySelectorAll("g.node")]; },
  datum(id) { return this.nodes().map(g => g.__data__).find(n => n.id === id); },
  nodeEl(id) { return this.nodes().find(g => g.__data__ && g.__data__.id === id); },
  click(elOrId) {
    const el = typeof elOrId === "string" ? this.nodeEl(elOrId) : elOrId;
    if (!el) throw new Error(`no element ${elOrId}`);
    el.dispatchEvent(new this.w.MouseEvent("click", { bubbles: true }));
  },
  toggle(id) { this.d.getElementById(id).click(); },
  setLayout(v) { const s = this.d.getElementById("layout-mode"); s.value = v; s.dispatchEvent(new this.w.Event("change")); },
  escape() { this.d.dispatchEvent(new this.w.KeyboardEvent("keydown", { key: "Escape", bubbles: true })); },
  h2() { const h = this.d.querySelector("#panel h2"); return h ? h.textContent : null; },

  async report(error) {
    await fetch(`/_tests/report?page=${encodeURIComponent(this.page)}`, {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ checks: this.results, error: error || null }),
    });
  },
  async main(fn) {
    let error = null;
    try { await fn(this); } catch (e) { error = String((e && e.stack) || e); }
    document.getElementById("out").textContent = error ? `ERROR ${error}` : "done";
    await this.report(error);
  },
};
