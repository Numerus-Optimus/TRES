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

from tres.core.pool import Pool, node_name, pool_key
from tres.core.tests.check_pool import CFGS, fake_bin, make_problems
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
        saved = {k: os.environ.get(k) for k in ("TRES_PUSH_SSH", "TRES_PUSH_CHECK", "UNO_AMPL_BIN")}
        os.environ.update(TRES_PUSH_SSH=f"{ssh} {{host}}", TRES_PUSH_CHECK=f"{ssh} -O check {{host}}",
                          UNO_AMPL_BIN=str(fake_bin(tmp / "bin-new")))      # the UNO new pools link, on both machines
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
                            "pools_dirs": [str(tmp / "remote")], "local_socket_dir": str(tmp / "hubsock"),
                            "backoff": 0}}
        hub = Hub(machines, allow_remote=True)
        port = free_port()
        cfg = serve.Config(token="th", port=port, uno=serve.UnoRepo(None, None), llm=serve.ModelApi(None, None), quiet=True,
                           llm_disabled=True, pool=str(local.root), pool_roots=[], new_pools_dir=str(tmp / "local-new"), hub=hub)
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
            import getpass
            c("…and the far machine says who its helper runs as (the page's \"you\" there)",
              next(m for m in d["machines"] if m["name"] == "far").get("user") == getpass.getuser(), d["machines"])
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
            send_checks(c, api, tmp, local, remote, state)
            two_hubs_checks(c, api, tmp, machines, hub)
            far_pools_checks(c, api)

            (state / "up").unlink()                                  # the ssh connection closes
            hub.links["far"].token = None
            hub.links["far"].local_sock.unlink(missing_ok=True)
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
        collaborator(c, tmp, ssh, state, remote)
    return c


def far_pools_checks(c: Checks, api) -> None:
    """Managing pools on the far machine: made there, described there, deleted and brought back."""
    st, d = api("GET", "/api/pools")
    m = next(x for x in d["machines"] if x["name"] == "far")
    far = [x for x in d["pools"] if x["machine"] == "far"]
    c("a far machine's pools carry their status and counts; it says whether it runs PBS jobs", far and all(x.get("status") and x.get("tally") for x in far)
      and m["pbs"] is bool(serve.pbs_settings()) and {"pool-cards", "pool-trash"} <= set(m["features"]), (m, [x.get("status") for x in far]))
    st, made = api("POST", "/api/m/far/pools", {"name": "far-new", "via": "page"})
    listed = lambda: next((x for x in api("GET", "/api/pools")[1]["pools"] if x["machine"] == "far" and x["name"] == "far-new"), None)
    x = listed()
    c("a pool made on the far machine: listed there, empty", st == 200 and x and x["status"] == "empty" and x["key"] == made["key"], (st, made, x))
    st, d = api("POST", "/api/m/far/pools/trash", {"key": made.get("key"), "name": "far-new", "via": "page"})
    gone = listed() is None and not Path(made["path"]).exists()
    c("…deleted there: in that machine's trash", st == 200 and gone and Path(d["path"]).is_dir(), (st, d, gone))
    st, d = api("POST", "/api/m/far/pools/restore", {"trash": d.get("trash"), "via": "page"})
    c("…and brought back", st == 200 and listed() and Path(made["path"]).is_dir(), (st, d))
    api("POST", "/api/m/far/pools/trash", {"key": made.get("key"), "name": "far-new", "via": "page"})


def two_hubs_checks(c: Checks, api, tmp: Path, machines: dict, hub: Hub) -> None:
    """Two helpers on one machine (two Mission Control servers) link the same far machine: each has
    its own forward, one closing leaves the other's, and a hub that died without closing has its
    forward cancelled and removed by the next one (another machine's, a live hub's and the older
    hub-<machine>.sock name are left alone)."""
    mine = hub.links["far"].local_sock
    dead = subprocess.Popen(["true"])
    dead.wait()
    sock = tmp / "hubsock"
    left = {"dead": sock / f"hub-{dead.pid}-0-far.sock", "other": sock / f"hub-{dead.pid}-0-elsewhere.sock",
            "live": sock / f"hub-{os.getpid()}-999-far.sock", "older": sock / "hub-far.sock"}
    for p in left.values():
        p.symlink_to(tmp / "far-sock" / "mc.sock")
    hub2 = Hub(machines, allow_remote=True)
    try:
        st, data = hub2.links["far"].request("GET", "/api/pools")
        theirs = hub2.links["far"].local_sock
        c("two hubs on one machine: each its own forward to the far machine", st == 200 and theirs != mine
          and theirs.exists() and mine.exists() and mine.parent == theirs.parent, (st, mine.name, theirs.name))
        c("…a dead hub's forward is cancelled and removed; another machine's, a live hub's and the older name stay",
          not left["dead"].is_symlink() and all(left[k].is_symlink() for k in ("other", "live", "older")),
          {k: p.is_symlink() for k, p in left.items()})
    finally:
        hub2.close()
    token = hub.links["far"].token
    c("…one closing leaves the other's forward", mine.exists() and not theirs.exists(), (mine.exists(), theirs.exists()))
    st, d = api("GET", "/api/pools")
    c("…which still answers, with no new link", st == 200 and hub.links["far"].token == token
      and next(m for m in d["machines"] if m["name"] == "far")["reachable"], d.get("machines"))
    for p in left.values():
        p.unlink(missing_ok=True)


