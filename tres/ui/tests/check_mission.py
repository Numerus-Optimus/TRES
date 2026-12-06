"""Checks of Mission Control's server side: python -m tres.ui.tests.run --only mission

The /api/pool/* endpoints against a fixture pool, the helper on a Unix socket (Host check on the
forwarded port, modes, one server per socket), and running in the background (--ensure,
--restart, --stop, with HOME in a temporary folder so ~/.tres is not touched). Then the helper
and the runners started and stopped independently, in either order: the helper finds pools it
was not told about (the registry, a pools folder), notices runners that start or end after it,
and the runners never need it (no UI code loaded, they go on while it is down).
"""
from __future__ import annotations

import http.client
import json
import os
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

from tres.core.pool import Pool, node_name, pool_key, read_statuses, registry_dir
from tres.core.tests.check_pool import CFGS, cli, fake_bin, make_problems, start_runner, wait_for
from tres.core.tests.fixtures import LIVE_FILE, LIVE_RUNNER, make_fixture_pool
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
                           pool=str(pool.root), pool_roots=[])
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
            c("history shows the page's changes, with the user", st == 200 and st2 == 200
              and [x["via"] for x in h["history"]] == ["page", "page"] and h["history"][0]["user"], h)
            st, d = api("POST", "/api/pool/priority", {"op": "unpause", "via": "agent"})
            st2, h = api("GET", "/api/pool/history")
            c("an agent's change says so", st == 200 and h["history"][-1]["via"] == "agent", h["history"][-1])
            st, d = api("POST", "/api/pool/priority", {"op": "pause", "via": "Robert'); DROP"})
            c("a malformed via is refused", st == 400, d)
            st, d = api("GET", "/api/m/local/pool/status")
            st2, d2 = api("GET", "/api/m/improv/pool/status")
            c("/api/m/local/... is this helper's API; other machines are unknown here",
              st == 200 and d["done"] == 5 and st2 == 404 and "no machine" in d2.get("error", ""), (st, st2, d2))
            st, d = api("GET", "/api/pools")
            import getpass
            c("/api/pools names the machine, and who its helper runs as (the page's \"you\")", st == 200 and d["pools"][0]["machine"] == "local"
              and d["machines"] == [{"name": "local", "reachable": True, "user": getpass.getuser(), "host": node_name()}], d)
            st, d = api("GET", "/api/pool/overview?limit=3")
            c("overview: outcome counts and requests with their progress", st == 200
              and sum(d["outcomes"].values()) == 5 and d["requests"] and d["requests"][0]["solves"] == 9
              and d["requests"][0]["done"] == 5 and d["requests"][0]["tags"] == ["fx"] and len(d["next"]) == 3, d)
            st, d = api("POST", "/api/pool/add", {"problem_set": "../../etc/x.json", "configs": "all", "tag": "t"})
            c("POST add: only problems/sets/*.json", st == 400)
            st, d = api("POST", "/api/pool/add", {"problem_set": "problems/sets/hs_model_all.json",
                                                  "configs": "all", "tag": "bad tag!"})
            c("POST add: a tag is checked", st == 400)
            st, d = api("GET", "/api/pool/sets")
            c("problem sets for the add form", st == 200 and "problems/sets/hs_model_all.json" in d["sets"])
            one = {"problem_set": "problems/sets/hs_model_all.json", "configs": [{"preset": "ipopt"}],
                   "tag": "idem", "via": "agent", "client_key": "call_7"}
            if (REPO / "problems/HS_model/hs071.nl").is_file():
                st, d1 = api("POST", "/api/pool/add", one)
                st2, d2 = api("POST", "/api/pool/add", one)
                st3, r = api("GET", "/api/pool/requests")
                c("add: a repeated client_key returns the first answer and adds nothing",
                  st == 200 and st2 == 200 and d2.get("repeated") and d2["id"] == d1["id"]
                  and sum(1 for x in r["requests"] if x["tags"] == ["idem"]) == 1, (d1, d2))
                c("... and the request says who asked", [x["via"] for x in r["requests"] if x["tags"] == ["idem"]] == ["agent"]
                  and all(x["by"] for x in r["requests"]), r["requests"][-1])
            key = pool_key(pool.root)
            st, d = api("GET", "/api/pools")
            c("/api/pools: the helper's pool, running (the fixture's live runner), the default",
              st == 200 and d["default"] == key and [x["key"] for x in d["pools"]] == [key]
              and d["pools"][0]["state"] == "running" and d["pools"][0]["name"] == "fixture", d)
            st, d = api("GET", f"/api/pool/status?pool={key}")
            c("?pool=KEY reaches the same pool", st == 200 and d["done"] == 5)
            st, d = api("GET", "/api/pool/status?pool=0123456789ab")
            c("an unknown pool key is refused", st == 404, d)
            exited = [s["runner"] for s in read_statuses(pool) if s.get("state") == "exited"]
            st, d = api("POST", "/api/pool/runners-clear", {"via": "page"})
            st2, s2 = api("GET", "/api/pool/status")
            c("runners-clear: exited runners leave the table, the live one stays, how many were cleared",
              st == 200 and exited and sorted(d["cleared"]) == sorted(exited) and s2["cleared"] == len(exited)
              and [r["runner"] for r in s2["runners"]] == [LIVE_RUNNER], (d, s2.get("runners")))
            st, d = api("GET", "/api/pools")
            c("…the pool list still shows it as run (its runners cleared from view, not forgotten)",
              st == 200 and d["pools"][0]["state"] == "running" and d["pools"][0]["runners"] == len(exited) + 1, d)
            st, d = api("POST", "/api/pool/import-work", {"bundle": "not base64!", "via": "page"})
            st2, d2 = api("POST", "/api/pool/import-work", {"bundle": "aGVsbG8=", "check": True, "via": "page"})
            c("import-work refuses what is not a work bundle", st == 400 and st2 == 400, (d, d2))
            st, d = api("POST", "/api/pool/sent", {"to": {"machine": "far"}, "via": "page"})
            c("a sent record needs the target in full", st == 400, d)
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

        # --ensure --json (what a hub reads), --status, and --idle-exit
        r6 = run_("--ensure", "--json", "--idle-exit", "2")
        try:
            info = json.loads(r6.stdout.strip().splitlines()[-1])
        except (ValueError, IndexError):
            info = {}
        c("--ensure --json: one JSON line with the socket, the token, the node and the commit",
          r6.returncode == 0 and info.get("socket") == str(sock2) and len(info.get("token", "")) > 20
          and info.get("node_tag") == node_tag() and info.get("state") == "started" and "commit" in info,
          r6.stdout + r6.stderr)
        r7 = subprocess.run([sys.executable, "-m", "tres.ui.serve", "--status"], cwd=REPO, env=env,
                            capture_output=True, text=True, timeout=60)
        c("--status: this node's helper is running", r7.returncode == 0
          and f"{node_tag()} (this node): running" in r7.stdout, r7.stdout)
        gone = wait_for(lambda: not home.joinpath(".tres", f"mc.{node_tag()}.pid").exists(), 15)
        c("--idle-exit: a helper nobody asks anything exits by itself, and its token goes with it",
          gone and not home.joinpath(".tres", f"mc.{node_tag()}.token").exists() and not sock2.exists(),
          sorted(f.name for f in home.joinpath(".tres").iterdir()))

        independence(c, tmp)
        back_compat(c, tmp)
        snapshot_counts(c, tmp)
        signals(c, tmp)
    return c


