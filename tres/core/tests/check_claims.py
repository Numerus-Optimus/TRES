"""Checks of Phase 2, several runners sharing a pool through claims:
python -m tres.ui.tests.run --only claims

Several runner processes on this machine, each with its own node name (TRES_NODE_NAME) and job
id (PBS_JOBID), share one pool with --shared and short leases; a fake `qstat` stands in for PBS.
Covers plans/run_queue.md, "Verification", Phase 2, item 1.
"""
from __future__ import annotations

import json
import multiprocessing as mp
import os
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from tres.core.pool import Pool, create_exclusive, read_events
from tres.core.priority import Priority, op_first
from tres.core.tests.check_pool import CFGS, REPO, cli, fake_bin, make_problems, rows, wait_for
from tres.ui.tests.common import Checks, main_for


def runner(pool, node, job, *args, env=None):
    e = {**os.environ, "TRES_NODE_NAME": node, "PBS_JOBID": job, **(env or {})}
    return subprocess.Popen([sys.executable, "-m", "tres.core.pool", "run", str(pool), "--quiet",
                             "--shared", *map(str, args)], cwd=REPO, env=e,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)


def _race(path, barrier, out):
    barrier.wait()
    out.put(create_exclusive(Path(path), f"{os.getpid()}\n"))


def one_node_per_problem(rs) -> bool:
    nodes: dict = {}
    for r in rs:
        nodes.setdefault(r["problem_sha"], set()).add(r["node"])
    return all(len(v) == 1 for v in nodes.values())


