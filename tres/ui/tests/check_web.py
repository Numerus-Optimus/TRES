"""Checks of the web for the chat's agent, the helper's side (tres/ui/web.py):
python -m tres.ui.tests.run --only web

Against the stand-in fake_web.py: nothing reaches the web. The agent's side is the page agent_web.
"""
from __future__ import annotations

import json
import os
import urllib.error
import urllib.request

from tres.ui.tests.common import Checks, main_for
from tres.ui.tests.fake_web import TELLS, FakeWeb
from tres.ui.web import PAGE_PART, SNIPPET_MAX, Web, WebError


def run(ctx) -> Checks:
    c = Checks("web")
    svc = FakeWeb().start()
    try:
        checks(c, svc)
    finally:
        svc.stop()
    return c


def fails(f, *a) -> tuple:
    try:
        f(*a)
    except WebError as e:
        return e.status, str(e)
    return None, ""


def checks(c, svc) -> None:
    c("no check can reach the real service by accident", Web().base == "http://127.0.0.1:9")
    w = Web(svc.base)
    d = w.search({"query": "  interior point methods  "})
    path, head, body = svc.asked[-1]
    c("search: titles, addresses and excerpts, nothing else of the service's answer (nor the question)",
      [set(x) for x in d["results"]] == [{"title", "url", "text"}] * 2 and set(d) == {"results"} and TELLS not in json.dumps(d), d)
    c("... only http(s) addresses, long excerpts cut", [x["url"] for x in d["results"]] == ["https://pages.example/1", "https://pages.example/2"]
      and len(d["results"][1]["text"]) == SNIPPET_MAX + 1)
    c("what is sent: the question, no key, and nothing about who asks", path == "/search" and body == {"query": "interior point methods", "max_results": 5}
      and head.get("X-Tavily-Access-Mode") == "keyless" and "Authorization" not in head
      and "tres" not in json.dumps(head).lower() and os.environ.get("USER", "?") not in json.dumps([head, body]), (path, head, body))
    Web(svc.base, key="tvly-test").search({"query": "x"})
    head = svc.asked[-1][1]
    c("with a key, that", head.get("Authorization") == "Bearer tvly-test" and "X-Tavily-Access-Mode" not in head, head)
    c("nothing found: an empty list", w.search({"query": "no such thing"}) == {"results": []})
    n = len(svc.asked)
    bad = [fails(w.search, b)[0] for b in ({}, {"query": " "}, {"query": 3}, {"query": "x" * 401}, {"query": "x", "max_results": 11},
                                           {"query": "x", "max_results": True})]
    bad += [fails(w.read, b)[0] for b in ({}, {"url": "file:///etc/passwd"}, {"url": "pages.example/1"}, {"url": "https://a b"},
                                          {"url": "https://pages.example/1", "from": -1}, {"url": "https://" + "a" * 2000})]
    c("bad questions and addresses are refused here, unsent", bad == [400] * 12 and len(svc.asked) == n, bad)

    st, msg = fails(w.search, {"query": "limit"})
    c("at the service's limit: our words, never its instructions to agents", st == 429 and "limit" in msg and "TRES_WEB_KEY" in msg and TELLS not in msg, (st, msg))
    st, msg = fails(w.search, {"query": "refused"})
    st2, msg2 = fails(w.search, {"query": "broken"})
    st3, msg3 = fails(Web("http://127.0.0.1:9").search, {"query": "x"})
    c("refused, not understood, not reachable: said plainly", (st, st2, st3) == (502, 502, 502) and "refused" in msg and "could not be read" in msg2
      and "cannot reach the web" in msg3 and TELLS not in msg, (msg, msg2, msg3))

    d = w.read({"url": "https://pages.example/1"})
    c("read: a page's text", d["text"].startswith("# A page") and d["to"] == d["length"] == len(d["text"]), d)
    d = w.read({"url": "https://pages.example/long"})
    n = len(svc.asked)
    d2 = w.read({"url": "https://pages.example/long", "from": d["to"]})
    c("a long page comes in parts, fetched once", d["to"] == PAGE_PART < d["length"] and d2["from"] == PAGE_PART and d["text"] + d2["text"][:5] and len(svc.asked) == n
      and w.read({"url": "https://pages.example/long", "from": 10 ** 6})["text"] == "", (d["to"], d["length"]))
    st, msg = fails(w.read, {"url": "https://pages.example/missing"})
    c("a page that cannot be read: 404, in our words", st == 404 and TELLS not in msg, (st, msg))
    c("--no-web: off", fails(Web(svc.base, on=False).search, {"query": "x"})[0] == 503 and Web(on=False).info()["ok"] is False)

    # ---- through the helper ----
    from tres.ui.tests.run import TestServer
    server = TestServer()
    server.cfg.web.base = svc.base

    def post(path, body, token=server.token):
        r = urllib.request.Request(server.url(path), data=json.dumps(body).encode(), method="POST",
                                   headers={"Content-Type": "application/json", **({"X-TRES-Token": token} if token else {})})
        try:
            with urllib.request.urlopen(r, timeout=20) as f:
                return f.status, json.loads(f.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())
    try:
        n = len(svc.asked)
        c("the helper's routes need its token", post("/api/web/search", {"query": "x"}, None)[0] == 401 and len(svc.asked) == n)
        st, d = post("/api/web/search", {"query": "x", "max_results": 2})
        st2, d2 = post("/api/web/read", {"url": "https://pages.example/1"})
        c("... and answer with it", st == st2 == 200 and len(d["results"]) == 2 and d2["text"].startswith("# A page"), (st, d, st2))
        st, d = post("/api/web/search", [1])
        st2, d2 = post("/api/web/search", {"query": "limit"})
        c("... errors as errors", st == 400 and st2 == 429 and "limit" in d2["error"], (st, d, st2, d2))
        r = urllib.request.Request(server.url("/api/health"), headers={"X-TRES-Token": server.token})
        with urllib.request.urlopen(r, timeout=20) as f:
            h = json.loads(f.read())
        c("/api/health says whether the web is on", h["web"] == {"ok": True, "service": "Tavily", "key": False}, h["web"])
    finally:
        server.stop()

    from tres.ui.hub import Hub
    hub = Hub({"far": {"ssh_host": "far.example", "checkout": "x", "python": "python3"}})
    try:
        hub.forward("far", "POST", "/web/search", b"{}")
        ok = False
    except PermissionError:
        ok = True
    except Exception as e:
        ok = repr(e)
    c("a hub does not search through another machine", ok is True, ok)


if __name__ == "__main__":
    main_for(run)
