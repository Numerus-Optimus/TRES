"""Checks of several runners sharing a pool, solve by solve (plans/split_by_solve.md):
python -m tres.ui.tests.run --only claims

First the claims protocol without runners (claims_sim.py). Then runner processes on this machine, each
with its own node name (TRES_NODE_NAME) and job id (PBS_JOBID), on one pool; a fake `qstat` stands in
for PBS, and the stand-in for UNO writes down when each solve starts (FAKE_UNO_STARTS).
"""
from __future__ import annotations

import collections
import itertools
import json
import os
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from tres.core import board
from tres.core.claims import SolveClaims
from tres.core.pool import Pool, read_events, read_statuses
from tres.core.priority import Priority, op_first, op_pause, op_unpause
from tres.core.tests import claims_sim
from tres.core.tests.check_pool import CFGS, REPO, cli, fake_bin, make_problems, rows, wait_for
from tres.ui.tests.common import Checks, main_for


def runner(pool, node, job, *args, env=None):
    """A runner on `node` in PBS job `job` (None: not under PBS)."""
    e = {**os.environ, "TRES_NODE_NAME": node, "TRES_QSTAT": "/bin/false", **(env or {})}
    e.pop("PBS_JOBID", None)
    if job is not None:
        e["PBS_JOBID"] = job
    return subprocess.Popen([sys.executable, "-m", "tres.core.pool", "run", str(pool), "--quiet", "--pin", "none",
                             *map(str, args)], cwd=REPO, env=e,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)


def configs(n: int) -> list:
    """n different configurations."""
    return [(None, {"preset": "ipopt", "max_iterations": 1000 + i}) for i in range(n)]


def three(pool, cores, env=None, jobs="ABC", poll=5.0) -> list:
    """Runners on nodeA, nodeB, ... that start working at the same moment (paused until all are there)."""
    Priority(pool).apply(op_pause, via="check", change="pause")
    ps = [runner(pool.root, f"node{n}", f"{100 + i}", "--cores", cores, "--poll", poll, env=env) for i, n in enumerate(jobs)]
    wait_for(lambda: sum(s.get("state") == "paused" for s in read_statuses(pool)) == len(jobs), 30, 0.05)
    Priority(pool).apply(op_unpause, via="check", change="go")
    return ps


def held(pool) -> dict:
    """Each runner's solves as the newest table lists them."""
    s = SolveClaims(pool, "check", "0")
    s.look()
    return {e["runner"]: e["holds"] for e in s.table.values()}


def running(pool) -> list:
    return [r["attempt"] for s in read_statuses(pool) for r in s.get("running") or []]


def events(pool, name) -> list:
    return [e for e in read_events(pool) if e["event"] == name]


def end(*ps, timeout=120) -> None:
    for p in ps:
        p.wait(timeout=timeout)


class Starts:
    """When each solve started, from the stand-in for UNO."""

    def __init__(self, pool, path):
        self.path = Path(path)
        w = pool.work()
        self.key = {sid: w.problems[s["problem"]]["name"] + "".join(f"|{k}={v}" for k, v in sorted(w.configs[s["config"]]["options"].items()))
                    for sid, s in w.solves.items()}
        self.sid = {k: s for s, k in self.key.items()}

    def all(self) -> list:
        out = []
        for line in self.path.read_text().splitlines() if self.path.is_file() else []:
            t, _, k = line.partition(" ")
            out.append((float(t), self.sid.get(k, k)))
        return sorted(out)

    def after(self, t) -> list:
        return [s for at, s in self.all() if at > t]


def once(pool, n) -> bool:
    rs = rows(pool)
    return len(rs) == len({r["attempt"] for r in rs}) == n


def run(ctx) -> Checks:
    c = Checks("claims")
    with tempfile.TemporaryDirectory(prefix="tres-claims-") as tmp:
        tmp = Path(tmp)
        protocol(c, tmp)
        even(c, tmp)
        the_queue(c, tmp)
        busy_holder(c, tmp)
        leaving(c, tmp)
        gone_holders(c, tmp)
        others(c, tmp)
        speed(c)
    return c


