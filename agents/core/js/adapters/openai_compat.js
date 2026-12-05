"use strict";
// The model adapter for the lab API, in the OpenAI chat-completions format, through the helper
// (POST /api/llm/chat; the helper adds the key). It streams: text deltas go to onText as they
// arrive, tool-call deltas are put back together by index (or by id, for gateways that send no
// index). If the gateway refuses stream_options (used to get token counts), it retries once
// without and stops sending it. A gateway that answers with one JSON body works too.
// Contract: chat({ model, messages, tools, signal, onText }) -> { content, tool_calls, usage, finish_reason }

function chatAccumulator(onText) {
  let content = "", usage = null, finish = null;
  const calls = [], byCallId = new Map();
  const slot = () => ({ id: null, type: "function", function: { name: "", arguments: "" } });
  return {
    feed(obj) {
      if (!obj || typeof obj !== "object") return;
      if (obj.error) throw new Error(obj.error.message || JSON.stringify(obj.error));
      if (obj.usage) usage = obj.usage;
      for (const ch of obj.choices || []) {
        const d = ch.delta || ch.message || {};
        if (typeof d.content === "string" && d.content) { content += d.content; if (onText) onText(d.content); }
        for (const tc of d.tool_calls || []) {
          let s;
          if (tc.index !== undefined && tc.index !== null) {
            while (calls.length <= tc.index) calls.push(slot());
            s = calls[tc.index];
          } else if (tc.id && byCallId.has(tc.id)) s = byCallId.get(tc.id);
          else { s = slot(); calls.push(s); }
          if (tc.id) { s.id = tc.id; byCallId.set(tc.id, s); }
          const f = tc.function || {};
          if (f.name && f.name !== s.function.name) s.function.name += f.name;
          if (f.arguments !== undefined && f.arguments !== null)
            s.function.arguments += typeof f.arguments === "string" ? f.arguments : JSON.stringify(f.arguments);
        }
        if (ch.finish_reason) finish = ch.finish_reason;
      }
    },
    result() {
      return { content, tool_calls: calls.filter(c => c.function.name), usage, finish_reason: finish };
    },
  };
}

/** Feed each `data:` event of a server-sent-event body to onEvent, until [DONE] or the end. */
async function readEventStream(body, onEvent) {
  const reader = body.getReader(), decoder = new TextDecoder();
  let buf = "";
  const flush = block => {
    const data = block.split(/\r?\n/).filter(l => l.startsWith("data:")).map(l => l.slice(5).replace(/^ /, "")).join("\n");
    if (!data) return false;
    if (data.trim() === "[DONE]") return true;
    let obj;
    try { obj = JSON.parse(data); } catch (e) { return false; }   // a keep-alive or a comment
    onEvent(obj);
    return false;
  };
  try {
    while (true) {
      const { value, done } = await reader.read();
      if (done) break;
      buf += decoder.decode(value, { stream: true });
      let m;
      while ((m = buf.match(/\r?\n\r?\n/))) {
        const block = buf.slice(0, m.index);
        buf = buf.slice(m.index + m[0].length);
        if (flush(block)) return;
      }
    }
    buf += decoder.decode();
    if (buf.trim()) flush(buf);
  } finally {
    try { reader.releaseLock(); } catch (e) { /* the stream was aborted */ }
  }
}

function openaiCompatAdapter({ api, path = "/api/llm/chat" }) {
  let sendUsageOption = true;

  async function errorText(r) {
    const text = await r.text().catch(() => "");
    let msg = text;
    try {
      const o = JSON.parse(text);
      msg = (o.error && (o.error.message || (typeof o.error === "string" ? o.error : JSON.stringify(o.error)))) || o.message || text;
    } catch (e) { /* not JSON */ }
    return `the model API answered ${r.status}: ${String(msg).slice(0, 400)}`;
  }

  return {
    name: "openai-compat",
    async chat({ model, messages, tools, signal, onText }) {
      if (!model) throw new Error("choose a model first");
      const body = { model, messages, stream: true };
      if (tools && tools.length) body.tools = tools;
      if (sendUsageOption) body.stream_options = { include_usage: true };
      let r = await api(path, { method: "POST", body, signal });
      if (r.status === 400 && body.stream_options) {
        const text = await r.clone().text().catch(() => "");
        if (/stream_options/i.test(text)) {
          sendUsageOption = false;
          delete body.stream_options;
          r = await api(path, { method: "POST", body, signal });
        }
      }
      if (!r.ok) throw new Error(await errorText(r));
      const acc = chatAccumulator(onText);
      if ((r.headers.get("Content-Type") || "").includes("event-stream")) await readEventStream(r.body, obj => acc.feed(obj));
      else acc.feed(await r.json());
      return acc.result();
    },
  };
}
window.openaiCompatAdapter = openaiCompatAdapter;