def send_checks(c: Checks, api, tmp: Path, local, remote, state: Path) -> None:
    """Build here, run there (tres/ui/send.py): a pool's work sent to the far machine and back."""
    lkey, fkey = pool_key(local.root), pool_key(remote.root)
    st, d = api("POST", "/api/hub/send-pool", {"pool": f"local:{lkey}", "to": "far", "via": "page"})
    c("send: a pool here to the far machine, a new pool there with its work and its plan", st == 200 and d.get("created")
      and d["machine"] == "far" and d["requests"] == 1 and d["order"] == "copied" and d["name"] == "fixture"
      and Path(d["path"]).parent == tmp / "remote", (st, d))
    tkey = d.get("key")
    st, o = api("GET", f"/api/m/far/pool/overview?pool={tkey}")
    rec = (o.get("status", {}).get("received") or [{}])[-1]
    c("…there: the requests, nothing done, and where they came from (this machine, by name)", st == 200
      and o["status"]["attempts"] == len(local.work().attempts) and o["status"]["done"] == 0
      and rec.get("from", {}).get("machine") == node_name() and rec["from"].get("key") == lkey, (st, rec))
    st, o = api("GET", f"/api/pool/overview?pool={lkey}")
    sent = (o.get("status", {}).get("sent") or [{}])[-1]
    c("…here: the pool stays, marked sent", st == 200 and sent.get("to", {}).get("machine") == "far"
      and sent["to"].get("key") == tkey and o["status"]["attempts"] > 0, sent)
    c("…and its events say so on both sides", any(e.get("event") == "sent" for e in o.get("events", []))
      and any(e.get("event") == "received" for e in api("GET", f"/api/m/far/pool/events?pool={tkey}")[1].get("events", [])))
    if sent.get("to"):                                   # (never start a runner if the send failed)
        st, d = api("POST", f"/api/pool/runner-start?pool={lkey}", {"cores": 1, "via": "page"})
    else:
        st, d = None, {}
    c("a runner here on a pool sent elsewhere: asked first (anyway), not started", st == 409
      and "sent to far" in d.get("error", "") and "anyway" in d["error"], (st, d))
    api("POST", f"/api/m/far/pool/priority?pool={tkey}", {"op": "first", "selector": {"tags": ["fx"]}, "via": "page"})
    v_there = (api("GET", f"/api/m/far/pool/priority?pool={tkey}")[1].get("current") or {}).get("version")
    local.add_request(make_problems(tmp / "probs-more", ["m4"]), CFGS, tags=["more"])
    st, d = api("POST", "/api/hub/send-pool", {"pool": f"local:{lkey}", "to": "far", "via": "agent"})
    cur = api("GET", f"/api/m/far/pool/priority?pool={tkey}")[1].get("current") or {}
    c("sent again: into the same pool, only the new request, the order there kept", st == 200 and not d.get("created")
      and d["key"] == tkey and d["requests"] == 1 and d["already"] == 1 and d["order"] == "kept"
      and cur["version"] == v_there, (st, d, cur.get("version"), v_there))
    st, d = api("POST", "/api/hub/send-pool", {"pool": f"local:{lkey}", "to": "far", "name": "pool", "via": "page"})
    c("a name taken there by a pool with other work: refused", st == 409 and "another name" in d.get("error", ""), (st, d))
    st, d = api("POST", "/api/hub/send-pool", {"pool": f"local:{lkey}", "to": "local", "via": "page"})
    c("to the machine it is on: refused", st == 400 and "already" in d.get("error", ""), (st, d))
    st, d = api("POST", "/api/hub/send-pool", {"pool": f"local:{lkey}", "to": "nowhere", "via": "page"})
    c("to an unknown machine: 404", st == 404, (st, d))

    st, d = api("POST", "/api/hub/send-pool", {"pool": f"far:{fkey}", "to": "local", "via": "page"})
    c("the other way: a far pool's work to this machine, a new pool here", st == 200 and d.get("created")
      and d["machine"] == "local" and Path(d["path"]).parent == tmp / "local-new" and d["requests"] == 1, (st, d))
    back = Pool(d.get("path") or tmp / "none")
    c("…the far pool was paused: its plan comes, not its pause", back.exists
      and not (api("GET", f"/api/pool/priority?pool={d.get('key')}")[1].get("current") or {"pause": True})["pause"])
    c("…recorded there as sent to this machine (by name)", (api("GET", f"/api/m/far/pool/status?pool={fkey}")[1]
                                                               .get("sent") or [{}])[-1].get("to", {}).get("machine") == node_name())

    reg = os.environ["TRES_POOL_REGISTRY"]
    os.environ["TRES_POOL_REGISTRY"] = str(state / "registry")      # the far machine's pool, in its registry
    try:
        gone = Pool.init(tmp / "remote" / "gone", uno_bin=fake_bin(tmp / "bin-gone"), seed=3, name="gone")
    finally:
        os.environ["TRES_POOL_REGISTRY"] = reg
    probs = make_problems(tmp / "probs-gone", ["g1"])
    gone.add_request(probs, CFGS[:1], tags=["g"])
    probs[0].unlink()                                     # gone on both "machines" (one file system here)
    st, d = api("POST", "/api/hub/send-pool", {"pool": f"far:{pool_key(gone.root)}", "to": "local", "via": "page"})
    c("problem files missing here: refused with the list (never copied from another machine)", st == 409
      and "not on this machine" in d.get("error", "") and "g1.nl" in d["error"], (st, d))
    lone = Pool.init(tmp / "lone", uno_bin=fake_bin(tmp / "bin-lone"), seed=4, name="lone")
    probs = make_problems(tmp / "probs-lone", ["l1"])
    lone.add_request(probs, CFGS[:1], tags=["l"])
    probs[0].unlink()
    st, d = api("POST", "/api/hub/send-pool", {"pool": f"local:{pool_key(lone.root)}", "to": "far", "via": "page"})
    c("problem files the far machine lacks are pushed from here (a file not here: the push says so)", st == 409
      and "not a problem file here" in d.get("error", ""), (st, d))


