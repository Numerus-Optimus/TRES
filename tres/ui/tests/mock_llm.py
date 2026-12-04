"""An OpenAI-compatible mock model API, for tests only: no model is ever called.

    mock = MockLLM(script=[{"content": "hi"}], key="dummy").start()   # mock.base = http://127.0.0.1:N/v1
    ...
    mock.stop()

Serves ``GET /v1/models``, ``POST /v1/chat/completions`` (streamed as server-sent events, or
whole) and ``POST /v1/messages`` (404 unless ``messages_api=True``). Replies come from ``script``:
a list of turns used in order, or a function ``body -> turn``. A turn is
``{"content": str, "tool_calls": [{"name": str, "arguments": dict | str}]}``, optionally with
``split`` (pieces per text) and ``delay`` (seconds between events). When the list runs
out, the default turn calls the request's first tool (arguments made from its schema) unless the
last message is a tool result, and then answers "done".

Every request is recorded in ``mock.requests`` (method, path, the Authorization header, body), so
a test can check what the helper forwarded. Run on its own for manual tests:

    python -m tres.ui.tests.mock_llm --port 9911 [--key dummy]
"""
from __future__ import annotations

import argparse
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from tres.ui.tests.common import free_port

DEFAULT_MODELS = ["claude-test-1", "gpt-test-1", "gemini-test-1"]


def example_args(schema: dict) -> dict:
    """Arguments that satisfy a tool's JSON schema (required properties only)."""
    out = {}
    props = (schema or {}).get("properties", {})
    for name in (schema or {}).get("required", []):
        p = props.get(name, {})
        t = p.get("type")
        if "enum" in p:
            out[name] = p["enum"][0]
        elif t == "integer":
            out[name] = 7
        elif t == "number":
            out[name] = 1.5
        elif t == "boolean":
            out[name] = True
        elif t == "array":
            out[name] = ["x"]
        elif t == "object":
            out[name] = {}
        else:
            out[name] = "x"
    return out


