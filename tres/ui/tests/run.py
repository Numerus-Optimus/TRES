#!/usr/bin/env python3
"""Run the option-graph checks: Python checks, then the pages in headless Chrome.

    python -m tres.ui.tests.run                  # everything
    python -m tres.ui.tests.run --only layout,panel
    python -m tres.ui.tests.run --list

Browser checks load ``tests/pages/<name>.html`` from an in-process test server: the local helper
(``tres.ui.serve``) plus the test routes, so the graph page, its ``/api`` and the check pages share
one origin. Each page gets the session token in its URL and posts its results to
``/_tests/report``. Chrome runs headless with a throwaway profile and every host name mapped to
nothing, so no page can reach the internet. Without Chrome, the browser checks are skipped.
The UNO clone is found as the helper finds it (TRES_UNO_SRC, the local settings file, or ../Uno);
without one, the checks of reading UNO's source are replaced by the "no clone" ones.
No check calls a real model.
"""
from __future__ import annotations

import argparse
import http.client
import importlib
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
from pathlib import Path

from tres.core.search_space import load_catalog
from tres.core.utils import REPO_ROOT
from tres.ui import serve, settings
from tres.ui.build_frontend import uno_commit
from tres.ui.tests.common import Checks, free_port
from tres.ui.tests.mock_llm import MockLLM

PAGES = Path(__file__).with_name("pages")               # the page and server checks, and harness.js
AGENT_PAGES = sorted((REPO_ROOT / "agents").glob("*/tests/pages"))   # each agent's checks
PAGE_DIRS = [PAGES, *AGENT_PAGES]
PAGE_FILE = serve.PAGE

# (name, kind): "py" = CHECK_MODULES[name].run(ctx); "page" = <name>.html in PAGE_DIRS; "file" = the page
# opened from disk; "live" = a page through a helper connected to the mock model API; "setup" = the
# same with no model API yet, set up from the page
GROUPS = [("privacy", "py"), ("probe", "py"), ("skills", "py"), ("serve", "py"), ("engine", "py"), ("index", "py"), ("board", "py"), ("scale", "py"), ("format1", "py"), ("pool", "py"), ("claims", "py"), ("launch", "py"), ("push", "py"), ("light", "py"), ("pools", "py"), ("build_api", "py"), ("jobs", "py"), ("hub", "py"), ("results_api", "py"), ("static", "file"), ("shell", "page"), ("layout", "page"), ("panel", "page"),
          ("commands", "page"), ("select", "page"), ("hide", "page"), ("setup", "setup"),
          ("chat_fake", "page"), ("chat_live", "live"), ("mission", "py"), ("mission_control", "mission"), ("queue", "mission"), ("pool_details", "mission"), ("build", "mission"), ("jobs_panel", "mission"), ("agent_pools", "mission"), ("agent_highlight", "mission"), ("agent_build", "mission"),
          ("agent_jobs", "mission"), ("hub_page", "mission"), ("results", "mission"),
          ("agent_results", "mission"), ("agent_turns", "mission"), ("web", "py"), ("agent_web", "mission"),
          ("finish", "page")]
CHECK_MODULES = {"probe": "agents.core.tests.check_probe", "skills": "agents.core.tests.check_skills",
                 "serve": "tres.ui.tests.check_serve", "pool": "tres.core.tests.check_pool",
                 "engine": "tres.core.tests.check_engine", "scale": "tres.core.tests.check_scale", "board": "tres.ui.tests.check_board", "index": "tres.core.tests.check_index", "format1": "tres.core.tests.check_format1", "claims": "tres.core.tests.check_claims", "launch": "tres.core.tests.check_launch", "push": "tres.core.tests.check_push", "light": "tres.ui.tests.check_light", "pools": "tres.ui.tests.check_pools", "build_api": "tres.ui.tests.check_build",
                 "jobs": "tres.core.tests.check_jobs", "hub": "tres.ui.tests.check_hub", "results_api": "tres.ui.tests.check_results",
                 "privacy": "tres.ui.tests.check_privacy",
                 "mission": "tres.ui.tests.check_mission", "web": "tres.ui.tests.check_web"}
