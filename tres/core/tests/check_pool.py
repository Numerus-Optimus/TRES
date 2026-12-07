"""Checks of the solve pool, Phase 1 (one runner): python -m tres.ui.tests.run --only pool

Uses tres/core/tests/fake_uno_ampl.py and generated .nl stand-ins, so no UNO and no problem
files are needed. Covers plans/run_queue.md, "Verification", Phase 1.
"""
from __future__ import annotations

import csv
import json
import os
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

from tres.core.pool import (LogArchive, Pool, PoolError, clear_exited, node_name, pool_key, read_events, read_statuses,
                            shown, write_atomic)
from tres.core.priority import (Priority, Ranking, op_first, op_park, op_pause, op_stop, op_unpark,
                                op_unpause)
from tres.core.report import build_report
from tres.ui.tests.common import Checks, main_for

FAKE = Path(__file__).with_name("fake_uno_ampl.py")
REPO = Path(__file__).resolve().parents[3]
CFGS = [(None, {"preset": "ipopt"}), (None, {"preset": "filtersqp"}),
        (None, {"preset": "ipopt", "linear_solver": "MA57"})]


def make_problems(d: Path, names) -> list[Path]:
    d.mkdir(parents=True, exist_ok=True)
    out = []
    for i, n in enumerate(names):
        f = d / f"{n}.nl"
        f.write_text(f"g3 0 1 0\t# problem {n}_tmp\n {3 + i} {i % 3} 1 0 0\t# vars, constraints\n"
                     f"body of {n}\n")
        out.append(f)
    return out


def fake_bin(d: Path) -> Path:
    d.mkdir(parents=True, exist_ok=True)
    b = d / "uno_ampl"
    shutil.copy(FAKE, b)
    b.chmod(0o755)
    return b


def cli(*args, env=None, timeout=120) -> subprocess.CompletedProcess:
    e = {**os.environ, **(env or {})}
    return subprocess.run([sys.executable, "-m", "tres.core.pool", *map(str, args)], cwd=REPO,
                          capture_output=True, text=True, env=e, timeout=timeout)


def start_runner(pool, *args, env=None) -> subprocess.Popen:
    e = {**os.environ, **(env or {})}
    return subprocess.Popen([sys.executable, "-m", "tres.core.pool", "run", str(pool), "--quiet",
                             *map(str, args)], cwd=REPO, env=e, stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, text=True)


def wait_for(pred, timeout=20.0, step=0.1) -> bool:
    t0 = time.time()
    while time.time() - t0 < timeout:
        if pred():
            return True
        time.sleep(step)
    return False


def rows(pool: Pool) -> list[dict]:
    out = []
    for f in pool.results_files():
        with open(f, newline="") as fh:
            out += list(csv.DictReader(fh))
    return out


