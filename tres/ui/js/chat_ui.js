"use strict";
// The chat: docked along the bottom of the graph (drag its top edge to resize it, ▾ to fold it;
// both are remembered), with the messages (model text rendered as safe Markdown: built from DOM
// nodes with textContent, never as HTML), tool calls as compact chips that open to show their
// arguments and results, and the controls (model, tour, export, new chat, stop). It shows only
// when tresAgent.boot() finds the helper; the node details keep the side panel.

const chatUI = (() => {
  const $ = id => document.getElementById(id);
  const chat = $("chat"), log = $("chat-log"), form = $("chat-form"), grip = $("chat-resize"), fold = $("chat-collapse"),
    input = $("chat-input"), sendBtn = $("chat-send"), stopBtn = $("chat-stop"), modelSel = $("chat-model"),
    notice = $("chat-notice"), setupBox = $("chat-setup"), apiBtn = $("chat-api");
  let streamEl = null, streamText = "";
  const chips = new Map();                          // tool_call_id -> chip element

  // ------------------------------------------------------------------------------------------ //
  // the dock: fold, resize (both remembered in localStorage)
  // ------------------------------------------------------------------------------------------ //
  const MIN_H = 140, HEIGHT_KEY = "tres-chat-height", FOLD_KEY = "tres-chat-folded";
  const remember = (k, v) => { try { localStorage.setItem(k, String(v)); } catch (e) { /* ignore */ } };
  const recall = k => { try { return localStorage.getItem(k); } catch (e) { return null; } };
  const maxHeight = () => Math.max(MIN_H, Math.round(chat.parentElement.getBoundingClientRect().height * 0.8));

  function setHeight(h, save = true) {
    const v = Math.round(Math.min(maxHeight(), Math.max(MIN_H, h)));
    chat.style.height = `${v}px`;
    if (save) remember(HEIGHT_KEY, v);
    return v;
  }

  function setFolded(folded, save = true) {
    chat.classList.toggle("collapsed", folded);
    fold.setAttribute("aria-expanded", String(!folded));
    fold.title = folded ? "Expand the chat" : "Collapse the chat";
    if (save) remember(FOLD_KEY, folded ? "1" : "0");
  }

  /** Show the chat ready to type in (unfolded, scrolled to the end). */
  function open() {
    setFolded(false);
    input.focus();
    log.scrollTop = log.scrollHeight;
  }

  fold.addEventListener("click", () => setFolded(!chat.classList.contains("collapsed")));
  grip.addEventListener("pointerdown", ev => {
    ev.preventDefault();
    grip.setPointerCapture(ev.pointerId);
    const y0 = ev.clientY, h0 = chat.getBoundingClientRect().height;
    const move = e => setHeight(h0 + (y0 - e.clientY), false);
    const up = e => {
      grip.removeEventListener("pointermove", move);
      grip.removeEventListener("pointerup", up);
      remember(HEIGHT_KEY, Math.round(chat.getBoundingClientRect().height));
    };
    grip.addEventListener("pointermove", move);
    grip.addEventListener("pointerup", up);
  });
  grip.addEventListener("keydown", ev => {
    const step = ev.shiftKey ? 80 : 20;
    if (ev.key === "ArrowUp") { ev.preventDefault(); setHeight(chat.getBoundingClientRect().height + step); }
    if (ev.key === "ArrowDown") { ev.preventDefault(); setHeight(chat.getBoundingClientRect().height - step); }
  });

  // ------------------------------------------------------------------------------------------ //
  // safe Markdown
  // ------------------------------------------------------------------------------------------ //
  /** A node id in reply text (exact id, or the unique label of a solver state / feature). */
  function nodeIdOf(text) {
    const t = text.trim();
    if (byId.has(t)) return t;
    const m = nodes.filter(n => n.label === t);
    return m.length === 1 ? m[0].id : null;
  }

  function chatNodeLink(id) {
    const n = byId.get(id);
    return el("button", { class: "link node-ref", type: "button", title: `${describeType(n)}: show it`,
      onclick: () => setFocus(id, { center: true, via: "chat" }) }, symbol(n), n.label);
  }

  /** Plain text with node ids (state:X, feat:X, rel:X, or option names with an underscore) as links. */
  function linkIds(text) {
    const out = [];
    const re = /(?:state|feat|rel):[A-Za-z0-9_]+|\b[A-Za-z][A-Za-z0-9]*(?:_[A-Za-z0-9]+)+\b/g;
    let last = 0, m;
    while ((m = re.exec(text))) {
      if (!byId.has(m[0])) continue;
      if (m.index > last) out.push(text.slice(last, m.index));
      out.push(chatNodeLink(m[0]));
      last = m.index + m[0].length;
    }
    if (last < text.length) out.push(text.slice(last));
    return out;
  }

  function inline(text) {
    const out = [];
    // _italic_ only at word edges, so option names (hessian_model) keep their underscores
    const re = /(`[^`\n]+`)|(\*\*[^*\n]+\*\*)|(\*[^*\n]+\*|(?<![A-Za-z0-9])_[^_\n]+_(?![A-Za-z0-9]))|(\[[^\]\n]+\]\([^)\s]+\))/g;
    let last = 0, m;
    while ((m = re.exec(text))) {
      if (m.index > last) out.push(...linkIds(text.slice(last, m.index)));
      const s = m[0];
      if (m[1]) {
        const code = s.slice(1, -1), nid = nodeIdOf(code);
        out.push(nid ? chatNodeLink(nid) : el("code", null, code));
      } else if (m[2]) out.push(el("strong", null, inline(s.slice(2, -2))));
      else if (m[3]) out.push(el("em", null, inline(s.slice(1, -1))));
      else {
        const label = s.slice(1, s.indexOf("](")), href = s.slice(s.indexOf("](") + 2, -1);
        out.push(/^https?:\/\//i.test(href) ? el("a", { href, target: "_blank", rel: "noopener noreferrer" }, label) : s);
      }
      last = m.index + s.length;
    }
    if (last < text.length) out.push(...linkIds(text.slice(last)));
    return out;
  }

  function renderMarkdown(text) {
    const frag = document.createDocumentFragment();
    const lines = String(text || "").replace(/\r\n?/g, "\n").split("\n");
    let para = [], list = null;
    const flushPara = () => { if (para.length) { frag.append(el("p", null, inline(para.join(" ")))); para = []; } };
    const flushList = () => { if (list) { frag.append(list); list = null; } };
    for (let i = 0; i < lines.length; i++) {
      const line = lines[i];
      if (/^\s*```/.test(line)) {                   // fenced code
        flushPara(); flushList();
        const body = [];
        for (i++; i < lines.length && !/^\s*```/.test(lines[i]); i++) body.push(lines[i]);
        frag.append(el("pre", null, el("code", null, body.join("\n"))));
        continue;
      }
      let m;
      if ((m = line.match(/^\s*(#{1,4})\s+(.*)$/))) { flushPara(); flushList(); frag.append(el("h4", null, inline(m[2]))); continue; }
      if ((m = line.match(/^\s*([-*•]|\d+[.)])\s+(.*)$/))) {
        flushPara();
        const tag = /\d/.test(m[1]) ? "ol" : "ul";
        if (!list || list.tagName.toLowerCase() !== tag) { flushList(); list = el(tag); }
        list.append(el("li", null, inline(m[2])));
        continue;
      }
      if (!line.trim()) { flushPara(); flushList(); continue; }
      if (list && /^\s{2,}\S/.test(line)) { list.lastChild.append(" ", ...inline(line.trim())); continue; }
      flushList();
      para.push(line.trim());
    }
    flushPara(); flushList();
    return frag;
  }

  // ------------------------------------------------------------------------------------------ //
  // messages
  // ------------------------------------------------------------------------------------------ //
  const label = id => (typeof id === "string" && byId.get(id) ? byId.get(id).label : String(id ?? ""));
  const names = (list, k = 5) => {
    if (!Array.isArray(list)) return String(list ?? "");    // a malformed call: shown as given
    const l = list.map(label);
    return l.length > k ? `${l.slice(0, k).join(", ")} +${l.length - k}` : l.join(", ");
  };

  /** One line saying what a tool call did. */
  function toolSummary(name, a) {
    a = a && typeof a === "object" ? a : {};
    switch (name) {
      case "find_nodes": return `searched for “${a.query}”`;
      case "get_node": return `read ${label(a.id)}`;
      case "get_neighbours": return `looked at the neighbours of ${label(a.id)}`;
      case "get_path": return `traced ${label(a.from)} → ${label(a.to)}`;
      case "get_view": return "checked the view";
      case "get_selection": return "checked your selection";
      case "highlight": return `highlighted ${names(a.ids)}`;
      case "focus": return `focused ${label(a.id)}`;
      case "clear": return "cleared the highlight";
      case "fit": return a.ids && a.ids.length ? `zoomed to ${names(a.ids)}` : "fitted the view";
      case "arrange": return `arranged ${names(a.ids, 3)} as a ${a.as || "column"}`;
      case "move": return a.next_to ? `moved ${label(a.id)} next to ${label(a.next_to)}` : `moved ${label(a.id)}`;
      case "annotate": return `noted ${label(a.id)}`;
      case "unannotate": return a.id ? `removed the note on ${label(a.id)}` : "removed the notes";
      case "narrate": return a.text ? "added a caption" : "removed the caption";
      case "set_filters": return `changed filters: ${Object.keys(a || {}).join(", ")}`;
      case "set_layout": return `switched the layout to ${a.layout}`;
      case "reset_view": return "reset the view";
      case "uno_ls": return `listed UNO ${a.path || "/"}`;
      case "uno_read": return `read UNO ${a.path}${a.from ? `:${a.from}${a.to ? `-${a.to}` : ""}` : ""}`;
      case "uno_grep": return `searched UNO for /${a.pattern}/${a.path ? ` in ${a.path}` : ""}`;
      default: return name;
    }
  }

  function parseArgs(text) { try { return JSON.parse(text || "{}"); } catch (e) { return null; } }
  function pretty(text) { try { return JSON.stringify(JSON.parse(text), null, 1); } catch (e) { return String(text); } }

  function addChip(tc, parent) {
    const args = parseArgs(tc.function.arguments);
    const chip = el("details", { class: "tool running" },
      el("summary", null, el("span", { class: "tool-name" }, tc.function.name), " ", toolSummary(tc.function.name, args)),
      el("div", { class: "tool-body" }, el("div", { class: "muted" }, "arguments"), el("pre", null, pretty(tc.function.arguments))));
    chips.set(tc.id, chip);
    (parent || log).append(chip);
    scroll();
    return chip;
  }

  function finishChip(tc, tm) {
    const chip = chips.get(tc.id) || addChip(tc);
    chip.classList.remove("running");
    chip.classList.toggle("error", !!tm.is_error);
    const body = chip.querySelector(".tool-body");
    body.append(el("div", { class: "muted" }, tm.is_error ? "error" : "result"), el("pre", null, pretty(tm.content)));
    if (tm.is_error) {
      const e = parseArgs(tm.content);
      chip.querySelector("summary").append(el("span", { class: "tool-err" }, ` — ${(e && e.error) || "error"}`));
    }
  }

  function bubble(cls, ...children) {
    const b = el("div", { class: `msg ${cls}` }, ...children);
    log.append(b);
    scroll();
    return b;
  }

  function scroll() { log.scrollTop = log.scrollHeight; }

  function renderHistory() {
    setChildren(log);
    chips.clear();
    const results = new Map(tresAgent.history.filter(m => m.role === "tool").map(m => [m.tool_call_id, m]));
    for (const m of tresAgent.history) {
      if (m.role === "user") bubble("user", m.display || m.content);
      else if (m.role === "assistant") {
        if (m.content) bubble("assistant", renderMarkdown(m.content));
        for (const tc of m.tool_calls || []) {
          addChip(tc);
          if (results.has(tc.id)) finishChip(tc, results.get(tc.id));
        }
      } else if (m.role === "note") bubble(m.error ? "note error" : m.kind ? `note ${m.kind}` : "note", m.content);
    }
  }

  // ------------------------------------------------------------------------------------------ //
  // agent events
  // ------------------------------------------------------------------------------------------ //
  const ui = {
    onEnabled(health) {
      chat.hidden = false;
      const h = Number(recall(HEIGHT_KEY));
      if (h) setHeight(h, false);
      setFolded(recall(FOLD_KEY) === "1", false);
      const off = !!(health.llm && health.llm.disabled);
      apiBtn.hidden = off;
      if (off) {
        notice.hidden = false;
        setChildren(notice, "The model API is off: the helper was started with ", el("code", null, "--no-llm"), ".");
      }
      renderHistory();
      syncControls();
      renderPanel();                                 // adds "Ask about this" to the node panel
    },
    onReady() { if (tresAgent.adapter) { notice.hidden = true; showSetup(false); } syncControls(); },
    onSetup(cfg) { showSetup(true); setupStep1(cfg); },
    onSetupDone() { showSetup(false); input.focus(); },
    onModels(models, current) {
      setChildren(modelSel, models.map(m => el("option", { value: m }, m)));
      modelSel.value = current || "";
      modelSel.hidden = !models.length;
    },
    onUser(text) { bubble("user", text); },
    onAssistantStart() { streamText = ""; streamEl = bubble("assistant streaming"); },
    onDelta(t) {
      streamText += t;
      if (streamEl) { streamEl.textContent = streamText; scroll(); }
    },
    onAssistant(msg) {
      if (streamEl) {
        if (msg.content) { setChildren(streamEl, renderMarkdown(msg.content)); streamEl.classList.remove("streaming"); }
        else streamEl.remove();
        streamEl = null;
      }
      for (const tc of msg.tool_calls || []) addChip(tc);
    },
    onToolStart() {},
    onToolDone(tc, tm) { finishChip(tc, tm); },
    onNote(text, error, kind) {
      if (streamEl && !streamText) { streamEl.remove(); }
      else if (streamEl) streamEl.classList.remove("streaming");
      streamEl = null;
      bubble(error ? "note error" : kind ? `note ${kind}` : "note", text);
    },
    onBusy() { syncControls(); },
    onReset() { renderHistory(); syncControls(); },
    onTour(t) {
      tourBar.hidden = !t.steps.length;
      const next = t.steps[t.i];
      setChildren($("chat-tour-text"), `Tour: step ${t.i} of ${t.steps.length}`,
        next ? el("span", { class: "muted" }, ` · next: ${toolSummary(next.name, parseArgs(next.arguments))}`) : " · done");
      $("chat-tour-next").disabled = !next || t.running;
    },
  };

  function syncControls() {
    const busy = tresAgent.busy;
    sendBtn.disabled = busy || !tresAgent.adapter;
    stopBtn.hidden = !busy;
    sendBtn.hidden = busy;
    input.disabled = !tresAgent.adapter;
  }

  form.addEventListener("submit", ev => {
    ev.preventDefault();
    const text = input.value.trim();
    if (!text || tresAgent.busy) return;
    input.value = "";
    tresAgent.send(text);
  });
  input.addEventListener("keydown", ev => {
    if (ev.key === "Enter" && !ev.shiftKey && !ev.isComposing) { ev.preventDefault(); form.requestSubmit(); }
  });
  stopBtn.addEventListener("click", () => tresAgent.stop());

  // ------------------------------------------------------------------------------------------ //
  // model API setup: 1. the address (a saved one, or a new one), 2. the key (to the helper's memory)
  // ------------------------------------------------------------------------------------------ //
  function showSetup(on) {
    chat.classList.toggle("setup", on);
    setupBox.hidden = !on;
    if (on) setFolded(false, false);
  }

  function setupStep1(cfg, error) {
    const urls = cfg.saved || [], pickName = "api-url";
    const current = cfg.base || urls[0] || "";
    const newRadio = el("input", { type: "radio", name: pickName, value: "", checked: urls.length ? null : "" });
    const newInput = el("input", { type: "url", class: "setup-url", placeholder: "https://host/path/v1",
      "aria-label": "New API address", spellcheck: "false" });
    newInput.addEventListener("focus", () => { newRadio.checked = true; });
    const err = el("div", { class: "setup-error", role: "alert" }, error || "");
    const go = el("button", { type: "button", class: "primary" }, "Continue");
    go.addEventListener("click", async () => {
      const pick = setupBox.querySelector(`input[name="${pickName}"]:checked`);
      const url = !pick || !pick.value ? newInput.value.trim() : pick.value;
      if (!url) { err.textContent = "Choose an address or enter one."; return; }
      go.disabled = true;
      err.textContent = "Checking the address…";
      try { setupStep2(await tresAgent.configureApi({ base_url: url })); }
      catch (e) { err.textContent = e.message; go.disabled = false; }
    });
    newInput.addEventListener("keydown", ev => { if (ev.key === "Enter") go.click(); });
    const cancel = cfg.configured ? el("button", { type: "button" }, "Cancel") : null;
    if (cancel) cancel.addEventListener("click", () => showSetup(false));
    setChildren(setupBox,
      el("h4", null, "Connect a model API"),
      el("p", { class: "muted" }, "An OpenAI-compatible API, e.g. your lab's: the address is the part before ",
        el("code", null, "/chat/completions"), ". The address you pick is saved in ",
        el("code", null, "tres/ui/settings.local.json"), ", which git ignores."),
      el("div", { class: "setup-opts", role: "radiogroup", "aria-label": "API address" },
        urls.map(u => el("label", { class: "setup-opt" },
          el("input", { type: "radio", name: pickName, value: u, checked: u === current ? "" : null }),
          el("code", null, u), u === cfg.base ? el("span", { class: "muted" }, " (in use)") : null)),
        el("label", { class: "setup-opt" }, newRadio, urls.length ? "Another address: " : "Address: ", newInput)),
      err, el("div", { class: "setup-actions" }, cancel, go));
    (urls.length ? go : newInput).focus();
  }

  function setupStep2(cfg, error) {
    let host = cfg.base;
    try { host = new URL(cfg.base).host; } catch (e) { /* keep the address */ }
    const key = el("input", { type: "password", class: "setup-key", autocomplete: "off", spellcheck: "false",
      "aria-label": `Your key for ${host}`, placeholder: cfg.has_key ? "a key is set: type a new one to replace it" : "your ID or API key" });
    const show = el("input", { type: "checkbox" });
    show.addEventListener("change", () => { key.type = show.checked ? "text" : "password"; });
    const err = el("div", { class: "setup-error", role: "alert" }, error || "");
    const connect = el("button", { type: "button", class: "primary" }, "Connect");
    const back = el("button", { type: "button" }, "Back");
    const keep = cfg.has_key ? el("button", { type: "button" }, cfg.key_from_env ? "Keep the key from TRES_LLM_KEY" : "Keep the current key") : null;
    const done = async btn => {
      btn.disabled = true;
      err.textContent = "Connecting…";
      try { await tresAgent.finishSetup(); }
      catch (e) { err.textContent = e.message; btn.disabled = false; }
    };
    connect.addEventListener("click", async () => {
      const v = key.value;
      if (!v.trim()) { err.textContent = "Enter your key."; key.focus(); return; }
      connect.disabled = true;
      try { await tresAgent.configureApi({ key: v }); }
      catch (e) { err.textContent = e.message; connect.disabled = false; return; }
      finally { key.value = ""; }                    // the page keeps no copy
      await done(connect);
    });
    key.addEventListener("keydown", ev => { if (ev.key === "Enter") connect.click(); });
    back.addEventListener("click", async () => setupStep1(await tresAgent.getApiConfig()));
    if (keep) keep.addEventListener("click", () => done(keep));
    setChildren(setupBox,
      el("h4", null, `Your key for ${host}`),
      el("p", { class: "muted" }, "Your ID or API key. The local helper keeps it in memory until it stops; it is never ",
        "saved in the page, in a file or in the chat. A wrong key shows up as an error on your first question."),
      el("div", { class: "setup-keyrow" }, key, el("label", null, show, " show")),
      err, el("div", { class: "setup-actions" }, back, keep, connect));
    key.focus();
  }

  apiBtn.addEventListener("click", async () => {
    try { const c = await tresAgent.getApiConfig(); showSetup(true); setupStep1(c); }
    catch (e) { ui.onNote(`Could not read the model API settings: ${e.message}`, true); }
  });

  // ------------------------------------------------------------------------------------------ //
  // ask about a node, export, tour
  // ------------------------------------------------------------------------------------------ //
  /** "Ask about this": open the chat with a question about the node, ready to send. */
  function ask(n) {
    open();
    input.value = `Explain ${n.label} (\`${n.id}\`): what it does, when UNO reads it, and why.`;
    input.focus();
    input.setSelectionRange(input.value.length, input.value.length);
  }

  $("chat-export").addEventListener("click", () => {
    const blob = new Blob([JSON.stringify(tresAgent.transcript(), null, 1)], { type: "application/json" });
    const a = el("a", { href: URL.createObjectURL(blob), download: `tres-graph-chat-${new Date().toISOString().slice(0, 19).replace(/[:T]/g, "-")}.json` });
    document.body.append(a);
    a.click();
    a.remove();
    setTimeout(() => URL.revokeObjectURL(a.href), 1000);
  });

  const tourBar = $("chat-tour"), tourFile = $("chat-tour-file");
  $("chat-tour-open").addEventListener("click", () => tourFile.click());
  tourFile.addEventListener("change", async () => {
    const f = tourFile.files && tourFile.files[0];
    tourFile.value = "";
    if (!f) return;
    let tr;
    try { tr = JSON.parse(await f.text()); } catch (e) { ui.onNote(`Not a transcript: ${e.message}`, true); return; }
    const n = await tresAgent.startTour(tr);
    if (!n) ui.onNote("That transcript has no graph actions to replay.", true);
  });
  $("chat-tour-next").addEventListener("click", () => tresAgent.tourNext());
  $("chat-tour-end").addEventListener("click", () => tresAgent.endTour());
  $("chat-new").addEventListener("click", () => tresAgent.newChat());
  modelSel.addEventListener("change", () => tresAgent.setModel(modelSel.value));

  tresAgent.ui = ui;
  return { open, setFolded, setHeight, renderMarkdown, renderHistory, toolSummary, ask, ui };
})();
window.chatUI = chatUI;