# --------------------------------------------------------------------------- #
def protocol(c, tmp) -> None:
    n, words, files = claims_sim.interleavings(tmp, range(120))
    c("claims: 120 random histories of runners that take, start, finish, hand back, leave, crash, hang and come back: "
      "nothing starts twice, the table lists what each has, everything gets done", n == 0, words)
    c("... and the folder stays small", files <= 3, files)
    n, words, _ = claims_sim.interleavings(tmp, range(40), {"TAIL_S": 0.0})
    c("... the check notices when finished solves leave the table at once", n > 0)
    n, words, _ = claims_sim.interleavings(tmp, range(60), {"KEEP_S": 0.0, "SLOW_S": 1e9})
    c("... and when versions are deleted at once", n > 0)
    n, words = claims_sim.crashes(tmp)
    c("claims: a runner killed before each file operation in turn: others can take what it had, and only that", n >= 10 and not words, (n, words))
    words = claims_sim.race(tmp)
    c("claims: 4 processes taking solves until none is left, 30 times: each solve once", not words, words[:3])


# --------------------------------------------------------------------------- #
def even(c, tmp) -> None:
    binp = fake_bin(tmp / "bin")
    for tag, np_, nc in (("1 problem x 600", 1, 600), ("3 problems x 200", 3, 200), ("60 problems x 10", 60, 10)):
        pool = Pool.init(tmp / f"e{np_}", uno_bin=binp, seed=1)
        pool.add_request(make_problems(tmp / f"epr{np_}", [f"e{i}" for i in range(np_)]), configs(nc), tags=["t"])
        ps = three(pool, 4, env={"FAKE_UNO_SLEEP": "0.004"})
        end(*ps)
        per = collections.Counter(r["node"] for r in rows(pool))
        last = {}
        for e in events(pool, "exited"):
            last[e["node"]] = e["time"]
        c(f"{tag} on 3 runners: every solve once, at least 100 on each", once(pool, 600) and len(per) == 3 and min(per.values()) >= 100, per)
        t = [time.mktime(time.strptime(x, "%Y-%m-%dT%H:%M:%SZ")) for x in last.values()]
        c(f"{tag}: ... and they finish within seconds of each other", len(t) == 3 and max(t) - min(t) <= 4, last)

    pool = Pool.init(tmp / "join", uno_bin=binp, seed=1)
    pool.add_request(make_problems(tmp / "joinpr", ["j"]), configs(300), tags=["t"])
    env = {"FAKE_UNO_TIMES": "*=0.1"}
    a = runner(pool.root, "nodeA", "110", "--cores", 2, env=env)
    wait_for(lambda: len(rows(pool)) >= 60, 30)
    b = runner(pool.root, "nodeB", "111", "--cores", 2, env=env)
    end(a, b)
    per = collections.Counter(r["node"] for r in rows(pool))
    c("a runner that joins half-way takes its share of what is left", once(pool, 300) and per["nodeB"] >= 70, per)
    files = sorted(f.name for f in pool.path("claims").iterdir())
    c("... and the last runner to leave keeps only the newest version of the claims", len(files) == 1 and files[0].startswith("held-"), files[:5])
    n = int(files[0][5:13])
    pool.add_request(make_problems(tmp / "joinpr2", ["j2"]), configs(5), tags=["t"])
    c_ = runner(pool.root, "nodeC", "112", "--cores", 2)
    end(c_)
    files = sorted(f.name for f in pool.path("claims").iterdir())
    c("... from which the next runner goes on", once(pool, 305) and len(files) == 1 and int(files[0][5:13]) > n, (n, files[:5]))


