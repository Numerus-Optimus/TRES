"""Checks of Mission Control's server side: python -m tres.ui.tests.run --only mission

The /api/pool/* endpoints against a fixture pool, the helper on a Unix socket (Host check on the
forwarded port, modes, one server per socket), and running in the background (--ensure,
--restart, --stop, with HOME in a temporary folder so ~/.tres is not touched).
"""
from __future__ import annotations

import http.client
import json
import os
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

from tres.core.tests.fixtures import LIVE_FILE, make_fixture_pool
from tres.ui import serve
from tres.ui.tests.common import Checks, free_port, main_for

REPO = Path(__file__).resolve().parents[3]


class UnixConn(http.client.HTTPConnection):
    def __init__(self, path, **kw):
        super().__init__("localhost", **kw)
        self.path_ = str(path)

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(10)
        self.sock.connect(self.path_)


def call(conn_factory, host, token, method, path, body=None):
    c = conn_factory()
    headers = {"Host": host}
    if token:
        headers["X-TRES-Token"] = token
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
    c.request(method, path, body=data, headers=headers)
    r = c.getresponse()
    raw = r.read()
    c.close()
    try:
        return r.status, json.loads(raw)
    except ValueError:
        return r.status, raw.decode(errors="replace")


def run(ctx) -> Checks:
    c = Checks("mission")
    with tempfile.TemporaryDirectory(prefix="tres-mission-") as tmp:
        tmp = Path(tmp)
        pool = make_fixture_pool(tmp / "fx")

        # ---- the pool API over TCP ----
        port = free_port()
        cfg = serve.Config(token="tok-123", port=port, uno=serve.UnoRepo(None, None),
                           llm=serve.ModelApi(None, None), quiet=True, llm_disabled=True,
                           pool=str(pool.root))
        httpd = serve.make_server(cfg)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        tcp = lambda: http.client.HTTPConnection("127.0.0.1", port, timeout=10)
        host = f"127.0.0.1:{port}"
        api = lambda m, p, b=None, tok="tok-123": call(tcp, host, tok, m, p, b)
        try:
            st, d = api("GET", "/api/pool/status")
            c("status: counts and runners", st == 200 and d["done"] == 5 and d["attempts"] == 9
              and any(r["runner"] == "fixnode.777" for r in d["runners"]), (st, d if st != 200 else d["done"]))
            st, _ = api("GET", "/api/pool/status", tok="")
            c("no token: 401", st == 401)
            st, d = api("GET", "/api/health")
            c("health names the pool", st == 200 and d.get("pool") == str(pool.root))
            st, d = api("GET", "/api/pool/events")
            c("events", st == 200 and any(e["event"] == "idle" for e in d["events"]))
            st, d = api("GET", "/api/pool/running")
            c("running solves, with their live file", st == 200 and d["running"]
              and d["running"][0]["file"] == LIVE_FILE, d)
            st, d = api("GET", f"/api/pool/tail?file={LIVE_FILE}&offset=0")
            c("tail: the live output and an offset", st == 200 and " OPT " in d["text"] and d["offset"] > 0
              and not d["finished"], d)
            off = d["offset"]
            with open(pool.path("live.d", LIVE_FILE + ".log"), "a") as fh:
                fh.write(" 4       OPT    2.0e-01\n# --- solved\n")
            st, d = api("GET", f"/api/pool/tail?file={LIVE_FILE}&offset={off}")
            c("tail from an offset: only the new lines, and the end of the solve", st == 200
              and d["text"].startswith(" 4 ") and d["finished"], d)
            for bad in ("../../etc/passwd", "fixnode.777/../x", "a/slot-1"):
                st, _ = api("GET", f"/api/pool/tail?file={bad}")
                c(f"tail refuses {bad!r}", st == 400)
            first = pool.work().done
            att = next(iter(first))
            st, d = api("GET", f"/api/pool/log?attempt={att[:12]}")
            c("log: an archived solve's output", st == 200 and "Optimization status" in d["logs"][0]["text"])
            st, d = api("GET", "/api/pool/list?limit=3")
            c("list: what runs next", st == 200 and len(d["pending"]) == 3)
            st, d = api("GET", "/api/pool/reports")
            c("reports", st == 200 and d["reports"] and d["reports"][0]["name"] == "fx")
            r0 = d["reports"][0]
            st, d = api("GET", f"/api/pool/report?name={r0['name']}&stamp={r0['stamp']}")
            c("a report's ranking", st == 200 and d["markdown"].startswith("# Report: fx"))
            st, d = api("GET", "/api/pool/report?name=../x&stamp=1")
            c("report refuses a bad name", st == 400)
            st, d = api("POST", "/api/pool/priority", {"op": "first", "selector": {"tags": ["fx"]}, "name": "fx first"})
            c("POST priority: a new version", st == 200 and d["version"] == 1, d)
            st, d = api("POST", "/api/pool/priority", {"op": "first", "selector": {"bogus": 1}})
            c("POST priority: a bad selector is refused", st == 400, d)
            st, d = api("POST", "/api/pool/priority", {"op": "rm -rf"})
            c("POST priority: an unknown op is refused", st == 400)
            st, d = api("POST", "/api/pool/priority", {"op": "pause"})
            st2, h = api("GET", "/api/pool/history")
            c("history shows Mission Control's changes", st == 200 and st2 == 200
              and [x["via"] for x in h["history"]] == ["mission-control", "mission-control"], h)
            st, d = api("POST", "/api/pool/add", {"problem_set": "../../etc/x.json", "configs": "all", "tag": "t"})
            c("POST add: only problems/sets/*.json", st == 400)
            st, d = api("POST", "/api/pool/add", {"problem_set": "problems/sets/hs_model_all.json",
                                                  "configs": "all", "tag": "bad tag!"})
            c("POST add: a tag is checked", st == 400)
            st, d = api("GET", "/api/pool/sets")
            c("problem sets for the add form", st == 200 and "problems/sets/hs_model_all.json" in d["sets"])
        finally:
            httpd.shutdown()
            httpd.server_close()

        # ---- on a Unix socket ----
        sock = tmp / "sockdir" / "mc.sock"
        cfg = serve.Config(token="tok-u", port=0, uno=serve.UnoRepo(None, None),
                           llm=serve.ModelApi(None, None), quiet=True, llm_disabled=True,
                           public_port=8800, pool=str(pool.root))
        httpd = serve.make_server(cfg, socket_path=sock)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        try:
            uconn = lambda: UnixConn(sock, timeout=10)
            st, d = call(uconn, "127.0.0.1:8800", "tok-u", "GET", "/api/pool/status")
            c("socket: answers with the forwarded port as Host", st == 200 and d["done"] == 5)
            st, _ = call(uconn, "127.0.0.1:8765", "tok-u", "GET", "/api/pool/status")
            c("socket: another Host is refused", st == 403)
            st, page = call(uconn, "localhost:8800", None, "GET", "/")
            c("socket: the page itself", st == 200 and "Mission Control" in str(page))
            c("socket file mode 600, its folder 700",
              stat.S_IMODE(sock.stat().st_mode) == 0o600 and stat.S_IMODE(sock.parent.stat().st_mode) == 0o700)
            try:
                serve.make_server(cfg, socket_path=sock)
                c("a second helper on the same socket is refused", False)
            except OSError as exc:
                c("a second helper on the same socket is refused", "already listens" in str(exc))
        finally:
            httpd.shutdown()
            httpd.server_close()

        # ---- in the background ----
        home = tmp / "home"
        home.mkdir()
        sock2 = tmp / "bg" / "mc.sock"
        env = {**os.environ, "HOME": str(home)}
        base = [sys.executable, "-m", "tres.ui.serve", "--no-llm", "--quiet", "--socket", str(sock2),
                "--public-port", "8811", "--pool", str(pool.root)]
        run_ = lambda *a: subprocess.run(base + list(a), cwd=REPO, env=env, capture_output=True,
                                         text=True, timeout=60)
        r1 = run_("--ensure")
        c("--ensure starts it in the background and prints the link", r1.returncode == 0
          and "started" in r1.stdout and "127.0.0.1:8811/?token=" in r1.stdout, r1.stdout + r1.stderr)
        tokf = next(home.joinpath(".tres").glob("mc.*.token"), None)
        c("the token file is mode 600 in ~/.tres (700)", tokf and stat.S_IMODE(tokf.stat().st_mode) == 0o600
          and stat.S_IMODE(home.joinpath(".tres").stat().st_mode) == 0o700)
        tok1 = tokf.read_text().strip() if tokf else ""
        r2 = run_("--ensure")
        c("--ensure again: already running, same link", r2.returncode == 0 and "running" in r2.stdout
          and tok1 in r2.stdout, r2.stdout)
        try:
            st, d = call(lambda: UnixConn(sock2, timeout=10), "127.0.0.1:8811", tok1, "GET", "/api/pool/status")
        except OSError as exc:
            st, d = None, str(exc)
        logs = "".join(f.read_text()[-600:] for f in home.joinpath(".tres").glob("mc.*.log"))
        c("the background helper answers", st == 200, (st, r1.stdout, r2.stdout, logs))
        r3 = run_("--restart")
        tok2 = tokf.read_text().strip() if tokf else ""
        c("--restart: a new process and a new token", r3.returncode == 0 and tok2 and tok2 != tok1, r3.stdout)
        r4 = subprocess.run([sys.executable, "-m", "tres.ui.serve", "--stop"], cwd=REPO, env=env,
                            capture_output=True, text=True, timeout=60)
        time.sleep(0.5)
        c("--stop: stopped, socket, pid file and token gone; the log (it holds the link) is 600",
          "stopped" in r4.stdout and not sock2.exists()
          and not list(home.joinpath(".tres").glob("mc.*.pid"))
          and not list(home.joinpath(".tres").glob("mc.*.token"))
          and all(stat.S_IMODE(f.stat().st_mode) == 0o600 for f in home.joinpath(".tres").glob("mc.*.log")),
          (r4.stdout, sock2.exists(), sorted(f.name for f in home.joinpath(".tres").iterdir())))
        from tres.ui.serve import node_tag
        c("the files are named by host and boot (login nodes may share a host name)",
          tokf is not None and tokf.name == f"mc.{node_tag()}.token" and "-" in node_tag(),
          (tokf, node_tag()))
        other = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
        home.joinpath(".tres", f"mc.{node_tag()}.pid").write_text(f"{other.pid}\n")
        r5 = subprocess.run([sys.executable, "-m", "tres.ui.serve", "--stop"], cwd=REPO, env=env,
                            capture_output=True, text=True, timeout=60)
        c("--stop never signals a process that is not the helper (a stale or foreign pid file)",
          "not running" in r5.stdout and other.poll() is None, (r5.stdout, other.poll()))
        other.kill()
        other.wait()
    return c


if __name__ == "__main__":
    main_for(run)