LIVE_KEY = "live-test-key-4b1d"
LIVE_MODELS = ["Claude Haiku 4.5", "Claude Sonnet 5.5", "Claude Haiku 5.5", "GPT-5", "Gemini 2.5 Pro"]


# --------------------------------------------------------------------------- #
# Test server: the helper, plus the check pages at /_tests/ and results at /_tests/report
# --------------------------------------------------------------------------- #
def test_handler(base):
    """The test routes on top of the helper's handler."""

    class TestHandler(base):
        def _tests_route(self) -> bool:
            u = urllib.parse.urlsplit(self.path)
            if not u.path.startswith("/_tests/"):
                return False
            if self.command == "POST" and u.path == "/_tests/report":
                n = int(self.headers.get("Content-Length") or 0)
                page = urllib.parse.parse_qs(u.query).get("page", ["?"])[0]
                self.server.reports[page] = json.loads(self.rfile.read(n) or b"{}")
                self.server.reported.set()
                self.send_response(204)
                self.end_headers()
                return True
            if self.command == "GET" and u.path.startswith("/_tests/hook/"):   # a check's own server-side step
                fn = getattr(self.server, "hooks", {}).get(u.path[len("/_tests/hook/"):])
                if fn is None:
                    self.send_error(404)
                    return True
                fn()
                self.send_response(204)
                self.end_headers()
                return True
            name = u.path[len("/_tests/"):]
            f = next((d / name for d in PAGE_DIRS if (d / name).is_file()), None)
            if self.command != "GET" or f is None or not any(d.resolve() in f.resolve().parents for d in PAGE_DIRS):
                self.send_error(404)
                return True
            data = f.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8" if f.suffix == ".html"
                             else "text/javascript; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)
            return True

        def do_GET(self):
            if not self._tests_route():
                super().do_GET()

        def do_POST(self):
            if not self._tests_route():
                sup = getattr(super(), "do_POST", None)
                if sup:
                    sup()
                else:
                    self.send_error(405)

    return TestHandler