# --------------------------------------------------------------------------- #
def the_queue(c, tmp) -> None:
    """What the Queue says next is what starts next, on whichever runner frees a core first."""
    pool = Pool.init(tmp / "q", uno_bin=fake_bin(tmp / "qbin"), seed=3)
    pool.add_request(make_problems(tmp / "qpr", [f"q{i}" for i in range(120)]), CFGS, tags=["t"])
    starts = Starts(pool, tmp / "q.starts")
    # solves of different lengths, so that the cores become free one by one
    ps = three(pool, 2, env={"FAKE_UNO_SLEEP": "0.08", "FAKE_UNO_STARTS": str(starts.path)})
    wait_for(lambda: len(rows(pool)) >= 24, 30)

    def queue():
        w = pool.work()
        going = board.running_solves(pool)
        return w, [s for s in board.solve_lists(w, board.ranking(pool, w))[0] if s not in going]

    def soon(xs, t=None, most=3, timeout=8.0):
        """xs are the next to start after t (the newest version of the order), but for up to `most` that
        were starting at that moment (a process takes a while to start)."""
        t = max(f.stat().st_mtime for f in pool.path("priority.d").glob("*.json")) if t is None else t
        wait_for(lambda: set(xs) <= set(starts.after(t)), timeout, 0.05)
        got = starts.after(t)
        return set(xs) <= set(got[:len(xs) + most]), [got.index(x) if x in got else None for x in xs]

    w, q = queue()
    x = q[-1]
    board.move(pool, w, [x], to="queue", position="top", via="check")
    ok, at = soon([x])
    c("a solve moved from the bottom of the Queue to the top starts next", ok, at)

    w, q = queue()
    xs = q[-5:]
    board.move(pool, w, xs, to="queue", position="top", via="check")
    ok, at = soon(xs)
    c("five moved to the top: they start next", ok, at)

    w, q = queue()
    one, two, t = q[-1], q[-2], time.time()
    board.move(pool, w, [one], to="queue", position="top", via="check")
    board.move(pool, w, [two], to="queue", position="top", via="check")
    ok, at = soon([one, two], t)
    c("two moves in a row: both start next", ok, at)

    w, q = queue()
    done = next(s for s in w.solves if any(a.startswith(f"{s}@") for a in w.done))
    t = time.time()
    board.rerun(pool, w, [done], to="queue", position="top", via="check")
    ok, at = soon([done], t)
    c("run again at the top: it starts next", ok, at)

    w, q = queue()
    y = q[8]
    board.move(pool, w, [y], to="stage", via="check")
    t = time.time()
    time.sleep(4)
    out = y not in starts.after(0)
    w = pool.work()
    board.move(pool, w, [y], to="queue", position="top", via="check")
    ok, at = soon([y])
    c("a solve put in Stage does not start while the rest goes on; moved back to the top, it starts next", out and len(starts.after(t)) > 10 and ok, (out, at))

    Priority(pool).apply(op_pause, via="check", change="pause")
    time.sleep(2.5)
    n = len(starts.all())
    time.sleep(1.5)
    c("paused: nothing starts, and the runners hold nothing", len(starts.all()) == n and not running(pool)
      and sum(len([a for a in h if a not in pool.work().done]) for h in held(pool).values()) == 0, (n, len(starts.all()), held(pool)))
    for p in ps:
        p.send_signal(signal.SIGTERM)
    end(*ps)
    c("... and nothing started twice (but the one run again)", len(starts.all()) - len({s for _, s in starts.all()}) == 1)