def signals(c: Checks, tmp: Path) -> None:
    """A helper in the foreground stops cleanly on SIGTERM, and on SIGINT even when it was started
    with SIGINT ignored (setsid nohup ... &): its socket goes with it."""
    import signal as _signal
    for sig, ignore in ((_signal.SIGTERM, False), (_signal.SIGINT, True)):
        sock = tmp / f"sig-{sig}" / "mc.sock"
        p = subprocess.Popen([sys.executable, "-m", "tres.ui.serve", "--no-llm", "--quiet", "--socket", str(sock),
                              "--public-port", "8816"], cwd=REPO, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                             preexec_fn=(lambda: _signal.signal(_signal.SIGINT, _signal.SIG_IGN)) if ignore else None)
        up = wait_for(lambda: sock.exists(), 30, 0.1)
        p.send_signal(sig)
        try:
            code = p.wait(15)
        except subprocess.TimeoutExpired:
            p.kill()
            code = None
        c(f"a helper stops cleanly on {sig.name}{' (started with SIGINT ignored)' if ignore else ''}, its socket removed",
          up and code == 0 and not sock.exists(), (up, code, sock.exists()))


def snapshot_counts(c: Checks, tmp: Path) -> None:
    """A pool the helper has not read is listed with its last runner's counts, marked as a snapshot;
    once the order changes after it, as counted before later changes."""
    from tres.core.priority import Priority, op_park
    from tres.ui.pool_api import PoolIndex
    pool = make_fixture_pool(tmp / "snap")
    before = PoolIndex.summary(pool_key(pool.root), str(pool.root))
    Priority(pool).apply(op_park({"tags": ["fx"]}), via="page", change="park fx")
    after = PoolIndex.summary(pool_key(pool.root), str(pool.root))
    c("the pool list's counts before a read: the last runner's (a snapshot), marked stale once the order changes after it",
      before["counts"] == "snapshot" and before["counts_stale"] is False and after["counts_stale"] is True, (before, after))