def run(ctx) -> Checks:
    c = Checks("pool")
    with tempfile.TemporaryDirectory(prefix="tres-pool-") as tmp:
        tmp = Path(tmp)
        binp = fake_bin(tmp)
        probs = make_problems(tmp / "probs", ["pa", "pb", "pc", "pd", "pe"])

        # ---- init, add, run, report ----
        pool = Pool.init(tmp / "p1", uno_bin=binp, seed=3)
        s = pool.add_request(probs, CFGS, tags=["t1"])
        c("add: 5 problems x 3 configs = 15 attempts", s["new_attempts"] == 15, s)
        s2 = pool.add_request(probs, CFGS[:1], tags=["t2"])
        w = pool.work()
        c("the same solve requested twice runs once", s2["new_attempts"] == 0 and len(w.attempts) == 15)
        c("... and carries both tags", any(x["tags"] == {"t1", "t2"} for x in w.solves.values()))
        r = cli("run", pool.root, "--cores", 3, "--poll", 0.2, "--quiet")
        rs = rows(pool)
        c("run: every attempt done, one row each", r.returncode == 0 and len(rs) == 15
          and len({x["attempt"] for x in rs}) == 15, r.stdout[-300:] + r.stderr[-300:])
        c("rows record node, job, times, CPU, TRES commit", all(
            x["node"] and x["job"] and x["started"] and x["finished"] and x["cpu_model"]
            and x["tres_commit"] for x in rs))
        logs = LogArchive.find(pool, rs[0]["attempt"])
        c("every solve's output is archived", logs and "Optimization status" in logs[0][2]
          and len(LogArchive.find(pool, "")) == 15)
        c("one thread per solve, OpenMP cancellation on", "OMP_NUM_THREADS=1 OMP_CANCELLATION=TRUE"
          in logs[0][2])
        ev = [e["event"] for e in read_events(pool)]
        c("events: started, idle, exited", ev[:1] == ["started"] and ev[-1] == "exited", ev)
        st = read_statuses(pool, cleared=True)
        c("status written; leaving, the runner took it out of view (kept: state exited)", st and st[0]["state"] == "exited"
          and st[0].get("cleared") and not read_statuses(pool), st)
        rep = build_report(pool, "r1", {"tags": ["t1"]})
        md = Path(rep["report"], "ranking.md").read_text()
        c("report: both solve and cpu columns, a common-problems ranking",
          "Cum solve time" in md and "Cum cpu time" in md and "every configuration has finished" in md)
        rep2 = build_report(pool, "r1", reuse=True)
        c("refreshing a report writes a new dated folder", rep2["report"] != rep["report"])

        # ---- order: tiers, first list, base order stable ----
        pool2 = Pool.init(tmp / "p2", uno_bin=binp, seed=5)
        pool2.add_request(probs, CFGS, tags=["a"])
        prio = Priority(pool2)
        w2 = pool2.work()
        before = Ranking(w2, prio.current(), pool2.seed, []).order(w2.pending())
        pool2.add_request(make_problems(tmp / "probs2", ["pz"]), CFGS, tags=["b"])
        w2b = pool2.work()
        after = [a for a in Ranking(w2b, prio.current(), pool2.seed, []).order(w2b.pending()) if a in before]
        c("adding work never reorders existing solves", after == before)
        names = [w2.problems[w2.solves[w2.attempts[a][0]]["problem"]]["name"] for a in before]
        c("base order goes problem by problem", all(names[i] == names[i + 1] or names[i] not in names[i + 2:]
                                                     for i in range(len(names) - 1)), names)
        prio.apply(op_first({"tags": ["b"]}, "b first"), via="check", change="first b")
        prio.apply(op_park({"configs": {"labels": ["filtersqp"]}}), via="check", change="park")
        cur = prio.current()
        rk = Ranking(w2b, cur, pool2.seed, prio.read_first(cur.get("first")))
        order = [a for a in rk.order(w2b.pending()) if not rk.parked(w2b.attempts[a][0])]
        tags_order = [w2b.solves[w2b.attempts[a][0]]["tags"] for a in order]
        c("a tier puts its solves first", all("b" in t for t in tags_order[:2]) and "b" not in tags_order[-1])
        c("parked solves are left out", not any(w2b.configs[w2b.solves[w2b.attempts[a][0]]["config"]]["label"]
                                                == "filtersqp" for a in order))
        r = cli("order", "export", pool2.root, "--out", tmp / "order.csv")
        lines = (tmp / "order.csv").read_text().splitlines()
        want = [ln.split(",")[0] for ln in lines[2:]][::-1]
        (tmp / "order2.csv").write_text(lines[0] + "\nsolve\n" + "\n".join(want) + "\n")
        r = cli("order", "import", pool2.root, tmp / "order2.csv")
        cur = prio.current()
        rk = Ranking(w2b, cur, pool2.seed, prio.read_first(cur.get("first")))
        got = []
        for a in rk.order(w2b.pending()):
            sid = w2b.attempts[a][0]
            if sid not in got and not rk.parked(sid):
                got.append(sid)
        c("order export, edit, import gives exactly that order", got[:len(want)] == want, r.stderr)
        prio.apply(op_unpark({"configs": {"labels": ["filtersqp"]}}), via="check", change="unpark")
        r = cli("order", "import", pool2.root, tmp / "order2.csv")
        c("a stale order import is refused, with what changed", r.returncode == 2
          and "changed since" in r.stderr, r.stderr[-200:])

        # ---- versions: concurrent writers, invalid version ----
        errs = []

        def writer(i):
            try:
                prio.apply(op_first({"tags": [f"w{i}"]}), via="check", change=f"w{i}")
            except Exception as exc:          # noqa: BLE001
                errs.append(exc)
        threads = [threading.Thread(target=writer, args=(i,)) for i in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        tiers = {t["tags"][0] for t in prio.current()["tiers"] if "tags" in t}
        nums = [n for n, _ in prio.version_files()]
        c("8 concurrent writers: every change kept, versions contiguous",
          not errs and all(f"w{i}" in tiers for i in range(8)) and nums == list(range(1, len(nums) + 1)),
          (errs, tiers))
        bad = pool2.path("priority.d", f"{nums[-1] + 1:06d}.json")
        bad.write_text('{"tiers": "not a list"}')
        e2: list = []
        v = prio.current(e2)
        c("an invalid version is skipped, the error reported", v["version"] == nums[-1] and e2)
        bad.unlink()
        # (a kernel may change a folder's time only every few milliseconds: here, not at all)
        real, st, mine, other = os.stat, os.stat(prio.dir), Priority(pool2), Priority(pool2)
        os.stat = lambda p, *a, **k: st if str(p) == str(prio.dir) else real(p, *a, **k)
        try:
            n0 = mine.current()["version"]
            other.apply(op_first({"tags": ["theirs"]}), via="check", change="theirs")
            seen = mine.current()["version"]
            for _ in range(2):
                other.apply(op_first({"tags": ["theirs2"]}), via="check", change="theirs2")
            mine.apply(op_first({"tags": ["mine"]}), via="check", change="mine")
        finally:
            os.stat = real
        got = [t["tags"][0] for t in other.current()["tiers"][:3] if "tags" in t]
        c("a change of the order is seen, and kept, though the folder's time did not change", seen == n0 + 1 and got == ["mine", "theirs2", "theirs"], (n0, seen, got))

        # ---- live output, SIGUSR1, pause, stop, SIGTERM ----
        pool3 = Pool.init(tmp / "p3", uno_bin=binp, seed=9)
        pool3.add_request(make_problems(tmp / "probs3", [f"s{i}" for i in range(6)]), CFGS, tags=["slow"])
        env = {"FAKE_UNO_SLEEP": "0.15", "TRES_NODE_NAME": "nodeA"}
        proc = start_runner(pool3.root, "--cores", 2, "--poll", 30, env=env)
        live = lambda: [f for f in pool3.path("live.d").glob("*/slot-*.log")
                        if f.read_text().count(" OPT ") >= 2 and "# ---" not in f.read_text()]
        c("live: a running solve's lines appear in its slot file", wait_for(lambda: bool(live()), 15))
        r = cli("running", pool3.root)
        c("pool running lists the running solves", r.returncode == 0 and "slot-" in r.stdout, r.stderr)
        Priority(pool3).apply(op_first({"problems": {"names": ["s5"]}}), via="check", change="s5 first")
        proc.send_signal(signal.SIGUSR1)
        logf = lambda: list(pool3.path("log.d").glob("*.jsonl"))
        c("SIGUSR1: the new order is applied at once (poll is 30 s)",
          wait_for(lambda: any('"version": 1' in f.read_text() for f in logf()), 5))
        Priority(pool3).apply(op_first({"problems": {"names": ["s4"]}}), via="check", change="s4 first")
        c("no signal needed: a new version is applied within about a second (poll is 30 s)",
          wait_for(lambda: any('"version": 2' in f.read_text() for f in logf()), 4))
        Priority(pool3).apply(op_pause, via="check", change="pause")
        proc.send_signal(signal.SIGUSR1)
        c("pause: the runner stops starting solves", wait_for(
            lambda: any(s.get("state") == "paused" for s in read_statuses(pool3)), 15))
        Priority(pool3).apply(op_unpause, via="check", change="unpause")
        proc.send_signal(signal.SIGUSR1)
        wait_for(lambda: any(s.get("state") == "running" for s in read_statuses(pool3)), 10)
        time.sleep(0.5)
        proc.send_signal(signal.SIGTERM)
        try:
            proc.wait(timeout=20)
        except subprocess.TimeoutExpired:
            proc.kill()
        ev = read_events(pool3)
        c("SIGTERM: the runner exits, reason recorded", ev[-1]["event"] == "exited"
          and ev[-1].get("reason") == "sigterm", ev[-1:])
        idx = "".join(f.read_text() for f in pool3.path("logs.d").glob("*.idx"))
        c("SIGTERM: partial output archived as interrupted", "\tinterrupted" in idx)
        rs3 = rows(pool3)
        c("SIGTERM: only whole rows, no duplicates", len(rs3) == len({x["attempt"] for x in rs3}))
        orphans = subprocess.run(["pgrep", "-f", str(binp)], capture_output=True, text=True).stdout.split()
        c("SIGTERM: no uno_ampl left running", not orphans, orphans)
        first5 = [x for x in rs3 if x["problem"] == "s5"]
        c("the order change reached the runner (s5 solved early)", len(first5) >= 1)
        r = cli("run", pool3.root, "--cores", 4, "--poll", 0.2, "--quiet",
                env={"TRES_NODE_NAME": "nodeA"})
        rs3 = rows(pool3)
        c("a new runner finishes the rest, nothing twice", r.returncode == 0 and len(rs3) == 18
          and len({x["attempt"] for x in rs3}) == 18, (len(rs3), r.stderr[-300:]))
        Priority(pool3).apply(op_stop, via="check", change="stop")
        pool3.add_request(make_problems(tmp / "probs3b", ["t0"]), CFGS, tags=["more"])

        def left(*args) -> str:
            """Run one; why it left. (Its event is the new one: the last by time may be another's of the same second.)"""
            old = read_events(pool3)
            cli("run", pool3.root, "--poll", 0.2, "--quiet", *args)
            return " ".join(e.get("reason", "") for e in read_events(pool3) if e not in old and e["event"] == "exited")
        reason = left()
        c("stop: a runner exits without starting anything", reason == "stop" and len(rows(pool3)) == 18, reason)
        Priority(pool3).apply(op_unpause, via="check", change="unpause")
        reason = left("--max-solves", 1)
        c("--max-solves stops after N solves", len(rows(pool3)) == 19 and reason == "max-solves", reason)
        Priority(pool3).apply(op_park({"tags": ["more"]}), via="check", change="park more")
        reason = left()
        c("nothing runnable: exits at once, saying only parked solves are left",
          "only parked" in reason, reason)
        t0 = time.time()
        r = cli("run", pool3.root, "--poll", 0.2, "--idle-exit", 1.5, "--quiet")
        c("--idle-exit waits before leaving", time.time() - t0 >= 1.4)

        # ---- a solve stuck in a long iteration still shows its last lines ----
        poolL = Pool.init(tmp / "pL", uno_bin=binp, seed=12)
        poolL.add_request(make_problems(tmp / "probsL", ["l0"]), CFGS[:1], tags=["l"])
        procL = start_runner(poolL.root, "--cores", 1, "--poll", 30,
                             env={"FAKE_UNO_SLEEP": "0.05", "FAKE_UNO_STALL": "4"})
        two = lambda: [f for f in poolL.path("live.d").glob("*/slot-*.log")
                       if f.read_text().count(" OPT ") >= 2 and "# ---" not in f.read_text()]
        c("live: buffered lines are flushed during a long iteration", wait_for(lambda: bool(two()), 3))
        procL.wait(timeout=30)

        # ---- threads, problem identity, binaries, CPU model ----
        pool4 = Pool.init(tmp / "p4", uno_bin=binp, seed=1)
        pool4.add_request(probs[:1], CFGS[:1], tags=["th"], threads=2)
        cli("run", pool4.root, "--cores", 4, "--poll", 0.2, "--quiet")
        txt = LogArchive.find(pool4, "")[0][2]
        c("a 2-thread request gets OMP_NUM_THREADS=2", "OMP_NUM_THREADS=2" in txt)
        copy = tmp / "elsewhere" / "pa.nl"
        copy.parent.mkdir()
        shutil.copy(probs[0], copy)
        s = pool4.add_request([copy], CFGS[:1], tags=["th"], threads=2)
        c("the same file under another path is the same problem", s["new_attempts"] == 0)
        txt0 = probs[1].read_text()
        probs[1].write_text("g3 0 1 0\t# problem other_name\n" + txt0.split("\n", 1)[1])
        s = pool4.add_request([probs[1]], CFGS[:1], tags=["x"])
        c("a file differing only in header comments is the same problem", not s["warnings"])
        pool4.add_request([probs[2]], CFGS[:1], tags=["y"])
        probs[2].write_text(probs[2].read_text() + "changed\n")
        s = pool4.add_request([probs[2]], CFGS[:1], tags=["y"])
        c("a changed file is a new problem, with a warning", s["new_attempts"] == 1 and s["warnings"])
        probs[3].unlink()
        pool4.add_request([probs[4]], CFGS[:1], tags=["z"])
        # make one request point at a file that is gone
        pool4.add_request([probs[0]], CFGS[1:2], tags=["gone"])
        moved = tmp / "moved.nl"
        shutil.move(probs[0], moved)
        r = cli("run", pool4.root, "--poll", 0.2, "--quiet")
        st = read_statuses(pool4, cleared=True)                # the runner left: its last status, out of view
        blocked = " ".join(" ".join(s.get("blocked", {}).values()) for s in st)
        c("a missing problem file blocks its solves, with the reason", "no file here matches" in blocked,
          blocked[:200])
        shutil.move(moved, probs[0])
        cpu = json.loads(pool4.path("cpu.json").read_text())
        pool4.path("cpu.json").write_text(json.dumps({**cpu, "model": "Some Other CPU"}))
        r = cli("run", pool4.root, "--poll", 0.2, "--quiet")
        c("a runner on another CPU model refuses", r.returncode == 2 and "one CPU model per pool"
          in (r.stdout + r.stderr), r.stderr[-200:])
        pool4.path("cpu.json").write_text(json.dumps(cpu))
        with open(binp, "a") as fh:
            fh.write("\n# changed\n")
        pool4.add_request([probs[4]], CFGS[2:], tags=["z2"])
        r = cli("run", pool4.root, "--poll", 0.2, "--quiet")
        blocked = " ".join(" ".join(s.get("blocked", {}).values()) for s in read_statuses(pool4, cleared=True))
        c("a binary with another build blocks its solves", "binary changed" in blocked, blocked[:200])

        # ---- reports: comparability, split, cutoff, rounds, repeats, duplicates ----
        bin2 = fake_bin(tmp / "b2")
        pool5 = Pool.init(tmp / "p5", uno_bin=bin2, seed=2)
        ps5 = make_problems(tmp / "probs5", ["q1", "q2", "q3"])
        pool5.add_request(ps5, CFGS[:2], tags=["base"], time_limit=20)
        pool5.add_request(ps5, CFGS[:2], tags=["long"], time_limit=60)
        cli("run", pool5.root, "--cores", 4, "--poll", 0.2, "--quiet")
        try:
            build_report(pool5, "mix", None)
            c("a report mixing time limits is refused", False)
        except PoolError as exc:
            c("a report mixing time limits is refused, listing the groups", "time limit 60" in str(exc))
        res = build_report(pool5, "mix", None, split=True)
        c("--split ranks each group", len(res["groups"]) == 2)
        res = build_report(pool5, "cut", {"tags": ["long"]}, cutoff=1e-9)
        md = Path(res["report"], "ranking.md").read_text()
        c("--cutoff counts slower solves as timeouts", "cutoff" in md and " / 3 / " in md)
        pool5.add_request(ps5, CFGS[:2], tags=["base"], time_limit=20, again=True)
        w5 = pool5.work()
        c("--again starts a new round for done solves", len(w5.pending()) == 6)
        cli("run", pool5.root, "--cores", 4, "--poll", 0.2, "--quiet")
        res = build_report(pool5, "rounds", {"tags": ["base"]}, round_mode="all")
        sel = json.loads(Path(res["report"], "selection.json").read_text())
        c("--round all combines both rounds", sel["counts"]["rows_used"] == 6)
        f = pool5.results_files()[0]
        lines = f.read_text().splitlines()
        tl_col = lines[0].split(",").index("time_limit")
        base_row = next(ln for ln in lines[1:] if ln.split(",")[tl_col] == "20.0")
        with open(f, "a") as fh:
            fh.write(base_row + "\n")
        res = build_report(pool5, "dups", {"tags": ["base"]})
        sel = json.loads(Path(res["report"], "selection.json").read_text())
        c("a duplicate row is ignored and counted", sel["counts"]["duplicates"] >= 1)
        pool5.add_request(ps5[:1], CFGS[:1], tags=["rep"], repeats=3, time_limit=30)
        cli("run", pool5.root, "--cores", 4, "--poll", 0.2, "--quiet")
        res = build_report(pool5, "rep", {"tags": ["rep"]}, repeats="median")
        sel = json.loads(Path(res["report"], "selection.json").read_text())
        c("repeats are separate solves, combined into one row", sel["counts"]["solves_selected"] == 3
          and sel["counts"]["rows_used"] == 1)

        # ---- export / import of work; import of a run_batch run ----
        bundle = tmp / "work.tar.gz"
        pool2.export_work(bundle)
        pool6 = Pool.init(tmp / "p6", uno_bin=binp, seed=11)
        try:
            pool6.import_work(bundle)
            c("import-work refuses when problem files are missing or different here", False)
        except PoolError as exc:
            c("import-work refuses when problem files are missing or different here",
              "missing" in str(exc) and "pd.nl" in str(exc))
        pool8 = Pool.init(tmp / "p8", uno_bin=binp, seed=8)
        pool8.add_request(make_problems(tmp / "probs8", ["u1", "u2"]), CFGS, tags=["a"])
        pool8.add_request(make_problems(tmp / "probs8b", ["u3"]), CFGS, tags=["b"])
        Priority(pool8).apply(op_first({"tags": ["b"]}), via="check", change="b first")
        bundle = tmp / "work8.tar.gz"
        pool8.export_work(bundle)
        rep6 = pool6.import_work(bundle)
        w6 = pool6.work()
        c("import-work brings requests and the order, not results",
          rep6["requests"] == 2 and not w6.done and Priority(pool6).current()["tiers"])

        # ---- a send: check first, the order's plan (never pause or stop), a re-send, the records ----
        chk = Pool.init(tmp / "p10", uno_bin=binp, seed=10).import_work(tmp / "work.tar.gz", check=True)
        c("import-work --check lists missing problem files instead of refusing",
          any(x.endswith("pd.nl") for x in chk["problems_missing"]) and chk["requests"] >= 1, chk)
        Priority(pool8).apply(op_stop, via="check", change="stop")
        pool8.export_work(bundle)
        pool9 = Pool.init(tmp / "p9", uno_bin=binp, seed=9)
        chk = pool9.import_work(bundle, check=True)
        c("import-work --check writes nothing and counts the new requests and solves",
          chk["requests"] == 2 and chk["solves"] == 3 * len(CFGS) and chk["problems"] == 3
          and not pool9.request_files() and not pool9.receipts(), chk)
        src = {"machine": "local", "key": pool_key(pool8.root), "name": "p8", "path": str(pool8.root)}
        rep9 = pool9.import_work(bundle, order="plan", source=src, via="send")
        cur9 = Priority(pool9).current()
        c("order plan: the tiers come, the source's stop does not",
          rep9["order"] == "copied" and cur9["tiers"] and not cur9["stop"] and not cur9["pause"], cur9)
        c("the receiving pool records where the work came from",
          [(r["from"]["name"], r["requests"], r["via"]) for r in pool9.receipts()] == [("p8", 2, "send")])
        Priority(pool9).apply(op_pause, via="check", change="pause there")
        v9 = Priority(pool9).current()["version"]
        pool8.add_request(make_problems(tmp / "probs8c", ["u4"]), CFGS, tags=["c"])
        pool8.export_work(bundle)
        rep9 = pool9.import_work(bundle, order="keep", source=src, via="send")
        c("sent again: only the new request comes, the target's own order stays",
          rep9["requests"] == 1 and rep9["already"] == 2 and rep9["order"] == "kept"
          and Priority(pool9).current()["version"] == v9 and len(pool9.receipts()) == 2, rep9)
        pool8.record_sent({"machine": "far", "key": "k9", "name": "p9", "path": str(pool9.root)}, requests=1, already=2)
        c("the source records where its work was sent",
          [(r["to"]["name"], r["requests"]) for r in pool8.sends()] == [("p9", 1)])
        try:
            pool9.import_work(bundle, order="newest")
            c("an unknown order mode is refused", False)
        except PoolError:
            c("an unknown order mode is refused", True)
        rb = tmp / "rb"
        setfile = tmp / "set.json"
        setfile.write_text(json.dumps([str(p) for p in ps5]))
        cfgfile = tmp / "cfg.json"
        cfgfile.write_text(json.dumps([o for _, o in CFGS[:2]]))
        r = subprocess.run([sys.executable, "-m", "tres.core.run_batch", "--problems", str(setfile),
                            "--configs", str(cfgfile), "--out", str(rb), "--uno-bin", str(bin2),
                            "--quiet"], cwd=REPO, capture_output=True, text=True)
        pool7 = Pool.init(tmp / "p7", uno_bin=bin2, seed=4)
        res = pool7.import_run(rb)
        c("pool import brings a run_batch run in", r.returncode == 0 and res["imported_rows"] == 6
          and not pool7.work().pending(), (r.stderr[-200:], res))

        # ---- runners that left are gone: exited ones (older TRES left their files), killed ones here ----
        c("every runner of pool5 took its status out of view as it left", not read_statuses(pool5)
          and all(s.get("cleared") for s in read_statuses(pool5, cleared=True)))
        now = time.time()
        killed = f"{node_name()}.pid99999999"
        for key, node, state in (("oldnode.42", "oldnode", "exited"), (killed, node_name(), "running"),
                                 ("farnode.7", "farnode", "running")):
            f = pool5.path("status.d", f"{key}.json")
            write_atomic(f, json.dumps({"runner": key, "node": node, "job": key.split(".", 1)[1], "pid": 99999999,
                                        "state": state, "time": "2026-01-01T00:00:00Z", "cores": 1, "running": []}))
            os.utime(f, (now - 600, now - 600))
        st = {s["runner"]: s for s in read_statuses(pool5)}
        c("a runner killed here (its process gone) is gone; one not updating on another node is not",
          st[killed]["gone"] and st["farnode.7"]["silent"] and not st["farnode.7"]["gone"], st)
        c("shown(): neither a runner that left nor a killed one", [s["runner"] for s in shown(read_statuses(pool5))] == ["farnode.7"])
        out = clear_exited(pool5, via="check")
        c("clear-runners tidies the files of runners that left (older TRES) or were killed here, nothing else",
          sorted(out) == sorted(["oldnode.42", killed]) and pool5.path("status.d", "farnode.7.json").is_file(), out)
        c("tidying is recorded as an event", any(e["event"] == "runners-cleared" for e in read_events(pool5)))

        shared_pools(c, tmp)
        stage_checks(c, tmp, binp)
        rerun_checks(c, tmp, binp)
        board_checks(c, tmp)
        runner_stage_checks(c, tmp)
    return c


def runner_stage_checks(c: Checks, tmp: Path) -> None:
    """A runner and Stage: held solves never start, a Stage change reaches it within about a
    second with no signal, and it says why it left and what it understands."""
    from tres.core import board
    binr = fake_bin(tmp / "bin-rst")
    pool = Pool.init(tmp / "prst", uno_bin=binr, seed=51)
    pool.add_request(make_problems(tmp / "probs-rst", ["h1", "h2"]), CFGS, tags=["h"])
    w = pool.work()
    q, _ = board.solve_lists(w, board.ranking(pool, w))
    board.move(pool, w, q[::2], to="stage", via="check")             # hold half
    cli("run", pool.root, "--cores", 2, "--poll", 0.2, "--quiet")
    w = pool.work()
    ran = {w.attempts[a][0] for a in w.done}
    ev = [e for e in read_events(pool) if e["event"] == "exited"]
    c("a runner runs only what is not held in Stage, then leaves saying so", ran == set(q[1::2])
      and "only parked solves left" in ev[-1].get("reason", "") and "in Stage" in ev[-1]["reason"], (len(ran), ev[-1:]))
    st = read_statuses(pool, cleared=True)
    c("…its status says what it understands (stage, runs again)", st and all(set(x.get("features", [])) >= {"stage", "rerun-solves"}
                                                                             for x in st), [x.get("features") for x in st])
    pool2 = Pool.init(tmp / "prst2", uno_bin=binr, seed=52)
    pool2.add_request(make_problems(tmp / "probs-rst2", ["k1", "k2"]), CFGS, tags=["k"])
    proc = start_runner(pool2.root, "--cores", 1, "--poll", 30, env={"FAKE_UNO_SLEEP": "3"})
    try:
        started = wait_for(lambda: list(pool2.path("live.d").rglob("slot-*.log")), 20, 0.1)   # a solve started
        w2 = pool2.work()
        board.move(pool2, w2, list(w2.solves), to="stage", via="check", running={})   # all held (the running one finishes)
        proc.wait(timeout=60)
    finally:
        if proc.poll() is None:
            proc.kill()
    w2 = pool2.work()
    c("Stage reaches a running runner (poll 30 s) within a second, no signal: nothing held ever starts",
      bool(started) and len(w2.done) == 1, (bool(started), len(w2.done)))


def board_checks(c: Checks, tmp: Path) -> None:
    """The Queue board's logic (tres/core/board.py): placing solves, Stage, running again."""
    from tres.core import board
    q, f = list("abcde"), []
    c("place: no manual order yet, d before b", board.place(q[:4], f, ["d"], before=["b"]) == ["a", "d"])
    c("place: inside the manual zone, e before b keeps the rest of the zone after it",
      board.place(q, ["a", "b", "c"], ["e"], before=["b"]) == ["a", "e", "b", "c"])
    c("place: past the manual zone, e before d takes everything before d", board.place(q, ["a", "b", "c"], ["e"],
                                                                                       before=["d"]) == ["a", "b", "c", "e"])
    c("place: top and bottom", board.place(q, [], ["c"], position="top") == ["c"]
      and board.place(q, [], ["c"], position="bottom") == ["a", "b", "d", "e", "c"])
    c("place: an anchor that is itself moved is passed over", board.place(q, [], ["b", "c"], before=["b", "d"]) == ["a", "b", "c"])
    c("place: a gone before-anchor falls back to the after-anchor", board.place(q, [], ["e"], before=["zz"], after=["a"]) == ["a", "e"])
    try:
        board.place(q, [], ["e"], before=["zz"], after=["yy"])
        c("place: every anchor gone is refused", False)
    except board.AnchorGone:
        c("place: every anchor gone is refused", True)

    binb = fake_bin(tmp / "bin-board")
    pool = Pool.init(tmp / "pboard", uno_bin=binb, seed=41)
    probs = make_problems(tmp / "probs-board", ["b1", "b2", "b3"])
    pool.add_request(probs, CFGS, tags=["bd"])
    w = pool.work()
    qlist = lambda: board.solve_lists(w, board.ranking(pool, w))
    q0, st0 = qlist()
    last, mid = q0[-1], q0[4]
    r = board.move(pool, w, [last], to="queue", position="top", via="check")
    q1, _ = qlist()
    c("move to the top: it runs first", r["moved"] == 1 and q1[0] == last and len(q1) == 9, r)
    board.move(pool, w, [q1[-1]], to="queue", before=[mid], via="check")
    q2, _ = qlist()
    c("move before a solve: right before it", q2.index(q1[-1]) == q2.index(mid) - 1 and q2[0] == last, q2)
    board.move(pool, w, [mid], to="stage", via="check")
    q3, st3 = qlist()
    first = Priority(pool).read_first(Priority(pool).current().get("first"))
    c("to Stage: out of the Queue and of the manual order", mid in st3 and mid not in q3 and mid not in first)
    board.move(pool, w, [mid], to="queue", before=[q3[1]], via="check")
    q4, st4 = qlist()
    c("from Stage to a place in the Queue", not st4 and q4[1] == mid, q4[:3])
    board.move(pool, w, [q4[2]], to="stage", via="check")
    board.move(pool, w, [q4[2]], to="queue", position="natural", via="check")
    q5, st5 = qlist()
    c("back from Stage in its natural place: the manual order unchanged", not st5 and q5[:2] == q4[:2], (q5[:3], q4[:3]))
    import threading
    xs = [q5[-1], q5[-2]]
    res = []
    ts = [threading.Thread(target=lambda x=x: res.append(board.move(pool, pool.work(read_results=False), [x], to="queue",
                                                                    position="top", via="check"))) for x in xs]
    [t.start() for t in ts]
    [t.join() for t in ts]
    q6, _ = qlist()
    c("two moves at the same moment: both kept", set(q6[:2]) == set(xs) and len(res) == 2, (q6[:3], xs))
    r = board.move(pool, w, ["ffffffffffffffff"], to="queue", position="top", via="check")
    c("an unknown solve is skipped and counted", r["moved"] == 0 and r["skipped"]["unknown"] == ["ffffffffffffffff"])

    pool.add_request(probs[:1], CFGS[:1], tags=["bd"], again=True, work=w)
    qa, _ = qlist()
    c("a solve with two rounds to run is one card", len(qa) == 9 and len(w.pending()) == 10, (len(qa), len(w.pending())))
    cli("run", pool.root, "--cores", 2, "--poll", 0.2, "--quiet")
    w = pool.work()
    done = list(board.completed(w))
    c("(all done: Completed holds the 9 solves, newest last)", len(done) == 9 and not qlist()[0], len(done))
    out = board.rerun(pool, w, [done[0]], to="queue", position="top", via="check")
    q7, _ = qlist()
    c("run again: that solve, at the top of the Queue, in a new round", out["solves"] == 1 and q7 == [done[0]]
      and done[0] not in board.completed(w), (out, q7))
    out = board.rerun(pool, w, [done[1]], to="stage", via="check")
    q8, st8 = qlist()
    c("run again into Stage: held", out["solves"] == 1 and st8 == [done[1]] and q8 == [done[0]], (q8, st8))
    probs2 = make_problems(tmp / "probs-board2", ["b4"])
    pool.add_request(probs2, CFGS[:2], tags=["new"], work=w,
                     before_write=lambda req, new: board.hold_round(pool, req["round"], tag="x", via="check", change="add to Stage"))
    q9, st9 = qlist()
    c("added to Stage: the new solves are held from the start", len(st9) == 3 and q9 == [done[0]], (len(st9), q9))
    r1 = cli("unstage", pool.root, "--all")
    r2 = cli("stage", pool.root, "--tags", "new")
    r3 = cli("list", pool.root)
    c("command line: unstage --all, stage --tags, list marks (in Stage)", r1.returncode == 0 and r2.returncode == 0
      and r3.stdout.count("(in Stage)") == 2 and "2 solve(s) held in Stage" in r2.stdout,
      (r1.stdout, r1.stderr[-300:], r2.stdout, r2.stderr[-300:], r3.stdout[-400:]))
    r4 = cli("rerun", pool.root, "--names", "b2", "--stage")
    c("command line: rerun by problem name, held in Stage", r4.returncode == 0 and "to run again" in r4.stdout, (r4.stdout, r4.stderr[-300:]))


def rerun_checks(c: Checks, tmp: Path, binp: Path) -> None:
    """Running finished solves again exactly (plans/queue_board.md, step 2), the hook before a
    request file is written, requests read as a set, Stage in a send bundle."""
    from tres.core.priority import stage_ref, with_stage
    binp = fake_bin(tmp / "bin-rr")                     # its own: an earlier check changed the shared one
    pool = Pool.init(tmp / "prr", uno_bin=binp, seed=31)
    probs = make_problems(tmp / "probs-rr", ["r1", "r2"])
    pool.add_request(probs[:1], CFGS[:1], tags=["rr"], repeats=3)
    pool.add_request(probs[1:], CFGS[:1], tags=["rr2"], time_limit=30)
    rr = cli("run", pool.root, "--cores", 2, "--poll", 0.2, "--quiet")
    w = pool.work()
    by_rep = {w.solves[x]["repeat"]: x for x in w.solves if w.solves[x]["tags"] == {"rr"}}
    other = next(x for x in w.solves if w.solves[x]["tags"] == {"rr2"})
    c("(the solves ran)", len(w.done) == 4 and not w.pending(), (len(w.done), rr.returncode, [(e["event"], e.get("reason")) for e in read_events(pool)]))
    seen = {}

    def hook(req, new):
        seen["new"], seen["file_there"] = list(new), pool.path("requests.d", f"{req['id']}.json").exists()

    out = pool.rerun([by_rep[2]], via="check", before_write=hook)
    if not out["requests"]:
        c("run again: a request is written", False, out)
        return
    w2 = pool.work()
    pend = w2.pending()
    req = json.loads(pool.path("requests.d", f"{out['requests'][0]}.json").read_text())
    c("run again: exactly that solve (repeat 2 of 3) gets one new attempt, in a new round", out["solves"] == 1
      and len(pend) == 1 and w2.attempts[pend[0]] == (by_rep[2], out["rounds"][0]) and out["rounds"][0] not in w.rounds,
      (out, pend))
    c("…the request lists the solve, with no repeats (older TRES expands nothing from it)", req["kind"] == "rerun"
      and req["repeats"] == 0 and req["again"] and len(req["solves"]) == 1
      and sum(1 for _p in req["problems"] for _c in req["configs"] for _r in range(int(req.get("repeats", 1)))) == 0, req)
    c("…and the hook saw exactly the new solve before the request file existed",
      seen.get("new") == [by_rep[2]] and seen.get("file_there") is False, seen)
    out = pool.rerun([by_rep[2], "ffffffffffffffff", by_rep[0], other], via="check")
    c("run again refuses a solve still to run and an unknown one; two settings groups, two requests and rounds",
      out["refused"]["not_done"] == [by_rep[2]] and out["refused"]["unknown"] == ["ffffffffffffffff"]
      and len(out["requests"]) == 2 and len(set(out["rounds"])) == 2 and out["solves"] == 2, out)

    one = json.loads(pool.request_files()[0].read_text())
    for i in range(2000):
        q = {**one, "id": f"synthetic-{i:05d}", "round": f"20200101_000000_{i}"}
        pool.path("requests.d", f"synthetic-{i:05d}.json").write_text(json.dumps(q))
    w3 = pool.work(read_results=False)
    t0 = time.time()
    w3.load_requests()
    dt = time.time() - t0
    c("2,000 more requests: reading again what is already read is quick (a set, not a list)", dt < 0.2, dt)
    for f in pool.path("requests.d").glob("synthetic-*.json"):
        f.unlink()

    prio = Priority(pool)
    w4 = pool.work()
    rel = prio.store_stage([by_rep[2]])
    prio.apply(lambda v: with_stage(v, rel), via="check", change="stage one")
    prio.store_stage([other])                                  # an old list the order no longer names
    bundle = tmp / "rr.tar.gz"
    pool.export_work(bundle)
    import tarfile
    with tarfile.open(bundle) as tar:
        lists = sorted(n for n in tar.getnames() if n.startswith(("first/", "stage/")))
    dest = Pool.init(tmp / "prr-dest", uno_bin=binp, seed=32)
    dest.import_work(bundle, order="plan")
    cur = Priority(dest).current()
    rk = Ranking(dest.work(), cur, dest.seed, [])
    c("a send bundle carries only the lists the order names; there, Stage holds the same solve",
      lists == [rel] and stage_ref(cur) == rel and rk.parked(by_rep[2]) and not rk.parked(other), (lists, cur.get("park")))


OLD_TOP = {"format", "version", "based_on", "by", "pause", "stop", "pause_since", "first", "tiers", "park"}
OLD_SELECTOR = {"name", "solves", "tags", "problems", "configs", "settings"}    # what older TRES accepts


def stage_checks(c: Checks, tmp: Path, binp: Path) -> None:
    """Stage (plans/queue_board.md): held solves in one park entry older TRES reads as matching
    nothing; released ones override park rules; ops keep it; a fast solves set; pruning."""
    from tres.core.priority import (EMPTY, Matcher, op_clear, op_unpark, stage_ref, validate, validate_selector,
                                    with_stage)
    pool = Pool.init(tmp / "pst", uno_bin=binp, seed=21)
    pool.add_request(make_problems(tmp / "probs-st", ["s1", "s2", "s3"]), CFGS, tags=["st"])
    w = pool.work()
    sids = sorted(w.solves)
    prio = Priority(pool)
    held = sids[:2]
    rel = prio.store_stage(held)
    v = prio.apply(lambda v: with_stage(v, rel), via="check", change="stage two")
    c("a version with Stage keeps to the keys older TRES accepts (its runners ignore Stage, obey the rest)",
      set(v) <= OLD_TOP and all(set(x) <= OLD_SELECTOR for x in v["park"]) and not validate(v, pool), v["park"])
    rk = Ranking(w, prio.current(), pool.seed, [])
    c("held solves are parked (\"held\"), the others not", all(rk.parked(x) for x in held)
      and not any(rk.parked(x) for x in sids[2:]) and rk.parked_by(held[0]) == "held")
    prio.apply(op_park({"tags": ["st"], "name": "all st"}), via="check", change="park all")
    rel2 = prio.store_stage(held, released=[sids[2]])
    prio.apply(lambda v: with_stage(v, rel2), via="check", change="release one")
    rk = Ranking(w, prio.current(), pool.seed, [])
    c("released overrides a park rule; held stays held; the rest are parked by the rule", not rk.parked(sids[2])
      and rk.parked(held[0]) and rk.parked(sids[3]) and rk.parked_by(sids[3]) == "rule: all st", rk.parked_by(sids[3]))
    rk = Ranking(w, prio.current(), pool.seed, [held[0]])
    c("a held solve in the first list is still parked", rk.parked(held[0]) and rk.tier(held[0]) == 0)
    c("the same sets, the same file, read back the same", prio.store_stage(held, released=[sids[2]]) == rel2
      and prio.read_stage(rel2) == (frozenset(held), frozenset([sids[2]])))
    kept = []
    for op in (op_first({"tags": ["st"]}), op_unpark({"tags": ["st"], "name": "all st"}), op_unpark(None), op_clear):
        kept.append(stage_ref(prio.apply(op, via="check", change="op")) == rel2)
    cur = prio.current()
    c("first, unpark, unpark --all and clear keep Stage (clear: nothing else)", all(kept) and not cur["tiers"]
      and cur["park"] == [{"name": "stage", "solves": rel2}] and cur["first"] is None, (kept, cur["park"]))
    c("a stage list anywhere else is refused (selectors, tiers, a second entry)",
      validate_selector({"solves": rel2}) and validate({**EMPTY, "tiers": [{"solves": rel2}]})
      and validate({**EMPTY, "park": [{"name": "stage", "solves": rel2}] * 2}, pool))
    n = prio.latest_number()
    bad = "stage/" + "f" * 40 + ".csv"
    vfile = pool.path("priority.d", f"{n + 1:06d}.json")
    vfile.write_text(json.dumps({**cur, "version": n + 1, "park": [{"name": "stage", "solves": bad}]}))
    errs: list = []
    got = Priority(pool).current(errs)
    c("a missing stage list makes that version invalid; the one before stays", got["version"] == n
      and any("is missing" in e for e in errs), errs)
    vfile.unlink()
    ids = [f"{i:016x}" for i in range(50000)]
    stub = type("W", (), {"solves": {i: {"tags": set()} for i in ids}})()
    m, sel = Matcher(stub), {"solves": ids[::2]}
    t0 = time.time()
    hits = sum(m.matches(sel, i) for i in ids)
    dt = time.time() - t0
    c("a 25,000-id solves list over 50,000 solves matches fast (a set, not a scan)", hits == 25000 and dt < 0.5, dt)
    old = prio.store_stage([sids[5]])
    young = prio.store_stage([sids[6]])
    prio.apply(lambda v: with_stage(v, old), via="check", change="old stage")
    vold = prio.latest_number()
    prio.apply(lambda v: with_stage(v, rel2), via="check", change="back")
    t = time.time() - 7200
    for r in (old, rel2):
        os.utime(pool.path("priority.d", r), (t, t))
    out = prio.prune_files(keep_versions=1, min_age_s=3600)
    hist = {h["version"]: h for h in Priority(pool).history()}
    c("prune: an old file no recent version names goes; the current one and young ones stay; history says pruned",
      out == [old] and pool.path("priority.d", rel2).is_file() and pool.path("priority.d", young).is_file()
      and hist[vold].get("pruned") and not hist[vold]["valid"], (out, hist.get(vold)))


def modes(root: Path) -> tuple[list, list]:
    """(file modes that are not 0660, folder modes that are not 2770) under root, as text."""
    bad_f, bad_d = [], []
    for q in [root, *root.rglob("*")]:
        if q.is_symlink():
            continue
        m = stat.S_IMODE(q.stat().st_mode)
        if q.is_dir() and m != 0o2770:
            bad_d.append(f"{oct(m)} {q.relative_to(root)}")
        elif q.is_file() and m != 0o660:
            bad_f.append(f"{oct(m)} {q.relative_to(root)}")
    return bad_f, bad_d


def shared_pools(c: Checks, tmp: Path) -> None:
    """Pools the project group may read and change: every file TRES writes 0660, every folder 2770.
    Own problems and UNO stand-in: the checks above change theirs on purpose."""
    binp = fake_bin(tmp / "sbin")
    probs = make_problems(tmp / "sprobs", ["sa", "sb", "sc"])
    project = tmp / "project"                    # like a project directory: setgid
    project.mkdir()
    os.chmod(project, 0o2770)
    sp = Pool.init(project / "sp", uno_bin=binp, seed=5)
    c("a pool made in a setgid folder is shared with its group", sp.meta().get("share") == "group" and sp.shared)
    sp.add_request(probs, CFGS, tags=["s"])
    Priority(sp).apply(op_first({"tags": ["s"]}), via="check", change="first s")
    r = cli("run", sp.root, "--cores", 2, "--poll", 0.2, "--quiet", env={"FAKE_UNO_TIMES": "sa=0.9"})      # (long enough to have live output)
    rd = cli("drain", sp.root, "--job", "somejob")
    build_report(sp, "s", {"tags": ["s"]})
    bad_f, bad_d = modes(sp.root)
    kinds = {q.relative_to(sp.root).parts[0] for q in sp.root.rglob("*") if q.is_file()}
    c("... everything TRES wrote in it is 0660, every folder 2770 (status, results, events, logs, "
      "live output, order, requests, UNO, CPU, drain, reports)",
      r.returncode == 0 and rd.returncode == 0 and not bad_f and not bad_d and {"status.d", "results.d", "events.d", "logs.d",
      "live.d", "priority.d", "requests.d", "uno.d", "cpu.json", "drain.d", "reports"} <= kinds,
      (r.stderr[-300:], bad_f[:6], bad_d[:6], sorted(kinds)))
    sts = [json.loads(f.read_text()) for f in sp.path("status.d", "cleared").glob("*.json")]   # the runners left
    c("a runner's own solves are not counted as duplicates when it reads its file back",
      sts and all(s["counts"]["duplicates"] == 0 and s["counts"]["done"] == 9 for s in sts), [s["counts"] for s in sts])
    c("... and claims are made group-writable too",
      stat.S_IMODE(os.stat(_claim_probe(sp)).st_mode) == 0o660)

    priv = Pool.init(tmp / "private", uno_bin=binp, seed=6)
    priv.add_request(probs[:2], CFGS[:1], tags=["p"])
    cli("run", priv.root, "--cores", 1, "--poll", 0.2, "--quiet")
    st_files = list(priv.path("status.d", "cleared").glob("*.json"))       # the runner left (its file kept)
    c("a pool made elsewhere is private, as before (its status file 0600)",
      priv.meta().get("share") == "private" and not priv.shared and st_files
      and all(stat.S_IMODE(f.stat().st_mode) == 0o600 for f in st_files))
    r = cli("share", priv.root)
    bad_f, bad_d = modes(priv.root)
    c("pool share: every file and folder of an existing pool becomes 0660 / 2770",
      r.returncode == 0 and "shared with its group" in r.stdout and not bad_f and not bad_d,
      (r.stdout, r.stderr[-200:], bad_f[:5], bad_d[:5]))
    r2 = cli("share", priv.root)
    c("pool share again: nothing to change, and it says so",
      r2.returncode == 0 and "changed 0 folders and 0 files" in r2.stdout, r2.stdout)
    priv.add_request(probs[2:3], CFGS[:1], tags=["p2"])
    cli("run", priv.root, "--cores", 1, "--poll", 0.2, "--quiet")
    bad_f, bad_d = modes(priv.root)
    c("... and what runners write afterwards follows", not bad_f and not bad_d, (bad_f[:5], bad_d[:5]))
    r = cli("share", priv.root, "--private")
    m = stat.S_IMODE(priv.path("pool.json").stat().st_mode)
    c("pool share --private: back to 0600 / 0700", r.returncode == 0 and m == 0o600 and not priv.shared
      and stat.S_IMODE(priv.path("status.d").stat().st_mode) == 0o700, (r.stdout, oct(m)))
    r = cli("init", project / "forced-private", "--uno-bin", binp, "--share", "private")
    c("pool init --share private overrides a setgid folder", r.returncode == 0
      and Pool(project / "forced-private").meta()["share"] == "private", r.stdout + r.stderr)


def _claim_probe(pool: Pool) -> Path:
    """A version of the table of claims as a runner writes one."""
    from tres.core.claims import SolveClaims
    s = SolveClaims(pool, "probe", "1")
    s.look()
    s.results_read()
    assert s.publish(["0@r"], 0, s.version)
    return s.path(s.version)


if __name__ == "__main__":
    main_for(run)