def busy_holder(c, tmp) -> None:
    """A solve a busy runner took ahead, moved to the top: it is handed back, and the first free core starts it."""
    pool = Pool.init(tmp / "b", uno_bin=fake_bin(tmp / "bbin"), seed=4)
    names = [f"b{i:03d}" for i in range(220)]
    pool.add_request(make_problems(tmp / "bpr", names), CFGS[:1], tags=["t"])
    w = pool.work()
    q = board.solve_lists(w, board.ranking(pool, w))[0]
    name = {s: w.problems[w.solves[s]["problem"]]["name"] for s in q}
    times = ",".join(f"{name[s]}={0.02 if i < 60 else 3.0}" for i, s in enumerate(q))     # quick at first: a high rate, so it takes ahead
    starts = Starts(pool, tmp / "b.starts")
    env = {"FAKE_UNO_TIMES": times, "FAKE_UNO_STARTS": str(starts.path)}
    a = runner(pool.root, "nodeA", "120", "--cores", 1, env=env)
    b = None

    def waiting():
        w = pool.work()
        go = set(running(pool))
        return [x.split("@")[0] for x in held(pool).get("nodeA.120", []) if x not in w.done and x not in go]
    ok = wait_for(lambda: len(rows(pool)) >= 60 and len(waiting()) >= 2, 40, 0.05)
    b = runner(pool.root, "nodeB", "121", "--cores", 1, env=env)
    ok = ok and wait_for(lambda: any(s.get("node") == "nodeB" and s.get("running") for s in read_statuses(pool)), 20, 0.05) \
        and wait_for(lambda: len(waiting()) >= 1, 12, 0.05)
    xs = waiting()
    if c("(a busy runner holds solves it has not started)", ok and xs, (ok, xs)):
        x = xs[-1]
        w = pool.work()
        t = time.time()
        board.move(pool, w, [x], to="queue", position="top", via="check")
        wait_for(lambda: x in starts.after(t), 8, 0.05)
        got = starts.after(t)
        c("a solve a busy runner held, moved to the top: handed back, and the next core to be free starts it", x in got[:2], (got[:4], x))
    for p in (a, b):
        p.send_signal(signal.SIGTERM)
    end(a, b)
    c("... nothing started twice", len(starts.all()) == len({s for _, s in starts.all()}))


