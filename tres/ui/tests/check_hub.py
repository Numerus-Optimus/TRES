"""Checks of the hub (tres/ui/hub.py): python -m tres.ui.tests.run --only hub

A second machine is simulated on this one: a stand-in ssh (TRES_PUSH_SSH / TRES_PUSH_CHECK) whose
`-O check` answers from a state file (the "connection" can close and open again), `-O forward -L
a:b` links a to b, `-O cancel` unlinks, and a command runs here with that machine's own HOME and
pool registry. The hub starts that machine's helper with --ensure --json (a real helper, on its own
socket), forwards to it, and the hub's helper serves both machines: one pool list, routes passed
on, the remote token never shown, an unreachable machine with its last known pools, a link that
comes back. Nothing leaves this machine (no real ssh).
"""
from __future__ import annotations

import http.client
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

from tres.core.pool import pool_key
from tres.core.tests.fixtures import make_fixture_pool
from tres.ui import serve
from tres.ui.hub import Hub, Unreachable
from tres.ui.tests.check_mission import call
from tres.ui.tests.common import Checks, free_port, main_for

REPO = Path(__file__).resolve().parents[3]

STAND_IN = """#!/bin/sh
# a stand-in for ssh (the hub checks): -O check/forward/cancel, or a command run here as "the remote"
STATE="__STATE__"
if [ "$1" = "-O" ]; then
  op=$2; shift 2
  case "$op" in
    check) [ -f "$STATE/up" ] && exit 0; echo "Control socket connect($STATE): No such file or directory" >&2; exit 255 ;;
    forward) spec=$2; a=${spec%%:*}; b=${spec#*:}; [ -f "$STATE/up" ] || exit 255; ln -sf "$b" "$a"; exit 0 ;;
    cancel) spec=$2; a=${spec%%:*}; rm -f "$a"; exit 0 ;;
  esac
  exit 1
fi
while [ $# -gt 0 ]; do case "$1" in -o) shift 2;; -*) shift;; *) break;; esac; done
shift
[ -f "$STATE/up" ] || { echo "connection closed" >&2; exit 255; }
exec env HOME="$STATE/home" TRES_POOL_REGISTRY="$STATE/registry" sh -c "$*"
"""