def collaborator(c: Checks, tmp: Path, ssh: Path, state: Path, remote) -> None:
    """scripts/lcrc/mission_control.sh, a collaborator's one command, against the stand-in machine:
    it starts their helper there (with the shared pools folder), forwards the port to its socket
    (the stand-in links the port's name to the socket) and prints the link with their token."""
    bindir, cwd = tmp / "collab-bin", tmp / "collab-cwd"
    bindir.mkdir()
    cwd.mkdir()
    (bindir / "ssh").symlink_to(ssh)
    (state / "up").write_text("")
    env = {**os.environ, "PATH": f"{bindir}:{os.environ['PATH']}", "TRES_REMOTE_SETUP": "true",
           "TRES_SOCKET_DIR": str(tmp / "collab-sock")}          # never this machine's own /tmp/tres-<uid>
    env.pop("TRES_HUB_NO_REMOTE", None)
    try:
        r = subprocess.run(["sh", str(REPO / "scripts" / "lcrc" / "mission_control.sh"), str(REPO), str(tmp / "remote"), "far.example", "8817"],
                           cwd=cwd, env=env, capture_output=True, text=True, timeout=120)
        link = (r.stdout.strip().splitlines() or [""])[0]
        fwd = cwd / "8817"
        token = link.split("token=")[-1] if "token=" in link else ""
        c("mission_control.sh: their helper started there, the port forwarded to its socket, the link printed",
          r.returncode == 0 and link.startswith("Mission Control on far.example: http://127.0.0.1:8817/?token=") and fwd.is_symlink(),
          (r.returncode, r.stdout[-300:], r.stderr[-300:]))
        st, d = None, {}
        if fwd.is_symlink():
            from tres.ui.hub import UnixConn
            conn = UnixConn(os.readlink(fwd), timeout=30)
            conn.request("GET", "/api/pools", headers={"Host": "127.0.0.1:8817", "X-TRES-Token": token})
            resp = conn.getresponse()
            st, d = resp.status, json.loads(resp.read() or b"{}")
        c("…through it, with their token, the shared pools (the pools folder given)", st == 200
          and pool_key(remote.root) in [x["key"] for x in d.get("pools", [])], (st, d))
        (state / "up").unlink()                                   # the ssh connection closes
        bad = subprocess.run(["sh", str(REPO / "scripts" / "lcrc" / "mission_control.sh"), str(REPO), "", "far.example", "8818"],
                             cwd=cwd, env=env, capture_output=True, text=True, timeout=60)
        c("…and with no open ssh connection it says to open one, and does nothing", bad.returncode == 1 and "no open ssh connection" in bad.stderr
          and not (cwd / "8818").exists(), (bad.returncode, bad.stderr))
    finally:
        stop = subprocess.run([sys.executable, "-m", "tres.ui.serve", "--stop"], cwd=REPO, capture_output=True, text=True, timeout=60,
                              env={**os.environ, "HOME": str(state / "home"), "TRES_SOCKET_DIR": str(tmp / "collab-sock")})
        c("…their helper stops (--stop, as they would)", "stopped" in stop.stdout + stop.stderr
          and not list((state / "home" / ".tres").glob("mc.*.pid")), (stop.stdout, stop.stderr))


if __name__ == "__main__":
    main_for(run)