# --------------------------------------------------------------------------- #
def leaving(c, tmp) -> None:
    binp = fake_bin(tmp / "lbin")
    slow, quick = {"FAKE_UNO_TIMES": "*=1.5"}, {"FAKE_UNO_SLEEP": "0.005"}

    # ---- kill -9: what it held goes stale and others take it ----
    pool = Pool.init(tmp / "l1", uno_bin=binp, seed=2)
    pool.add_request(make_problems(tmp / "l1pr", [f"b{i}" for i in range(4)]), CFGS, tags=["t"])
    a = runner(pool.root, "nodeA", "200", "--cores", 2, env=slow)
    wait_for(lambda: len(running(pool)) == 2, 15)
    a.send_signal(signal.SIGKILL)
    a.wait()
    had = [x for x in held(pool).get("nodeA.200", [])]
    end(runner(pool.root, "nodeD", "202", "--cores", 1, "--max-solves", 2, env=quick))
    kept = len(list(pool.path("claims").iterdir()))
    b = runner(pool.root, "nodeB", "201", "--cores", 2, "--stale-after", 4, "--idle-exit", 15, env=quick)
    early = wait_for(lambda: len(rows(pool)) >= 8, 20, 0.05)
    before = {r["attempt"] for r in rows(pool)}
    wait_for(lambda: len(rows(pool)) >= 12, 30)
    c("kill -9: the rest is done at once, and what it held once its status is older than --stale-after",
      early and len(had) >= 2 and not before & set(had) and once(pool, 12), (had, len(before), len(rows(pool))))
    b.send_signal(signal.SIGTERM)
    b.wait(30)
    files = sorted(f.name for f in pool.path("claims").iterdir())
    c("... the claims' old versions are kept while it may still be there, and deleted by the last runner to leave after that",
      kept > 1 and len(files) == 1, (kept, files[:5]))

    # ---- SIGTERM frees everything at once ----
    pool = Pool.init(tmp / "l2", uno_bin=binp, seed=3)
    pool.add_request(make_problems(tmp / "l2pr", [f"c{i}" for i in range(6)]), CFGS, tags=["t"])
    a = runner(pool.root, "nodeA", "300", "--cores", 2, env={"FAKE_UNO_TIMES": "*=30"})
    wait_for(lambda: len(running(pool)) == 2, 15)
    had = running(pool)
    a.send_signal(signal.SIGTERM)
    a.wait(timeout=30)
    b = runner(pool.root, "nodeB", "301", "--cores", 2, env=quick)
    end(b)
    c("SIGTERM frees what the runner held at once: another does everything", len(had) == 2 and once(pool, 18)
      and {r["node"] for r in rows(pool)} == {"nodeB"}, len(rows(pool)))

    # ---- hung (SIGSTOP), taken for gone, and back ----
    pool = Pool.init(tmp / "l3", uno_bin=binp, seed=5)
    pool.add_request(make_problems(tmp / "l3pr", ["s"]), configs(60), tags=["t"])
    a = runner(pool.root, "nodeA", "310", "--cores", 2, "--stale-after", 3, env={"FAKE_UNO_TIMES": "*=0.3"})
    wait_for(lambda: len(rows(pool)) >= 10, 20)
    a.send_signal(signal.SIGSTOP)
    n = len(rows(pool))
    b = runner(pool.root, "nodeB", "311", "--cores", 2, "--stale-after", 3, "--idle-exit", 30, env={"FAKE_UNO_TIMES": "*=0.3"})
    wait_for(lambda: len({r["attempt"] for r in rows(pool)}) >= n + 20, 30)
    a.send_signal(signal.SIGCONT)
    wait_for(lambda: len({r["attempt"] for r in rows(pool)}) >= 60, 60)
    b.send_signal(signal.SIGTERM)
    end(a, b)
    rs = rows(pool)
    c("a runner that hung, was taken for gone and came back: everything is done, and at most what it was running runs twice",
      len({r["attempt"] for r in rs}) == 60 and len(rs) <= 62 and sum(r["node"] == "nodeA" for r in rs) > 10, len(rs))

    # ---- drain one job, and a whole array ----
    pool = Pool.init(tmp / "l4", uno_bin=binp, seed=4)
    pool.add_request(make_problems(tmp / "l4pr", [f"d{i}" for i in range(6)]), CFGS, tags=["t"])
    a = runner(pool.root, "nodeA", "400", "--cores", 2, env=slow)
    wait_for(lambda: len(running(pool)) == 2, 15)
    cli("drain", pool.root, "--job", "400")
    a.wait(timeout=60)
    ev = read_events(pool)[-1]
    c("drain: the runner finishes what it runs and exits", ev["event"] == "exited" and ev.get("reason") == "drain"
      and 2 <= len(rows(pool)) < 10, (ev, len(rows(pool))))
    pool = Pool.init(tmp / "l5", uno_bin=binp, seed=14)
    pool.add_request(make_problems(tmp / "l5pr", [f"h{i}" for i in range(8)]), CFGS, tags=["t"])
    mid = {"FAKE_UNO_TIMES": "*=0.4"}
    a = runner(pool.root, "nodeA", "450[1].server", "--cores", 2, "--shared", env=mid)
    b = runner(pool.root, "nodeB", "451.server", "--cores", 2, env=mid)
    wait_for(lambda: len({s["node"] for s in read_statuses(pool) if s.get("running")}) == 2, 15)
    cli("drain", pool.root, "--job", "450[]")
    end(a, b)
    c("drain 450[] drains subjob 450[1]; the other runner does the rest, nothing twice",
      any(e.get("reason") == "drain" and e["node"] == "nodeA" for e in events(pool, "exited")) and once(pool, 24), len(rows(pool)))

    # ---- first ----
    pool = Pool.init(tmp / "l6", uno_bin=binp, seed=5)
    pool.add_request(make_problems(tmp / "l6pr", [f"e{i}" for i in range(5)]), CFGS, tags=["t"])
    Priority(pool).apply(op_first({"problems": {"names": ["e4"]}}), via="check", change="e4")
    a = runner(pool.root, "nodeA", "500", "--cores", 1)
    end(a)
    order = [r["problem"] for r in rows(pool)]
    c("first: the chosen problem's solves are taken first", order[:3] == ["e4"] * 3, order[:4])

    # ---- the walltime margin stops taking; a short job's is at most a quarter of its walltime ----
    for tag, wall, used, what in (("l7", "00:20:00", "00:16:00", "stops"), ("l8", "00:10:00", "00:01:00", "goes on")):
        q = tmp / f"qstat-{tag}"
        q.write_text(f"#!/bin/sh\necho 'Resource_List.walltime = {wall}'\necho 'resources_used.walltime = {used}'\n")
        q.chmod(0o755)
        pool = Pool.init(tmp / tag, uno_bin=binp, seed=7)
        pool.add_request(make_problems(tmp / f"{tag}pr", ["g0", "g1"]), CFGS, tags=["t"])
        a = runner(pool.root, "nodeA", "700", "--cores", 1, "--claim-margin", 600, env={"TRES_QSTAT": str(q)})
        end(a)
        ev = [e["event"] for e in read_events(pool)]
        if what == "stops":
            c("with less than --claim-margin of its walltime left, a runner takes nothing more", "claim-margin" in ev and not rows(pool)
              and "walltime" in events(pool, "exited")[-1]["reason"], (ev, len(rows(pool))))
        else:
            c("a 10-minute job with 9 minutes left still takes solves (margin 150 s, not 600 s)", "claim-margin" not in ev and len(rows(pool)) == 6, ev)


