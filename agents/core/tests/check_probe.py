"""Checks for agents/core/probe_lab_api.py against the mock model API (python -m agents.core.tests.check_probe)."""
from __future__ import annotations

import contextlib
import io
import os

from agents.core import probe_lab_api as probe
from tres.ui.tests.common import Checks, main_for
from tres.ui.tests.mock_llm import MockLLM

KEY = "test-key-5f2c9a"


def run(ctx) -> Checks:
    c = Checks("probe")

    # a compliant API: every family streams a valid tool call; no Anthropic endpoint
    mock = MockLLM(key=KEY, models=["claude-x", "gpt-y", "o3-z", "gemini-w", "llama-v"]).start()
    try:
        r = probe.probe(mock.base, KEY)
        fams = r["models"]["by_family"]
        c("models grouped by family", fams == {"anthropic": ["claude-x"], "openai": ["gpt-y", "o3-z"],
                                               "google": ["gemini-w"], "other": ["llama-v"]}, fams)
        c("one model per family tested", [t["model"] for t in r["tool_tests"]] == ["claude-x", "gpt-y", "gemini-w"])
        c("tool calls parsed from split deltas", all(t["tool_call_ok"] and t["streamed"] for t in r["tool_tests"]),
          r["tool_tests"])
        c("usage option accepted and usage read", all(t["stream_options"] == "accepted" and t["usage"]
                                                      for t in r["tool_tests"]))
        c("messages endpoint absent", r["messages_endpoint"]["verdict"] == "absent", r["messages_endpoint"])
        c("key sent as bearer token", all(q["auth"] == f"Bearer {KEY}" for q in mock.requests))
        text = probe.render(r)
        c("report renders", "tool call: OK" in text and "Models: 5" in text, text)
    finally:
        mock.stop()

    # a gateway that refuses stream_options, sends tool-call deltas without index, has /messages
    mock = MockLLM(key=KEY, reject_stream_options=True, no_index=True, messages_api=True).start()
    try:
        r = probe.probe(mock.base, KEY, ["gpt-test-1"])
        t = r["tool_tests"][0]
        c("stream_options refusal retried without it", t["stream_options"] == "refused" and t["tool_call_ok"], t)
        c("deltas without index assembled by id", t["tool_calls"] and t["tool_calls"][0]["valid_json"], t)
        c("messages endpoint found", r["messages_endpoint"]["verdict"] == "available", r["messages_endpoint"])
    finally:
        mock.stop()

    # a wrong key: the mock echoes what it got; nothing printed may contain the key
    mock = MockLLM(key="the-right-key").start()
    saved = {k: os.environ.get(k) for k in ("TRES_LLM_BASE_URL", "TRES_LLM_KEY")}
    try:
        os.environ["TRES_LLM_BASE_URL"], os.environ["TRES_LLM_KEY"] = mock.base, KEY
        for flags in ([], ["--json"]):
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                code = probe.main(flags)
            out = buf.getvalue()
            c(f"errors reported without the key {flags}", code == 0 and "401" in out and KEY not in out, out[-400:])
    finally:
        mock.stop()
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
    return c


if __name__ == "__main__":
    main_for(run)