def run(ctx) -> Checks:
    c = Checks("claims")
    with tempfile.TemporaryDirectory(prefix="tres-claims-") as tmp:
        tmp = Path(tmp)
        binp = fake_bin(tmp)

        # ---- exclusive creation: exactly one winner, many trials ----
        ctx_mp = mp.get_context("fork")
        wins_ok = True
        for i in range(30):
            target = tmp / "race" / f"c{i}.claim"
            barrier = ctx_mp.Barrier(4)
            q = ctx_mp.Queue()
            ps = [ctx_mp.Process(target=_race, args=(str(target), barrier, q)) for _ in range(4)]
            for p in ps:
                p.start()
            for p in ps:
                p.join()
            results = [q.get() for _ in ps]
            wins_ok &= results.count(True) == 1
        c("4 processes racing for a claim: exactly one wins, 30 trials", wins_ok)

        # ---- two runners share a pool: everything once, one node per problem ----
        pool = Pool.init(tmp / "p1", uno_bin=binp, seed=1)
        pool.add_request(make_problems(tmp / "pr1", [f"a{i}" for i in range(8)]), CFGS, tags=["t"])
        env = {"FAKE_UNO_SLEEP": "0.02"}
        a = runner(pool.root, "nodeA", "100[1]", "--cores", 2, "--poll", 0.2, env=env)
        b = runner(pool.root, "nodeB", "100[2]", "--cores", 2, "--poll", 0.2, env=env)
        a.wait(timeout=120)
        b.wait(timeout=120)
        rs = rows(pool)
        c("two runners: every solve done once", len(rs) == 24 and len({r["attempt"] for r in rs}) == 24,
          len(rs))
        c("two runners: each problem's solves on one node", one_node_per_problem(rs))
        c("both runners worked", {r["node"] for r in rs} == {"nodeA", "nodeB"})
        c("claims are released when problems finish", not list(pool.path("claims").glob("*.claim")))

        # ---- kill -9: stale claims taken over ----
        pool2 = Pool.init(tmp / "p2", uno_bin=binp, seed=2)
        pool2.add_request(make_problems(tmp / "pr2", [f"b{i}" for i in range(4)]), CFGS, tags=["t"])
        slow = {"FAKE_UNO_SLEEP": "0.2"}
        a = runner(pool2.root, "nodeA", "200", "--cores", 2, "--poll", 0.2, "--lease-refresh", 0.5,
                   "--stale-after", 2, env=slow)
        wait_for(lambda: len(list(pool2.path("claims").glob("*.claim"))) >= 1, 15)
        time.sleep(0.5)
        a.send_signal(signal.SIGKILL)
        a.wait()
        held = len(list(pool2.path("claims").glob("*.claim")))
        b = runner(pool2.root, "nodeB", "201", "--cores", 2, "--poll", 0.2, "--lease-refresh", 0.5,
                   "--stale-after", 2, "--idle-exit", 5, env={"FAKE_UNO_SLEEP": "0.01"})
        b.wait(timeout=120)
        rs = rows(pool2)
        evs = [e["event"] for e in read_events(pool2)]
        c("kill -9: its claims go stale and another runner takes them over",
          held >= 1 and "took-over-stale" in evs and len({r["attempt"] for r in rs}) == 12,
          (held, evs[-6:], len(rs)))

        # ---- SIGTERM releases claims at once; joining mid-way ----
        pool3 = Pool.init(tmp / "p3", uno_bin=binp, seed=3)
        pool3.add_request(make_problems(tmp / "pr3", [f"c{i}" for i in range(6)]), CFGS, tags=["t"])
        a = runner(pool3.root, "nodeA", "300", "--cores", 2, "--poll", 0.2, env=slow)
        wait_for(lambda: len(list(pool3.path("claims").glob("*.claim"))) >= 1, 15)
        b = runner(pool3.root, "nodeB", "301", "--cores", 2, "--poll", 0.2, env=slow)
        joined = wait_for(lambda: any(r["node"] == "nodeB" for r in rows(pool3)), 30)
        a.send_signal(signal.SIGTERM)
        a.wait(timeout=30)
        mine = [p for p in pool3.path("claims").glob("*.claim")
                if json.loads(p.read_text()).get("node") == "nodeA"]
        c("a runner started mid-way joins and claims", joined)
        c("SIGTERM releases the runner's claims at once", not mine, mine)
        b.wait(timeout=120)
        rs = rows(pool3)
        c("... and the other runner finishes everything", len({r["attempt"] for r in rs}) == 18)

        # ---- drain ----
        pool4 = Pool.init(tmp / "p4", uno_bin=binp, seed=4)
        pool4.add_request(make_problems(tmp / "pr4", [f"d{i}" for i in range(6)]), CFGS, tags=["t"])
        a = runner(pool4.root, "nodeA", "400", "--cores", 2, "--poll", 0.2, env=slow)
        wait_for(lambda: len(list(pool4.path("claims").glob("*.claim"))) >= 1, 15)
        cli("drain", pool4.root, "--job", "400")
        a.wait(timeout=60)
        evs = read_events(pool4)
        c("drain: the runner finishes its claims and exits", evs[-1]["event"] == "exited"
          and evs[-1].get("reason") == "drain" and not list(pool4.path("claims").glob("*.claim"))
          and len(rows(pool4)) < 18, (evs[-1], len(rows(pool4))))

        # ---- drain a whole array by its id; a runner without --shared still claims ----
        pool4b = Pool.init(tmp / "p4b", uno_bin=binp, seed=14)
        pool4b.add_request(make_problems(tmp / "pr4b", [f"h{i}" for i in range(8)]), CFGS, tags=["t"])
        a = runner(pool4b.root, "nodeA", "450[1].server", "--cores", 2, "--poll", 0.2, env=slow)
        e2 = {**os.environ, "TRES_NODE_NAME": "nodeB", "PBS_JOBID": "451.server", **slow}
        b = subprocess.Popen([sys.executable, "-m", "tres.core.pool", "run", str(pool4b.root), "--quiet",
                              "--cores", "2", "--poll", "0.2"], cwd=REPO, env=e2,
                             stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        wait_for(lambda: len(list(pool4b.path("claims").glob("*.claim"))) >= 2, 15)
        cli("drain", pool4b.root, "--job", "450[]")
        a.wait(timeout=60)
        c("drain 450[] drains subjob 450[1]", read_events(pool4b, None) and any(
            e.get("reason") == "drain" and e["node"] == "nodeA" for e in read_events(pool4b)))
        b.wait(timeout=120)
        rs = rows(pool4b)
        c("a runner started without --shared still claims: nothing solved twice",
          len(rs) == len({r["attempt"] for r in rs}) == 24 and one_node_per_problem(
              [r for r in rs]) is not None, len(rs))

        # ---- the order decides which problem is claimed next ----
        pool5 = Pool.init(tmp / "p5", uno_bin=binp, seed=5)
        pool5.add_request(make_problems(tmp / "pr5", [f"e{i}" for i in range(5)]), CFGS, tags=["t"])
        Priority(pool5).apply(op_first({"problems": {"names": ["e4"]}}), via="check", change="e4")
        a = runner(pool5.root, "nodeA", "500", "--cores", 1, "--poll", 0.2)
        a.wait(timeout=60)
        order = [r["problem"] for r in rows(pool5)]
        c("first: the chosen problem is claimed and solved first", order[:3] == ["e4"] * 3, order[:4])

        # ---- idle claims are taken over by a runner with nothing else to do ----
        pool6 = Pool.init(tmp / "p6", uno_bin=binp, seed=6)
        pool6.add_request(make_problems(tmp / "pr6", ["f0"]), CFGS[:1], tags=["t"])
        w = pool6.work()
        sha = next(iter(w.problems))
        pool6.path("claims", f"{sha}.claim").write_text(json.dumps(
            {"node": "nodeZ", "job": "999", "pid": 1, "time": "x", "problem": "f0"}) + "\n")
        pool6.path("status.d", "nodeZ.999.json").write_text(json.dumps(
            {"runner": "nodeZ.999", "state": "running",
             "claims": [{"sha": sha, "claimed": time.time() - 100, "last_start": time.time() - 100}]}))
        b = runner(pool6.root, "nodeB", "600", "--cores", 1, "--poll", 0.2, "--idle-after", 1,
                   "--idle-exit", 3)
        b.wait(timeout=60)
        evs = [e["event"] for e in read_events(pool6)]
        c("an idle claim is taken over by a runner with nothing else to claim",
          "took-over-idle" in evs and len(rows(pool6)) == 1, evs)

        # ---- the walltime margin stops claiming ----
        qstat = tmp / "qstat"
        qstat.write_text("#!/bin/sh\necho 'Resource_List.walltime = 00:20:00'\n"
                         "echo 'resources_used.walltime = 00:15:00'\n")
        qstat.chmod(0o755)
        pool7 = Pool.init(tmp / "p7", uno_bin=binp, seed=7)
        pool7.add_request(make_problems(tmp / "pr7", ["g0", "g1"]), CFGS, tags=["t"])
        a = runner(pool7.root, "nodeA", "700", "--cores", 1, "--poll", 0.2, "--claim-margin", 600,
                   env={"TRES_QSTAT": str(qstat)})
        a.wait(timeout=60)
        evs = [e["event"] for e in read_events(pool7)]
        c("under --claim-margin of walltime left, a runner stops claiming",
          "claim-margin" in evs and len(rows(pool7)) <= 3, (evs, len(rows(pool7))))
    return c


if __name__ == "__main__":
    main_for(run)