# --------------------------------------------------------------------------- #
def gone_holders(c, tmp) -> None:
    """What a runner held is free at once when it is known to have gone, though its status is fresh."""
    binp = fake_bin(tmp / "gbin")
    # A fake qstat: job 999 has finished, job 998 is running, any other job is this one.
    qpbs = tmp / "qpbs"
    qpbs.write_text('#!/bin/sh\ncase "$2" in\n'
                    '  999) echo "qstat: 999.srv Job has finished, use -x or -H" >&2; exit 35;;\n'
                    '  998) echo "    job_state = R";;\n'
                    "  *) echo 'Resource_List.walltime = 01:00:00'; "
                    "echo 'resources_used.walltime = 00:01:00';;\nesac\n")
    qpbs.chmod(0o755)

    def held_pool(tag, node, job, pid):
        """A pool whose solves are held by a runner with a fresh status."""
        p = Pool.init(tmp / f"g{tag}", uno_bin=binp, seed=9)
        p.add_request(make_problems(tmp / f"gpr{tag}", [f"k{tag}"]), CFGS[:2], tags=["t"])
        s = SolveClaims(p, node, job, pid=pid)
        p.path("status.d", f"{node}.{job}.json").write_text(json.dumps({"runner": s.runner, "node": node, "job": job, "pid": pid, "lease": s.lease,
                                                                        "state": "running", "running": [], "counts": {}}))
        s.look()
        s.results_read()
        s.publish(list(p.work().attempts), 0, s.version)
        return p

    def go(p, node, job):
        r = runner(p.root, node, job, "--cores", 1, "--poll", 0.2, "--idle-exit", 2, env={"TRES_QSTAT": str(qpbs)})
        r.communicate(timeout=60)
        return events(p, "exited")[-1].get("reason", "")

    p = held_pool("a", "nodeZ", "999", 4242)
    why = go(p, "nodeA", "720")
    c("solves held by a PBS job that has ended are taken at once", once(p, 2), why)
    p = held_pool("b", "nodeZ", "998", 4242)
    why = go(p, "nodeA", "721")
    c("solves held by a PBS job that runs are left alone; the idle reason names the holder", not rows(p) and "nodeZ.998: 2" in why, why)
    c("... a job with nothing to do queues no successor", not events(p, "job-chained"))
    p = held_pool("c", "nodeQ", "722", 4242)
    why = go(p, "nodeA", "722")
    c("solves held by an earlier run of this same job (requeued) are taken at once", once(p, 2), why)
    dead = subprocess.Popen([sys.executable, "-c", "pass"])
    dead.wait()
    p = held_pool("d", "nodeL", f"pid{dead.pid}", dead.pid)
    why = go(p, "nodeL", None)
    c("outside PBS, solves held by a process of this node that no longer exists are taken", once(p, 2), why)
    p = held_pool("e", "nodeL", f"pid{os.getpid()}", os.getpid())
    why = go(p, "nodeL", None)
    c("... and those of a live process are left alone", not rows(p) and "held by other runners" in why, why)

    # ---- the chain: nothing to do here means no successor (each would find the same) ----
    from tres.core.jobs import Jobs
    p = held_pool("f", "nodeZ", "998", 4242)
    Jobs(p, defaults={"account": "acct"}).limits.set({"account": "acct", "queue": "debug", "select": "1:ncpus=4", "cores": 1, "walltime": "00:10:00", "max_jobs": 1,
                                                      "node_hour_cap": 5.0, "total_cap": 50.0, "chain": True}, via="page", change="for the check")
    go(p, "nodeA", "723")
    skipped = events(p, "job-chain-skipped")
    c("... with chaining on, such a job says there is no work left for it", skipped and skipped[0]["reason"] == "no work left", skipped)