def back_compat(c: Checks, tmp: Path) -> None:
    """A pool written before the front end's changes still reads: no "share" in pool.json, no
    "via" in its requests, order versions made "via mission-control"."""
    from tres.core.priority import Priority, op_first
    old = make_fixture_pool(tmp / "old")
    meta = json.loads(old.path("pool.json").read_text())
    meta.pop("share", None)
    old.path("pool.json").write_text(json.dumps(meta))
    for f in old.path("requests.d").glob("*.json"):
        r = json.loads(f.read_text())
        r.pop("via", None)
        r["by"] = "mission-control"
        f.write_text(json.dumps(r))
    Priority(old).apply(op_first({"tags": ["fx"]}), via="mission-control", change="first fx")
    api, stop = helper(pool=str(old.root))
    try:
        st, d = api("GET", "/api/pool/overview")
        st2, r = api("GET", "/api/pool/requests")
        st3, h = api("GET", "/api/pool/history")
        c("a pool from before (no share, no via, via mission-control) still reads",
          st == 200 and d["status"]["done"] == 5 and not old.shared and st2 == 200 and r["requests"][0]["via"] is None
          and r["requests"][0]["by"] == "mission-control" and st3 == 200 and h["history"][-1]["via"] == "mission-control",
          (st, st2, st3, r, h))
    finally:
        stop()


def helper(pool=None, roots=()):
    """A helper in this process on a free port; returns (api, stop)."""
    port = free_port()
    cfg = serve.Config(token="tok-i", port=port, uno=serve.UnoRepo(None, None), llm=serve.ModelApi(None, None),
                       quiet=True, llm_disabled=True, pool=pool, pool_roots=list(roots))
    httpd = serve.make_server(cfg)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    conn = lambda: http.client.HTTPConnection("127.0.0.1", port, timeout=10)

    def stop():
        httpd.shutdown()
        httpd.server_close()
    return (lambda m, p, b=None: call(conn, f"127.0.0.1:{port}", "tok-i", m, p, b)), stop