def pieces(text: str, n: int) -> list[str]:
    """Split text into n roughly equal non-empty pieces (fewer if it is short)."""
    if not text:
        return []
    size = max(1, -(-len(text) // n))
    return [text[i:i + size] for i in range(0, len(text), size)]


class MockLLM:
    def __init__(self, script=None, *, key: str | None = None, models=None, messages_api=False,
                 reject_stream_options=False, no_index=False, split=3, delay=0.005):
        self.script = script if callable(script) else list(script or [])
        self.key = key
        self.models = list(models or DEFAULT_MODELS)
        self.messages_api = messages_api
        self.reject_stream_options = reject_stream_options
        self.no_index = no_index
        self.split = split
        self.delay = delay
        self.requests: list[dict] = []
        self.port = free_port()
        self.base = f"http://127.0.0.1:{self.port}/v1"
        self._server = None
        self._ids = 0

    # ----------------------------------------------------------------------- #
    def start(self) -> "MockLLM":
        mock = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):          # quiet
                pass

            def do_GET(self):
                mock._handle(self, None)

            def do_POST(self):
                n = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(n) if n else b""
                try:
                    body = json.loads(raw or b"{}")
                except ValueError:
                    body = {"_unparsed": raw.decode("utf-8", "replace")}
                mock._handle(self, body)

        self._server = ThreadingHTTPServer(("127.0.0.1", self.port), Handler)
        self._server.daemon_threads = True
        threading.Thread(target=self._server.serve_forever, daemon=True).start()
        return self

    def stop(self) -> None:
        if self._server:
            self._server.shutdown()
            self._server.server_close()

    # ----------------------------------------------------------------------- #
    def _next_turn(self, body: dict) -> dict:
        if callable(self.script):
            return self.script(body)
        if self.script:
            return self.script.pop(0)
        msgs = body.get("messages") or []
        tools = body.get("tools") or []
        if tools and not (msgs and msgs[-1].get("role") == "tool"):
            f = tools[0].get("function", {})
            return {"tool_calls": [{"name": f.get("name"), "arguments": example_args(f.get("parameters"))}]}
        return {"content": "done"}

    def _send_json(self, h, status: int, obj) -> None:
        data = json.dumps(obj).encode()
        h.send_response(status)
        h.send_header("Content-Type", "application/json")
        h.send_header("Content-Length", str(len(data)))
        h.end_headers()
        h.wfile.write(data)

    def _handle(self, h, body) -> None:
        auth = h.headers.get("Authorization")
        self.requests.append({"method": h.command, "path": h.path, "auth": auth, "body": body,
                              "headers": {k.lower(): v for k, v in h.headers.items()}})
        known = {("GET", "/v1/models"), ("POST", "/v1/messages"), ("POST", "/v1/chat/completions")}
        if (h.command, h.path) not in known:              # unknown paths: 404 before any key check
            return self._send_json(h, 404, {"error": {"message": f"no route {h.command} {h.path}"}})
        if self.key is not None and auth != f"Bearer {self.key}":
            # echo what was sent, so a test can check that callers scrub it from what they print
            return self._send_json(h, 401, {"error": {"message": f"bad credentials: {auth}"}})
        if h.command == "GET" and h.path == "/v1/models":
            return self._send_json(h, 200, {"object": "list",
                                            "data": [{"id": m, "object": "model"} for m in self.models]})
        if h.command == "POST" and h.path == "/v1/messages":
            if not self.messages_api:
                return self._send_json(h, 404, {"error": {"message": "not found"}})
            return self._send_json(h, 200, {"type": "message", "role": "assistant",
                                            "content": [{"type": "text", "text": "OK"}],
                                            "usage": {"input_tokens": 5, "output_tokens": 1}})
        if h.command == "POST" and h.path == "/v1/chat/completions":
            return self._chat(h, body or {})
        return self._send_json(h, 404, {"error": {"message": f"no route {h.command} {h.path}"}})

    def _chat(self, h, body: dict) -> None:
        if self.reject_stream_options and "stream_options" in body:
            return self._send_json(h, 400, {"error": {"message": "Unrecognized request argument: stream_options"}})
        if not body.get("model") or not isinstance(body.get("messages"), list):
            return self._send_json(h, 400, {"error": {"message": "model and messages are required"}})
        turn = self._next_turn(body)
        content = turn.get("content") or ""
        calls = []
        for c in turn.get("tool_calls") or []:
            self._ids += 1
            args = c.get("arguments", {})
            calls.append({"id": f"call_{self._ids}", "name": c["name"],
                          "arguments": args if isinstance(args, str) else json.dumps(args)})
        finish = "tool_calls" if calls else "stop"
        usage = {"prompt_tokens": 100, "completion_tokens": 10, "total_tokens": 110}
        if not body.get("stream"):
            msg = {"role": "assistant", "content": content or None}
            if calls:
                msg["tool_calls"] = [{"id": c["id"], "type": "function",
                                      "function": {"name": c["name"], "arguments": c["arguments"]}}
                                     for c in calls]
            return self._send_json(h, 200, {"id": "mock", "object": "chat.completion", "model": body["model"],
                                            "choices": [{"index": 0, "message": msg, "finish_reason": finish}],
                                            "usage": usage})
        h.send_response(200)
        h.send_header("Content-Type", "text/event-stream")
        h.send_header("Cache-Control", "no-cache")
        h.end_headers()

        split, delay = turn.get("split", self.split), turn.get("delay", self.delay)

        def chunk(delta=None, finish_reason=None, **extra):
            obj = {"id": "mock", "object": "chat.completion.chunk", "model": body["model"],
                   "choices": [] if delta is None else
                   [{"index": 0, "delta": delta, "finish_reason": finish_reason}], **extra}
            h.wfile.write(f"data: {json.dumps(obj)}\n\n".encode())
            h.wfile.flush()
            time.sleep(delay)

        try:
            chunk({"role": "assistant"})
            for p in pieces(content, split):
                chunk({"content": p})
            for i, c in enumerate(calls):
                head = {"id": c["id"], "type": "function", "function": {"name": c["name"], "arguments": ""}}
                if not self.no_index:
                    head["index"] = i
                chunk({"tool_calls": [head]})
                for p in pieces(c["arguments"], self.split):
                    part: dict = {"function": {"arguments": p}}
                    if self.no_index:
                        part["id"] = c["id"]
                    else:
                        part["index"] = i
                    chunk({"tool_calls": [part]})
            chunk({}, finish)
            if (body.get("stream_options") or {}).get("include_usage"):
                chunk(None, usage=usage)
            h.wfile.write(b"data: [DONE]\n\n")
            h.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            pass                                    # the client stopped reading (a test of "stop")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--port", type=int, default=9911)
    ap.add_argument("--key", default=None, help="require this bearer key")
    args = ap.parse_args()
    mock = MockLLM(key=args.key)
    mock.port, mock.base = args.port, f"http://127.0.0.1:{args.port}/v1"
    mock.start()
    print(f"mock model API at {mock.base} (Ctrl-C to stop)")
    try:
        while True:
            time.sleep(3600)
    except KeyboardInterrupt:
        mock.stop()


if __name__ == "__main__":
    main()
