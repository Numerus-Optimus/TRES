"use strict";
// The event log: what the user (and the agent) did to the graph, in order. Inlined into the page
// before the graph script, which calls logEvent(); the agent reads it through eventsSince().
// No model is called per event: the agent sees a short summary with the user's next message.

const eventLog = { items: [], seq: 0, listeners: [], max: 500 };
let currentActor = "user";

/** Record an event; user events also notify onUserAction listeners. The actor is the current one
 *  (asAgent), or opts.actor: commands that await the server (window.tres) say who asked, since
 *  asAgent only covers synchronous code. */
function logEvent(type, data = {}, opts = {}) {
  const e = Object.assign({ seq: ++eventLog.seq, t: Date.now(), actor: opts.actor || currentActor, type }, data);
  eventLog.items.push(e);
  if (eventLog.items.length > eventLog.max) eventLog.items.shift();
  if (e.actor === "user") for (const f of eventLog.listeners) f(e);
  return e;
}

/** Run fn with the agent as the actor. Only the synchronous part counts: agent commands make
 *  their state changes (and log them) before their first await. */
function asAgent(fn) {
  const prev = currentActor;
  currentActor = "agent";
  try { return fn(); } finally { currentActor = prev; }
}

function onUserAction(f) { eventLog.listeners.push(f); }

/** Events after seq: by default the user's, consecutive repeats collapsed, the last `limit`. */
function eventsSince(seq, { actor = "user", limit = 20 } = {}) {
  const out = [];
  for (const e of eventLog.items) {
    if (e.seq <= seq || (actor && e.actor !== actor)) continue;
    const prev = out[out.length - 1];
    if (prev && prev.type === e.type && prev.id === e.id && prev.key === e.key && prev.via === e.via) {
      out[out.length - 1] = e;                          // keep the latest of a run of repeats
      continue;
    }
    out.push(e);
  }
  return out.slice(-limit);
}

/** Describers for event types defined elsewhere (window.tres's commands, the tabs): type -> f(e). */
const eventDescribers = new Map();
function registerEventDescriber(type, f) { eventDescribers.set(type, f); }

/** One line of plain text per event, for the agent's context block. */
function describeEvent(e) {
  if (eventDescribers.has(e.type)) {
    try { return eventDescribers.get(e.type)(e); } catch (err) { /* fall through to the default */ }
  }
  const name = id => (id && typeof byId !== "undefined" && byId.get(id) ? byId.get(id).label : id);
  switch (e.type) {
    case "focus": return `${{ click: "clicked", panel: "followed a panel link to", search: "searched for",
      keyboard: "selected", hash: "opened a link to", chat: "followed a chat link to", agent: "focused" }[e.via] || "focused"} ${name(e.id)} (${e.id})`;
    case "clear": return "cleared the focus";
    case "clear-highlight": return "cleared the highlight";
    case "select": return e.value === "removed" ? `removed ${name(e.id)} (${e.id}) from the highlight`
      : `added ${name(e.id)} (${e.id}) to the highlight`;
    case "highlight-mode": return e.value === "only" ? "showed only the highlighted nodes"
      : "showed the highlighted nodes with their dependencies";
    case "filter": return `${e.value ? "turned on" : "turned off"} ${e.key}`;
    case "relation-kind": return `${e.value ? "showed" : "hid"} relations of kind ${e.kind}`;
    case "layout": return `switched the layout to ${e.value}`;
    case "drag": return `dragged ${name(e.id)} (${e.id})`;
    case "restore": return `put ${name(e.id)} (${e.id}) back in place`;
    case "fit": return "fitted the view";
    case "unhide": return e.all ? "showed all hidden nodes again"
      : `showed ${(e.ids || []).map(name).join(", ")}${e.count > (e.ids || []).length ? ` and ${e.count - e.ids.length} more` : ""} again`;
    case "tab": return `${e.actor === "agent" ? "brought forward" : "switched to"} the ${e.label || e.value} tab`;
    case "reset-view": return "reset the view (default filters and layout, every node in its place)";
    case "open-evidence": return `opened the evidence link ${e.href}`;
    default: return e.type + (e.id ? ` ${e.id}` : "");
  }
}