def run(ctx) -> Checks:
    c = Checks("hub")
    with tempfile.TemporaryDirectory(prefix="tres-hub-") as tmp:
        tmp = Path(tmp)
        state = tmp / "remote-state"
        (state / "home").mkdir(parents=True)
        ssh = tmp / "ssh"
        ssh.write_text(STAND_IN.replace("__STATE__", str(state)))
        ssh.chmod(0o755)
        saved = {k: os.environ.get(k) for k in ("TRES_PUSH_SSH", "TRES_PUSH_CHECK")}
        os.environ.update(TRES_PUSH_SSH=f"{ssh} {{host}}", TRES_PUSH_CHECK=f"{ssh} -O check {{host}}")
        (state / "up").write_text("")
        reg = os.environ["TRES_POOL_REGISTRY"]
        os.environ["TRES_POOL_REGISTRY"] = str(state / "registry")      # the far machine's pool, in its registry
        try:
            remote = make_fixture_pool(tmp / "remote")
        finally:
            os.environ["TRES_POOL_REGISTRY"] = reg
        local = make_fixture_pool(tmp / "local")
        machines = {"far": {"ssh_host": "far.example", "checkout": str(REPO), "python": sys.executable, "login_shell": False,
                            "socket": str(tmp / "far-sock" / "mc.sock"), "public_port": 8812,
                            "pools_dirs": [str(tmp / "remote")], "local_socket": str(tmp / "hubsock" / "hub-far.sock"),
                            "backoff": 0}}
        hub = Hub(machines, allow_remote=True)
        port = free_port()
        cfg = serve.Config(token="th", port=port, uno=serve.UnoRepo(None, None), llm=serve.ModelApi(None, None), quiet=True,
                           llm_disabled=True, pool=str(local.root), pool_roots=[], hub=hub)
        httpd = serve.make_server(cfg)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        conn = lambda: http.client.HTTPConnection("127.0.0.1", port, timeout=120)
        api = lambda m, p, b=None: call(conn, f"127.0.0.1:{port}", "th", m, p, b)
        try:
            t0 = time.time()
            st, d = api("GET", "/api/pools")
            far = [x for x in d.get("pools", []) if x.get("machine") == "far"]
            here = [x for x in d.get("pools", []) if x.get("machine") == "local"]
            c("one pool list: this machine's and the far machine's (its helper started by --ensure)", st == 200
              and pool_key(remote.root) in [x["key"] for x in far] and [x["key"] for x in here] == [pool_key(local.root)]
              and {"name": "far", "reachable": True} .items() <= next(m for m in d["machines"] if m["name"] == "far").items(),
              (st, d, round(time.time() - t0, 1)))
            c("…the far helper's state files are in the far HOME", list((state / "home" / ".tres").glob("mc.*.token")))
            key = pool_key(remote.root)
            st, o = api("GET", f"/api/m/far/pool/overview?pool={key}")
            c("a far pool's overview, through the hub", st == 200 and o["status"]["done"] == 5 and o["status"]["name"] == "fixture", st)
            st, d = api("POST", f"/api/m/far/pool/priority?pool={key}", {"op": "pause", "via": "page"})
            st2, h = api("GET", f"/api/m/far/pool/history?pool={key}")
            c("a change through the hub reaches the far pool, as the page's", st == 200 and h["history"][-1]["via"] == "page"
              and h["history"][-1]["change"] == "pause", (st, d, h))
            st, d = api("GET", "/api/m/far/library/sets")
            c("the far machine's library (its problem files)", st == 200 and any(s["name"] == "hs_model_all" for s in d["sets"]), st)
            st, d = api("POST", "/api/m/far/llm/chat", {"x": 1})
            c("other routes are not passed on", st == 403, (st, d))
            st, d = api("GET", "/api/m/nowhere/pool/status")
            c("an unknown machine: 404", st == 404, d)
            st, d = api("POST", "/api/hub/push-problems", {"machine": "nowhere", "paths": ["problems/HS_model/hs071.nl"]})
            st2, d2 = api("POST", "/api/hub/push-problems", {"machine": "far", "paths": []})
            c("push the missing problems: an unknown machine 404, no paths 400", st == 404 and st2 == 400, (d, d2))
            secret = hub.links["far"].token
            st, raw = api("GET", "/api/pools")
            st2, raw2 = api("GET", "/api/health")
            c("the far token is never in what the hub serves", secret and secret not in json.dumps(raw) and secret not in json.dumps(raw2))
            c("the forward is a socket path in a private folder", (tmp / "hubsock").stat().st_mode & 0o077 == 0)

            (state / "up").unlink()                                  # the ssh connection closes
            hub.links["far"].token = None
            (tmp / "hubsock" / "hub-far.sock").unlink(missing_ok=True)
            st, d = api("GET", "/api/pools")
            m = next(x for x in d["machines"] if x["name"] == "far")
            far = [x for x in d["pools"] if x.get("machine") == "far"]
            c("the connection closed: the far machine shows unreachable, with why and its last known pools", st == 200
              and not m["reachable"] and "closed" in m["error"] and far and far[0].get("unreachable"), d)
            st, d = api("GET", f"/api/m/far/pool/status?pool={key}")
            c("…and its routes answer 502 with the reason", st == 502 and "closed" in d.get("error", ""), (st, d))
            st, d = api("GET", "/api/pools")
            c("this machine's pools are unaffected", any(x["machine"] == "local" for x in d["pools"]))
            (state / "up").write_text("")                            # and opens again
            st, d = api("GET", "/api/pools")
            c("the connection back: the far machine reachable again", st == 200
              and next(x for x in d["machines"] if x["name"] == "far")["reachable"], d.get("machines"))
        finally:
            httpd.shutdown()
            httpd.server_close()
            hub.close()
            env = {**os.environ, "HOME": str(state / "home")}
            subprocess.run([sys.executable, "-m", "tres.ui.serve", "--stop"], cwd=REPO, env=env, capture_output=True, timeout=60)
            for k, v in saved.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v
        c("the far helper stopped at the end", not list((state / "home" / ".tres").glob("mc.*.pid")))
    return c


if __name__ == "__main__":
    main_for(run)