class TestServer:
    """The helper on a free port, with the test routes. UNO from $TRES_UNO_SRC if set; the model
    API is the given mock's base URL (or none). The local settings file is a throwaway one (with
    ``local`` in it), so no check reads or writes the real tres/ui/settings.local.json."""

    def __init__(self, llm_base: str | None = None, llm_key: str | None = None, local: dict | None = None,
                 pool: str | None = None, new_pools_dir: str | None = None, pbs: dict | None = None, hub=None):
        src = settings.uno_src()                     # read before the settings file is swapped
        self._real_local = settings.LOCAL_FILE
        self._tmp = tempfile.mkdtemp(prefix="tres-settings-")
        settings.LOCAL_FILE = Path(self._tmp) / "settings.local.json"
        if local is not None:
            settings.LOCAL_FILE.write_text(json.dumps(local))
        self.port = free_port()
        self.token = secrets.token_urlsafe(16)
        self.cfg = serve.Config(token=self.token, port=self.port, quiet=True,
                                uno=serve.UnoRepo(src, uno_commit(load_catalog())) if src else serve.UnoRepo(None, None),
                                llm=serve.ModelApi(llm_base, llm_key), key_from_env=bool(llm_key),
                                pool=pool, pool_roots=[],      # never the checkout's own pools/
                                new_pools_dir=new_pools_dir, pbs=pbs, hub=hub)
        self.httpd = serve.make_server(self.cfg, test_handler(serve.Handler))
        self.httpd.reports = {}
        self.httpd.reported = threading.Event()
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def url(self, path: str) -> str:
        return f"http://127.0.0.1:{self.port}{path}"

    def wait_report(self, page: str, timeout: float):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            if page in self.httpd.reports:
                return self.httpd.reports.pop(page)
            self.httpd.reported.wait(0.2)
            self.httpd.reported.clear()
        return None

    def stop(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        settings.LOCAL_FILE = self._real_local
        shutil.rmtree(self._tmp, ignore_errors=True)


# --------------------------------------------------------------------------- #
# Chrome
# --------------------------------------------------------------------------- #
def find_chrome() -> str | None:
    for name in ("google-chrome", "google-chrome-stable", "chromium", "chromium-browser"):
        if p := shutil.which(name):
            return p
    return None


class chrome_profile:
    """A throwaway Chrome profile folder; removed with retries (Chrome's helper processes can
    still be writing to it for a moment after the browser exits)."""

    def __enter__(self) -> str:
        self.path = tempfile.mkdtemp(prefix="tres-chrome-")
        return self.path

    def __exit__(self, *exc) -> None:
        for _ in range(10):
            shutil.rmtree(self.path, ignore_errors=True)
            if not os.path.exists(self.path):
                return
            time.sleep(0.3)


CONSOLE_ERROR = re.compile(r"Uncaught|CONSOLE\(\d+\).*[Ee]rror|:ERROR:CONSOLE")


def chrome_cmd(chrome: str, profile: str, *extra: str) -> list[str]:
    return [chrome, "--headless=new", f"--user-data-dir={profile}", "--no-first-run",
            "--no-default-browser-check", "--disable-extensions", "--disable-background-networking",
            "--disable-sync", "--disable-gpu", "--window-size=1500,1000",
            "--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1, EXCLUDE localhost",
            "--enable-logging=stderr", "--v=0", *extra]


def run_page(chrome: str, server: TestServer, name: str, query: str = "", timeout: float = 90) -> Checks:
    c = Checks(name)
    with chrome_profile() as profile:
        q = urllib.parse.urlencode({"token": server.token}) + (f"&{query}" if query else "")
        url = server.url(f"/_tests/{name}.html?{q}")
        proc = subprocess.Popen(chrome_cmd(chrome, profile, url), stdout=subprocess.DEVNULL,
                                stderr=subprocess.PIPE, text=True, errors="replace")
        errs: list[str] = []
        threading.Thread(target=lambda: errs.extend(l.strip() for l in proc.stderr
                                                    if CONSOLE_ERROR.search(l)), daemon=True).start()
        try:
            rep = server.wait_report(name, timeout)
        finally:
            proc.terminate()
            try:
                proc.wait(10)
            except subprocess.TimeoutExpired:
                proc.kill()
    if rep is None:
        c("page reported", False, f"no report within {timeout} s")
        return c
    for check_name, ok, detail in rep.get("checks", []):
        if check_name == "__snapshot__":            # what the page holds, for the runner's own checks
            c.snapshot = json.loads(detail)
            continue
        c(check_name, ok, detail)
    if rep.get("error"):
        c("page ran to the end", False, rep["error"])
    c("no console errors", not errs, errs[:5])
    return c


def live_script(body: dict) -> dict:
    """The mock model for chat_live: two tool calls, then an answer; slowly when asked."""
    last = body["messages"][-1]
    if last["role"] == "user":
        if "slow please" in last["content"]:
            return {"content": "z" * 400, "split": 200, "delay": 0.03}
        return {"content": "Looking.", "tool_calls": [
            {"name": "highlight", "arguments": {"ids": ["state:FUNNEL", "state:FR"], "mode": "only"}},
            {"name": "get_node", "arguments": {"id": "state:FUNNEL"}}]}
    return {"content": "Done: `state:FUNNEL` needs `state:FR`."}


def run_live(chrome: str, name: str) -> Checks:
    """A page through a helper connected to the mock model API; then what the mock received."""
    mock = MockLLM(script=live_script, key=LIVE_KEY, models=LIVE_MODELS).start()
    server = TestServer(llm_base=mock.base, llm_key=LIVE_KEY)
    try:
        c = run_page(chrome, server, name)
    finally:
        server.stop()
        mock.stop()
    chats = [r for r in mock.requests if r["path"] == "/v1/chat/completions"]
    c("the mock got the chat requests", len(chats) >= 3, len(chats))
    c("each with the key, added by the helper", chats and all(r["auth"] == f"Bearer {LIVE_KEY}" for r in chats))
    c("the session token is not forwarded", all("x-tres-token" not in r["headers"] for r in mock.requests))
    b = chats[0]["body"] if chats else {}
    c("request: system prompt, tools, streaming", b.get("stream") is True and b.get("messages", [{}])[0].get("role") == "system"
      and len(b.get("tools", [])) >= 18, {k: b.get(k) for k in ("stream", "model")})
    snap = getattr(c, "snapshot", None)
    c("the key never reaches the page", snap is not None and all(LIVE_KEY not in snap[k] for k in ("text", "session", "local")))
    return c


def run_setup(chrome: str, name: str) -> Checks:
    """The model API set up from the page; then what the mocks got, the saved file, the config."""
    mock = MockLLM(script=live_script, key=LIVE_KEY).start()
    other = MockLLM().start()
    server = TestServer(local={"llm_base_urls": ["http://127.0.0.1:9/v1"]})
    try:
        q = urllib.parse.urlencode({"mock": mock.base[:-len("/v1")], "other": other.base, "key": LIVE_KEY})
        c = run_page(chrome, server, name, query=q)
        saved = settings.LOCAL_FILE.read_text() if settings.LOCAL_FILE.exists() else ""
        conn = http.client.HTTPConnection("127.0.0.1", server.port, timeout=10)
        conn.request("GET", "/api/llm/config", headers={"Host": f"127.0.0.1:{server.port}", "X-TRES-Token": server.token})
        config = conn.getresponse().read().decode()
        conn.close()
    finally:
        server.stop()
        mock.stop()
        other.stop()
    chats = [r for r in mock.requests if r["path"] == "/v1/chat/completions"]
    c("the mock got the question with the typed key", chats and all(r["auth"] == f"Bearer {LIVE_KEY}" for r in chats), len(chats))
    c("the other API never got the key", all(r["auth"] in (None, "") for r in other.requests), [r["auth"] for r in other.requests])
    c("the saved settings hold both addresses, not the key", mock.base in saved and other.base in saved and LIVE_KEY not in saved, saved)
    c("the helper's config never shows the key", '"has_key": true' in config and LIVE_KEY not in config, config)
    snap = getattr(c, "snapshot", None)
    c("the key never stays in the page", snap is not None and all(LIVE_KEY not in snap[k] for k in ("text", "session", "local")))
    return c


def run_mission(chrome: str, name: str) -> Checks:
    """Mission Control against a fixture pool made with the fake UNO; then what it wrote. The page
    asks (/_tests/hook/new-pool) for a second pool, with a runner "running", to appear meanwhile."""
    from tres.core.pool import Pool, iso, write_atomic
    from tres.core.priority import Priority
    from tres.core.tests.check_pool import CFGS, fake_bin, make_problems
    from tres.core.tests.fixtures import LIVE_FILE, make_fixture_pool
    saved = os.environ["TRES_POOL_REGISTRY"]
    with tempfile.TemporaryDirectory(prefix="tres-mc-page-") as tmp:
        os.environ["TRES_POOL_REGISTRY"] = str(Path(tmp, "registry"))   # only this check's pools

        def new_pool():
            second = Pool.init(Path(tmp, "second"), uno_bin=fake_bin(Path(tmp, "bin2")), seed=2, name="second")
            second.add_request(make_problems(Path(tmp, "probs2"), ["s1"]), CFGS[:2], tags=["s"])
            write_atomic(second.path("status.d", "othernode.888.json"), json.dumps({
                "runner": "othernode.888", "node": "othernode", "job": "888", "pid": 1, "started": iso(), "user": "colleague",
                "time": iso(), "state": "running", "cores": 1, "running": [],
                "counts": {"done": 0, "pending": 2, "parked": 0}, "lease": "othernode.888.1.0"}))
        pbs_env, stop_pbs = {}, threading.Event()
        if name in ("jobs_panel", "agent_jobs"):          # a PBS machine: the fake PBS, jobs that stay queued
            from tres.core.tests import fake_pbs
            pbs_env = {**fake_pbs.install(Path(tmp, "pbs")), "FAKE_PBS_MAX_RUN": "0", "FAKE_PBS_SCALE": "0.01",
                       "HOME": str(Path(tmp, "home"))}
            Path(tmp, "home").mkdir()

            def ticker():
                while not stop_pbs.is_set():
                    try:
                        fake_pbs.tick(Path(tmp, "pbs"))
                    except Exception:
                        pass
                    time.sleep(0.1)
        hub, far_home, fake_web = None, None, None
        if name == "agent_web":                           # the web: the stand-in for the search service
            from tres.ui.tests.fake_web import FakeWeb
            fake_web = FakeWeb().start()
        if name == "hub_page":                            # a second machine: the stand-in ssh of check_hub
            from tres.ui.hub import Hub
            from tres.ui.tests.check_hub import STAND_IN
            state = Path(tmp, "far-state")
            (state / "home").mkdir(parents=True)
            (state / "up").write_text("")
            ssh = Path(tmp, "ssh")
            ssh.write_text(STAND_IN.replace("__STATE__", str(state)))
            ssh.chmod(0o755)
            pbs_env = {"TRES_PUSH_SSH": f"{ssh} {{host}}", "TRES_PUSH_CHECK": f"{ssh} -O check {{host}}",
                       "UNO_AMPL_BIN": str(fake_bin(Path(tmp, "bin-new")))}      # the UNO new pools link (a send)
            os.environ["TRES_POOL_REGISTRY"] = str(state / "registry")
            make_fixture_pool(Path(tmp, "far"))
            os.environ["TRES_POOL_REGISTRY"] = str(Path(tmp, "registry"))
            hub = Hub({"far": {"ssh_host": "far.example", "checkout": str(REPO_ROOT), "python": sys.executable,
                               "login_shell": False, "socket": str(Path(tmp, "far-sock", "mc.sock")), "public_port": 8813,
                               "pools_dirs": [str(Path(tmp, "far"))], "local_socket_dir": str(Path(tmp, "hubsock")),
                               "backoff": 0}})
            far_home = state / "home"

            def far_down():
                (state / "up").unlink(missing_ok=True)
                hub.links["far"].token = None
                hub.links["far"].local_sock.unlink(missing_ok=True)

            def far_up():
                (state / "up").write_text("")
        saved_env = {k: os.environ.get(k) for k in pbs_env}
        os.environ.update(pbs_env)
        if pbs_env and hub is None:
            threading.Thread(target=ticker, daemon=True).start()
        try:
            pool = make_fixture_pool(Path(tmp, "fx"))
            server = TestServer(pool=str(pool.root), new_pools_dir=str(Path(tmp, "new-pools")),
                                pbs={"account": "acct", "queue": "debug", "select": "1:ncpus=4", "cores": 2,
                                     "walltime": "00:10:00", "max_jobs": 2, "node_hour_cap": 5,
                                     "node_hour_cap_total": 50} if pbs_env and hub is None else None, hub=hub)
            if fake_web is not None:
                server.cfg.web.base = fake_web.base
            Path(tmp, "new-pools").mkdir()
            free, real_list = threading.Event(), server.cfg.pools.list      # the pool list, held back by a check
            free.set()
            server.cfg.pools.list = lambda: (free.wait(15), real_list())[1]

            def live_more():                                                 # the running solve goes on
                with open(pool.path("live.d", LIVE_FILE + ".log"), "a") as fh:
                    fh.writelines(f"iteration {k} of the fake solve\n" for k in range(60))
            server.httpd.hooks = {"new-pool": new_pool, "hold-pools": free.clear, "free-pools": free.set, "live-more": live_more,
                                  "runner-gone": lambda: pool.path("status.d", "fixnode.777.json").unlink(missing_ok=True)}
            if hub is not None:
                server.httpd.hooks.update({"far-down": far_down, "far-up": far_up})
            try:
                c = run_page(chrome, server, name)
            finally:
                server.stop()
        finally:
            stop_pbs.set()
            if fake_web is not None:
                fake_web.stop()
            if hub is not None:
                hub.close()
                subprocess.run([sys.executable, "-m", "tres.ui.serve", "--stop"], cwd=REPO_ROOT,
                               env={**os.environ, "HOME": str(far_home)}, capture_output=True, timeout=60)
            for k, v in saved_env.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v
            os.environ["TRES_POOL_REGISTRY"] = saved
        want = {"mission_control": "page", "queue": "page", "agent_pools": "agent"}.get(name)
        if want:                                  # the pages that change the order
            hist = Priority(pool).history()
            c(f"the page's order changes reached the pool, as the {want}'s",
              len(hist) >= 1 and all(h["via"] == want for h in hist), hist)
    return c


def run_file_open(chrome: str) -> Checks:
    """The generated page opened from disk: it draws, with no errors and no agent features."""
    c = Checks("static")
    with chrome_profile() as profile:
        p = subprocess.run(chrome_cmd(chrome, profile, "--allow-file-access-from-files", "--dump-dom",
                                      "--virtual-time-budget=4000", PAGE_FILE.as_uri()),
                           capture_output=True, text=True, errors="replace", timeout=120)
    dom = p.stdout
    m = re.search(r'id="subtitle"[^>]*>([^<]*)<', dom)
    c("subtitle filled", m and m.group(1).startswith("UNO "), m.group(1) if m else dom[:200])
    c("nodes drawn", dom.count('class="node ') > 100, dom.count('class="node '))
    home = re.search(r'<section[^>]*data-tab-view="home"[^>]*>', dom)
    graph = re.search(r'<section[^>]*data-tab-view="graph"[^>]*>', dom)
    c("opens on Mission Control, the graph tab behind it", home and "hidden" not in home.group(0)
      and graph and "hidden" in graph.group(0), [home and home.group(0), graph and graph.group(0)])
    dock = re.search(r'<section[^>]*id="chat"[^>]*>', dom)
    c("no chat without the helper", dock and "hidden" in dock.group(0), dock.group(0) if dock else "no chat section")
    errs = [l for l in p.stderr.splitlines() if CONSOLE_ERROR.search(l)]
    c("no console errors", not errs, errs[:5])
    return c


# --------------------------------------------------------------------------- #
def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Run the option-graph checks.")
    ap.add_argument("--only", help="comma-separated groups")
    ap.add_argument("--list", action="store_true", help="list the groups")
    ap.add_argument("--chrome", help="path to Chrome / Chromium")
    args = ap.parse_args(argv)
    if args.list:
        for name, kind in GROUPS:
            print(f"{name:12} {kind}")
        return 0
    only = set(args.only.split(",")) if args.only else None
    unknown = (only or set()) - {n for n, _ in GROUPS}
    if unknown:
        print(f"unknown group(s): {', '.join(sorted(unknown))}", file=sys.stderr)
        return 2
    chrome = args.chrome or find_chrome()
    results: list[Checks] = []
    server = None
    t0 = time.monotonic()
    try:
        for name, kind in GROUPS:
            if only and name not in only:
                continue
            if kind == "py":
                mod = importlib.import_module(CHECK_MODULES[name])
                results.append(mod.run({}))
            elif not chrome:
                results.append(Checks(name).skip("no Chrome found (google-chrome / chromium); pass --chrome PATH"))
            elif kind == "file":
                results.append(run_file_open(chrome))
            elif kind == "live":
                results.append(run_live(chrome, name))
            elif kind == "setup":
                results.append(run_setup(chrome, name))
            elif kind == "mission":
                results.append(run_mission(chrome, name))
            else:
                server = server or TestServer()
                results.append(run_page(chrome, server, name))
            print(results[-1].report(), flush=True)
    finally:
        if server:
            server.stop()
    failed = sum(r.failed for r in results)
    total = sum(len(r.results) for r in results)
    print(f"\n{total - failed}/{total} checks passed in {time.monotonic() - t0:.0f} s"
          + (f"; {sum(1 for r in results if r.skipped)} group(s) skipped" if any(r.skipped for r in results) else ""))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