def independence(c: Checks, tmp: Path) -> None:
    """The helper and the runners need nothing from each other, in either order."""
    code = ("import sys, tres.core.pool, tres.core.dispatch, tres.core.claims, tres.core.priority, "
            "tres.core.report, tres.core.run, tres.core.pool_cli; "
            "print(sorted(m for m in sys.modules if m.startswith(('tres.ui', 'agents'))))")
    r = subprocess.run([sys.executable, "-c", code], cwd=REPO, capture_output=True, text=True, timeout=60)
    c("the runner side loads no UI or agent code", r.returncode == 0 and r.stdout.strip() == "[]",
      r.stdout + r.stderr)

    saved = os.environ["TRES_POOL_REGISTRY"]
    os.environ["TRES_POOL_REGISTRY"] = str(tmp / "registry")       # a fresh, empty registry
    procs = []
    try:
        here = tmp / "pools-here"                                     # a pools folder the helper scans
        here.mkdir()
        api, stop = helper(roots=[here])
        st, d = api("GET", "/api/pools")
        c("a helper started first, with no pool anywhere: no pools, no default",
          st == 200 and d["pools"] == [] and d["default"] is None, d)
        st, d = api("GET", "/api/pool/status")
        c("... and /api/pool/* says no pool was found yet", st == 404 and "no pool" in d.get("error", ""), d)
        st, d = api("GET", "/api/health")
        c("... while the rest of the helper works", st == 200 and d["ok"], d)

        # a pool far from anything the helper was told about, and a runner on it, started after the helper
        binp = fake_bin(tmp / "ibin")
        probs = make_problems(tmp / "iprobs", ["q1", "q2", "q3"])
        far = tmp / "elsewhere" / "deep" / "far-away"
        r = cli("init", far, "--uno-bin", binp, "--seed", 3)
        c("pool init announces the pool in the registry", r.returncode == 0
          and (registry_dir() / f"{pool_key(far)}.json").is_file(), r.stdout + r.stderr)
        Pool(far).add_request(probs, CFGS, tags=["i"])
        key = pool_key(far)
        st, d = api("GET", "/api/pools")
        c("the helper finds it at once (not run yet)", st == 200
          and [(x["key"], x["state"], x["name"]) for x in d["pools"]] == [(key, "not run yet", "far-away")]
          and d["default"] == key, d)
        slow = {"FAKE_UNO_SLEEP": "0.15"}
        procs.append(start_runner(far, "--cores", 2, "--poll", 0.2, env=slow))
        ok = wait_for(lambda: api("GET", "/api/pools")[1]["pools"][0]["state"] == "running", 20)
        st, d = api("GET", "/api/pools")
        c("a runner started after the helper: the pool shows as running", ok and d["pools"][0]["alive"] == 1, d)
        st, d = api("GET", f"/api/pool/status?pool={key}")
        c("... and its status through the pool API", st == 200 and d["alive"] == 1 and d["name"] == "far-away", d)

        stop()                                                        # the helper goes away; the runner goes on
        done = lambda: len(Pool(far).work().done)
        n0 = done()
        alive = procs[0].poll() is None
        c("with the helper stopped the runner goes on solving", alive and wait_for(lambda: done() > n0, 20),
          (n0, done(), procs[0].poll()))
        api, stop = helper(roots=[here])                              # a new helper, told nothing
        st, d = api("GET", "/api/pools")
        c("a helper started while a pool runs finds it running (from the registry)",
          st == 200 and d["default"] == key and d["pools"][0]["state"] == "running", d)

        # a pool in the scanned folder, never announced (made with another registry)
        os.environ["TRES_POOL_REGISTRY"] = str(tmp / "registry-other")
        r = cli("init", here / "local", "--uno-bin", binp, "--seed", 4)
        os.environ["TRES_POOL_REGISTRY"] = str(tmp / "registry")
        st, d = api("GET", "/api/pools")
        keys = [x["key"] for x in d["pools"]]
        c("a pool in a pools folder is found without the registry; running pools are listed first",
          r.returncode == 0 and keys == [key, pool_key(here / "local")], (r.stderr, d))

        # a registered pool that was deleted since, and a broken entry: left out
        gone = tmp / "gone"
        Pool.init(gone, uno_bin=binp, seed=5)
        shutil.rmtree(gone)
        (registry_dir() / "broken.json").write_text("{not json")
        st, d = api("GET", "/api/pools")
        c("a deleted pool and a broken registry entry are left out", st == 200 and len(d["pools"]) == 2, d)
        st, d = api("GET", f"/api/pool/status?pool={pool_key(gone)}")
        c("... and cannot be reached", st == 404, d)

        ok = wait_for(lambda: procs[0].poll() is not None, 60)
        st, d = api("GET", "/api/pools")
        x = next((x for x in d["pools"] if x["key"] == key), {})
        c("the runner ends by itself: the pool shows as stopped, all done",
          ok and x.get("state") == "stopped" and x.get("alive") == 0 and x.get("pending") == 0
          and x.get("done") == 3 * len(CFGS), x)

        # a pool made before the registry (no entry): its next runner announces it
        (registry_dir() / f"{key}.json").unlink()
        st, d = api("GET", "/api/pools")
        missing = key not in [x["key"] for x in d["pools"]]
        r = cli("run", far, "--cores", 1, "--poll", 0.2, "--quiet")
        st, d = api("GET", "/api/pools")
        c("a pool without an entry is announced again by the next runner on it",
          missing and r.returncode == 0 and key in [x["key"] for x in d["pools"]], (missing, r.stdout, d))
        stop()
    finally:
        for pr in procs:
            if pr.poll() is None:
                pr.kill()
                pr.wait()
        os.environ["TRES_POOL_REGISTRY"] = saved


if __name__ == "__main__":
    main_for(run)