# --------------------------------------------------------------------------- #
def others(c, tmp) -> None:
    binp = fake_bin(tmp / "obin")

    # ---- an older runner, and what older runners left ----
    p = Pool.init(tmp / "o1", uno_bin=binp, seed=9)
    p.add_request(make_problems(tmp / "o1pr", ["k"]), CFGS[:2], tags=["t"])
    st = p.path("status.d", "nodeG.990.json")
    st.write_text(json.dumps({"runner": "nodeG.990", "node": "nodeG", "state": "running", "cores": 4, "counts": {}, "running": [], "claims": []}))
    left = p.path("claims", "0" * 40 + ".claim")
    left.write_text("{}\n")
    r = runner(p.root, "nodeA", "800", "--cores", 1)
    out = r.communicate(timeout=60)[0]
    err = events(p, "error")
    c("a runner does not start beside one of older TRES, and says what to do", r.returncode != 0 and not rows(p)
      and err and "nodeG.990 runs older TRES" in err[-1]["error"] and "drain it first" in out, (r.returncode, out[-300:]))
    st.write_text(json.dumps({"runner": "nodeG.990", "node": "nodeG", "state": "running", "cores": 4,
                              "running": [{"slots": [0], "attempt": "a", "problem": "kx", "config": "c", "tier": "base order", "started": "x"}], "counts": {}}))
    old = time.time() - 900
    os.utime(st, (old, old))
    r = runner(p.root, "nodeA", "801", "--cores", 1)
    end(r)
    c("... it does once that one is silent, and deletes the claims of whole problems it left", once(p, 2) and not left.exists()
      and events(p, "cleaned-claims"), [e["event"] for e in read_events(p)])

    # ---- a runner killed without notice is shown as probably gone, not as running ----
    stat_out = cli("status", p.root).stdout
    run_out = cli("running", p.root)
    c("status: a runner silent for 15 min is 'probably gone'; running leaves its slots out",
      "nodeG.990: not updating for 15 min, probably gone" in stat_out
      and "nodeG.990" not in run_out.stdout and "nodeG.990" in run_out.stderr, (stat_out, run_out.stdout, run_out.stderr))

    # ---- the CLI takes no abbreviations; the same `first` twice keeps one tier ----
    bad = cli("park", p.root, "--tags", "t", "--name", "x")
    c("park --name is refused, not read as --names (argparse abbreviations are off)",
      bad.returncode != 0 and "unrecognized" in bad.stderr, bad.stderr[-200:])
    cli("first", p.root, "--tags", "t", "--name", "t first")
    cli("first", p.root, "--tags", "t", "--name", "t first")
    noted = cli("park", p.root, "--tags", "nothing", "--note", "why not")
    cur = Priority(p).current()
    c("the same first twice keeps one tier; --note goes into the history",
      len(cur.get("tiers", [])) == 1 and "(why not)" in noted.stdout
      and "(why not)" in Priority(p).history()[-1].get("change", ""), (cur.get("tiers"), noted.stdout))

    # ---- solves with several threads ----
    p = Pool.init(tmp / "o2", uno_bin=binp, seed=9)
    probs = make_problems(tmp / "o2pr", ["t0", "t1", "t2"])
    p.add_request(probs, CFGS, tags=["one"])
    p.add_request(probs, CFGS[:1], tags=["two"], threads=2)
    p.add_request(probs[:1], CFGS[:1], tags=["eight"], threads=8)
    Priority(p).apply(op_first({"tags": ["eight"]}), via="check", change="eight first")
    Priority(p).apply(op_first({"tags": ["two"]}), via="check", change="two first")
    r = runner(p.root, "nodeA", "810", "--cores", 2, "--lease-refresh", 5, "--idle-after", 5)      # (the old options are still taken)
    end(r)
    rs = rows(p)
    c("a solve that needs more cores than the runner has is left, with the reason; the others are done, in order",
      len(rs) == 12 and [x["threads"] for x in rs[:3]] == ["2"] * 3 and "needs 8 cores" in events(p, "exited")[-1]["reason"],
      (len(rs), events(p, "exited")[-1]))

    # ---- a solve that fails inside TRES ----
    p = Pool.init(tmp / "o3", uno_bin=binp, seed=9)
    p.add_request(make_problems(tmp / "o3pr", ["fine0", "bad1", "fine2"]), CFGS[:2], tags=["t"])
    code = ("import sys, tres.core.dispatch as d\nreal = d.run_uno\ndef broken(path, **kw):\n    if 'bad1' in str(path): raise RuntimeError('inside TRES')\n"
            "    return real(path, **kw)\nd.run_uno = broken\nsys.exit(d.Runner(d.Pool(sys.argv[1]), cores=1, pin=False, verbose=False, idle_exit=3).run())\n")
    r = subprocess.run([sys.executable, "-c", code, str(p.root)], cwd=REPO, capture_output=True, text=True, timeout=60)
    n = len(events(p, "solve-error"))
    c("a solve that fails inside TRES is not tried again and again: the rest is done and the runner leaves",
      r.returncode == 0 and len(rows(p)) == 4 and n == 2, (r.returncode, r.stderr[-200:], len(rows(p)), n))


