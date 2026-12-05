"use strict";
// A scripted stand-in for a model, for the checks: no model is called. It replays turns in
// order (or asks script(messages, n) for each), streaming the text in small chunks.
// A turn: { content, tool_calls: [{ name, arguments }], delay, error }.
// Adapter contract (shared with adapters/openai_compat.js):
//   chat({ model, messages, tools, signal, onText }) -> { content, tool_calls, usage, finish_reason }

function abortError() {
  return new DOMException("the request was stopped", "AbortError");
}

function fakeAdapter(script, { chunk = 12, delay = 5 } = {}) {
  const turns = typeof script === "function" ? null : [...(script || [])];
  const adapter = {
    name: "fake",
    calls: [],
    async chat({ model, messages, tools, signal, onText }) {
      adapter.calls.push({ model, messages: JSON.parse(JSON.stringify(messages)),
        tools: (tools || []).map(t => t.function.name) });
      const n = adapter.calls.length;
      const turn = (turns ? turns.shift() : script(messages, n)) || { content: "(the fake model has no more turns)" };
      if (turn.error) throw new Error(turn.error);
      const text = turn.content || "";
      for (let i = 0; i < text.length; i += chunk) {
        if (signal && signal.aborted) throw abortError();
        if (onText) onText(text.slice(i, i + chunk));
        await new Promise(r => setTimeout(r, turn.delay ?? delay));
      }
      if (signal && signal.aborted) throw abortError();
      const tool_calls = (turn.tool_calls || []).map((c, i) => ({
        id: c.id || `fake_${n}_${i}`, type: "function",
        function: { name: c.name, arguments: typeof c.arguments === "string" ? c.arguments : JSON.stringify(c.arguments || {}) },
      }));
      return { content: text, tool_calls, usage: null, finish_reason: tool_calls.length ? "tool_calls" : "stop" };
    },
  };
  return adapter;
}
window.fakeAdapter = fakeAdapter;
