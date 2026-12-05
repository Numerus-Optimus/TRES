#!/usr/bin/env python3
"""What a model API supports, for the agents (agents/core): run it once per API.

Run it on the lab VPN, with the ID you give opencode:

    export TRES_LLM_KEY=…                   # your ID; sent as a bearer token, never printed
    python -m agents.core.probe_lab_api [--models a,b,c] [--json]

The API's OpenAI-style base URL ({base}/models, {base}/chat/completions) comes from
TRES_LLM_BASE_URL or the local, untracked tres/ui/settings.local.json (see tres/ui/settings.py).

It lists the models, then for one model per family (Anthropic, OpenAI, Google; ``--models``
picks others) sends one tiny streamed request with one tool, and reports whether the reply
streamed, whether a tool call came back with valid JSON arguments, whether the usage option
``stream_options.include_usage`` is accepted, and how long it took. Last, it checks whether the
Anthropic-format endpoint ``{base}/messages`` answers (Phase 6 of the plan). It costs a few
hundred tokens. The output holds no key: paste it into the chat as is.

Standard library only.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import time
import urllib.error
import urllib.request

from tres.ui import settings

TIMEOUT = 60
FAMILIES = [("anthropic", re.compile(r"claude|anthropic", re.I)),
            ("openai", re.compile(r"gpt|^o\d|openai|chatgpt", re.I)),
            ("google", re.compile(r"gemini|google|gemma", re.I))]
TOOL = {"type": "function", "function": {
    "name": "record_number", "description": "Record one number.",
    "parameters": {"type": "object", "properties": {"n": {"type": "integer"}}, "required": ["n"],
                   "additionalProperties": False}}}
MESSAGES = [{"role": "system", "content": "You are being tested. Answer only by calling the tool."},
            {"role": "user", "content": "Call record_number with n = 7."}]


def family(model: str) -> str:
    for name, rx in FAMILIES:
        if rx.search(model):
            return name
    return "other"


def scrub(text: str, key: str) -> str:
    """Remove the key (and its bearer form) from text that may be printed."""
    return text.replace(key, "<key>") if key else text


class Http:
    """Minimal JSON / SSE client for the lab API; every error text it returns is scrubbed."""

    def __init__(self, base: str, key: str):
        self.base, self.key = base.rstrip("/"), key

    def open(self, method: str, path: str, body=None, headers=None):
        """-> (status, response or None, error text). The response is open; the caller reads it."""
        data = None if body is None else json.dumps(body).encode()
        h = {"Authorization": f"Bearer {self.key}", "Accept": "application/json, text/event-stream"}
        if data is not None:
            h["Content-Type"] = "application/json"
        h.update(headers or {})
        req = urllib.request.Request(self.base + path, data=data, method=method, headers=h)
        try:
            resp = urllib.request.urlopen(req, timeout=TIMEOUT)
            return resp.status, resp, ""
        except urllib.error.HTTPError as e:
            text = e.read().decode("utf-8", "replace")[:500]
            return e.code, None, scrub(text, self.key)
        except (urllib.error.URLError, OSError) as e:
            return 0, None, scrub(str(getattr(e, "reason", e)), self.key)

    def json(self, method: str, path: str, body=None, headers=None):
        status, resp, err = self.open(method, path, body, headers)
        if resp is None:
            return status, None, err
        with resp:
            raw = resp.read().decode("utf-8", "replace")
        try:
            return status, json.loads(raw), ""
        except ValueError:
            return status, None, scrub(f"not JSON: {raw[:200]}", self.key)


# --------------------------------------------------------------------------- #
# Streamed chat replies
# --------------------------------------------------------------------------- #
class Accumulator:
    """Builds the reply of an OpenAI-format chat stream: text, tool calls, usage."""

    def __init__(self):
        self.text, self.calls, self.usage, self.finish = "", [], None, None
        self.first_event = None                     # time.monotonic() of the first event
        self._by_id: dict = {}

    def feed(self, obj: dict) -> None:
        self.first_event = self.first_event or time.monotonic()
        if obj.get("usage"):
            self.usage = obj["usage"]
        for ch in obj.get("choices") or []:
            d = ch.get("delta") or ch.get("message") or {}
            self.text += d.get("content") or ""
            for tc in d.get("tool_calls") or []:
                if "index" in tc and tc["index"] is not None:
                    while len(self.calls) <= tc["index"]:
                        self.calls.append({"id": None, "name": "", "arguments": ""})
                    slot = self.calls[tc["index"]]
                elif tc.get("id") in self._by_id:
                    slot = self._by_id[tc["id"]]
                else:                               # a gateway that sends no index: one slot per id
                    slot = {"id": None, "name": "", "arguments": ""}
                    self.calls.append(slot)
                if tc.get("id"):
                    slot["id"] = tc["id"]
                    self._by_id[tc["id"]] = slot
                f = tc.get("function") or {}
                slot["name"] += f.get("name") or ""
                slot["arguments"] += f.get("arguments") or ""
            self.finish = ch.get("finish_reason") or self.finish


def read_stream(resp, acc: Accumulator) -> int:
    """Feed every `data:` event of a server-sent-event stream to acc; -> number of events."""
    n, buf = 0, []
    for raw in resp:
        line = raw.decode("utf-8", "replace").rstrip("\r\n")
        if line.startswith("data:"):
            buf.append(line[5:].lstrip())
        elif line == "" and buf:
            data, buf = "\n".join(buf), []
            if data == "[DONE]":
                break
            try:
                acc.feed(json.loads(data))
                n += 1
            except ValueError:
                pass
    return n


def tool_test(http: Http, model: str) -> dict:
    """One streamed request with one tool; retried once without stream_options if refused."""
    out: dict = {"model": model, "family": family(model)}
    for include_usage in (True, False):
        body = {"model": model, "messages": MESSAGES, "tools": [TOOL], "stream": True}
        if include_usage:
            body["stream_options"] = {"include_usage": True}
        t0 = time.monotonic()
        status, resp, err = http.open("POST", "/chat/completions", body)
        if resp is None and status == 400 and include_usage and "stream_options" in err:
            out["stream_options"] = "refused"
            continue
        out["status"] = status
        if resp is None:
            out["error"] = err
            return out
        acc = Accumulator()
        with resp:
            ctype = resp.headers.get("Content-Type", "")
            if "event-stream" in ctype:
                out["events"] = read_stream(resp, acc)
                out["streamed"] = out["events"] > 1
            else:                                   # a gateway that answers in one JSON body
                acc.feed(json.loads(resp.read().decode("utf-8", "replace")))
                out["events"], out["streamed"] = 1, False
        out["first_event_s"] = round((acc.first_event or time.monotonic()) - t0, 2)
        out["total_s"] = round(time.monotonic() - t0, 2)
        out.setdefault("stream_options", "accepted" if include_usage else "not sent")
        out["usage"] = acc.usage
        out["finish_reason"] = acc.finish
        out["text"] = acc.text[:200]
        calls = []
        for c in acc.calls:
            try:
                args, valid = json.loads(c["arguments"] or "{}"), True
            except ValueError:
                args, valid = c["arguments"], False
            calls.append({"name": c["name"], "arguments": args, "valid_json": valid})
        out["tool_calls"] = calls
        out["tool_call_ok"] = any(c["name"] == "record_number" and c["valid_json"]
                                  and isinstance(c["arguments"], dict) and c["arguments"].get("n") == 7
                                  for c in calls)
        return out
    return out


def messages_test(http: Http, model: str | None) -> dict:
    """Does {base}/messages (Anthropic format) answer?"""
    body = {"model": model or "claude", "max_tokens": 16,
            "messages": [{"role": "user", "content": "Reply with OK."}]}
    status, obj, err = http.json("POST", "/messages", body,
                                 {"x-api-key": http.key, "anthropic-version": "2023-06-01"})
    ok = status == 200 and isinstance(obj, dict) and isinstance(obj.get("content"), list)
    verdict = ("available" if ok else "absent" if status in (404, 405) else
               f"answers with HTTP {status}" if status else "unreachable")
    return {"model": model, "status": status, "verdict": verdict, **({"error": err} if err and not ok else {})}


def probe(base: str, key: str, models: list[str] | None = None) -> dict:
    http = Http(base, key)
    report: dict = {"base_host": re.sub(r"^\w+://([^/]+).*$", r"\1", base)}
    status, obj, err = http.json("GET", "/models")
    ids = []
    if isinstance(obj, dict):
        ids = [m.get("id") for m in obj.get("data") or obj.get("models") or [] if isinstance(m, dict)]
    elif isinstance(obj, list):
        ids = [m.get("id") if isinstance(m, dict) else m for m in obj]
    ids = [i for i in ids if i]
    report["models"] = {"status": status, "count": len(ids), "error": err,
                        "by_family": {f: [i for i in ids if family(i) == f]
                                      for f in [f for f, _ in FAMILIES] + ["other"]}}
    if models:
        chosen = models
    else:
        chosen = [report["models"]["by_family"][f][0] for f, _ in FAMILIES if report["models"]["by_family"][f]]
    report["tool_tests"] = [tool_test(http, m) for m in chosen]
    claude = next((m for m in chosen if family(m) == "anthropic"),
                  (report["models"]["by_family"]["anthropic"] or [None])[0])
    report["messages_endpoint"] = messages_test(http, claude)
    return report


def render(report: dict) -> str:
    out = [f"Lab API at {report['base_host']}", ""]
    m = report["models"]
    if m["error"] or m["status"] != 200:
        out.append(f"GET /models: HTTP {m['status']} {m['error']}")
    out.append(f"Models: {m['count']}")
    for fam, ids in m["by_family"].items():
        if ids:
            out.append(f"  {fam:9} {len(ids):3}  " + ", ".join(ids[:12]) + (" …" if len(ids) > 12 else ""))
    out += ["", "Streamed request with one tool, per model:"]
    for t in report["tool_tests"]:
        if "error" in t and "events" not in t:
            out.append(f"  {t['model']}: HTTP {t.get('status')} {t['error']}")
            continue
        calls = "; ".join(f"{c['name']}({json.dumps(c['arguments'])})" if c["valid_json"]
                          else f"{c['name']}({c['arguments']!r}) [arguments not valid JSON]" for c in t["tool_calls"])
        out.append(f"  {t['model']} ({t['family']}): "
                   f"{'streamed' if t['streamed'] else 'NOT streamed'} in {t['events']} events, "
                   f"first event after {t['first_event_s']} s, total {t['total_s']} s")
        out.append(f"      tool call: {'OK' if t['tool_call_ok'] else 'MISSING or wrong'}"
                   + (f" -> {calls}" if calls else "") + (f"; text: {t['text']!r}" if t['text'] else ""))
        out.append(f"      stream_options.include_usage: {t['stream_options']}; usage: {t['usage']}; "
                   f"finish_reason: {t['finish_reason']}")
    e = report["messages_endpoint"]
    out += ["", f"Anthropic-format endpoint (/messages): {e['verdict']}"
            + (f" ({e['error'][:160]})" if e.get("error") else "")]
    return "\n".join(out)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(allow_abbrev=False, description="What the lab model API supports (graph agent, Phase 0).")
    ap.add_argument("--models", help="comma-separated model ids to test (default: one per family)")
    ap.add_argument("--json", action="store_true", help="print the report as JSON")
    args = ap.parse_args(argv)
    base, key = settings.resolve_base(settings.llm_base_url()), settings.llm_key()
    if not base:
        print("set the model API's base URL: TRES_LLM_BASE_URL, or llm_base_url in tres/ui/settings.local.json",
              file=sys.stderr)
        return 2
    if not key:
        print(f"set TRES_LLM_KEY to your ID for the model API at {base}", file=sys.stderr)
        return 2
    report = probe(base, key, [m.strip() for m in args.models.split(",") if m.strip()] if args.models else None)
    text = json.dumps(report, indent=2) if args.json else render(report)
    print(scrub(text, key))
    return 0


if __name__ == "__main__":
    sys.exit(main())