def speed(c) -> None:
    """Taking solves on a large pool (130,860 solves, 100,000 done) that two other runners work on."""
    from tres.core.dispatch import Runner
    from tres.core.pool import write_atomic
    from tres.core.tests import synth_pool
    pool = synth_pool.build()
    synth_pool.reset(pool)
    try:
        r = Runner(pool, cores=127, pin=False, verbose=False)
        r.work = pool.work(bits=True)
        r.t_start = time.time() - 100
        r.refresh(force=True)
        r.reranked, r.runnable = 0.0, lambda slot: True           # (the synthetic pool has no problem files)
        order = [a for _, a, _ in itertools.islice(r.ranking.run(), 4800)]
        r.done_times.extend(time.time() - i / 90 for i in range(900, 0, -1))      # 90 solves a second
        for i in range(2):
            s = SolveClaims(pool, f"n{i}", "1")
            write_atomic(pool.path("status.d", f"{s.runner}.json"), json.dumps({"lease": s.lease, "state": "running"}))
            s.look()
            s.results_read()
            s.publish(order[i * 2400:(i + 1) * 2400], 0, s.version)
        r.free_slots = list(range(10))
        theirs = set(order[:4800])
        t0 = time.perf_counter()
        ok = r._take()
        ms = 1000 * (time.perf_counter() - t0)
        c("a large pool: taking solves takes under 50 ms, none of the others', about 5 s of work", ok and ms < 50
          and not theirs & set(r.ready) and 300 < len(r.ready) < 520, (ok, round(ms, 1), len(r.ready)))
    finally:
        synth_pool.reset(pool)


if __name__ == "__main__":
    main_for(run)
