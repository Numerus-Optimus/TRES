"""Checks of what Mission Control's boxes rest on (plans/mission_control.md):
python -m tres.ui.tests.run --only pools

The tally (tres/core/tally.py): counted from a pool's files, it equals the full view (pool.Work, the
Queue board) for repeats, two time limits, work asked for twice, a new round, a solve run again,
rows written twice, a row half written, and Stage; it follows a pool that grows. The status word of
a pool, one case each, and the pool list's new fields. The trash (tres/core/trash.py): a pool moved
there and brought back as it was, over the API and the command line; refused while a runner or a
PBS job uses it, for another pool's name, or through a link; its node hours still counted.
"""
from __future__ import annotations

import csv
import json
import os
import tempfile
from collections import Counter
from pathlib import Path

from tres.core import board
from tres.core.pool import RESULT_COLUMNS, Pool, pool_key
from tres.core.tally import Tally
from tres.core.tests.check_pool import CFGS, cli, fake_bin, make_problems
from tres.core.tests.fixtures import make_fixture_pool
from tres.ui.pool_api import PoolApi, PoolIndex, pool_status
from tres.ui.tests.common import Checks, main_for


def full_view(pool: Pool) -> dict:
    """What the tally should say, from the whole work (as the Queue board reads it)."""
    w = pool.work()
    newest: dict = {}
    for a, row in w.done.items():
        sid, rnd = w.attempts[a]
        if rnd > newest.get(sid, ("",))[0]:
            newest[sid] = (rnd, row["category"])
    pend = w.pending()
    rk = board.ranking(pool, w)
    free = [a for a in pend if not rk.parked(w.attempts[a][0])]
    return {"solves": len(w.solves), "problems": len(w.problems), "configs": len(w.configs), "finished": len(newest),
            "outcomes": dict(Counter(cat for _, cat in newest.values())), "to_run": len(pend),
            "again": sum(1 for a in free if w.attempts[a][1] != w.solves[w.attempts[a][0]]["rounds"][0]),
            "staged": PoolApi(str(pool.root)).counts()["parked"]}


def same(c: Checks, what: str, pool: Pool, t: Tally) -> dict:
    got, want = t.read(), full_view(pool)
    mine = {k: got[k] for k in want}
    mine["outcomes"] = {k: n for k, n in mine["outcomes"].items() if n}
    c(f"the tally equals the full view: {what}", mine == want, (mine, want))
    return got


def tally_checks(c: Checks, tmp: Path) -> None:
    fx = make_fixture_pool(tmp / "fx")
    t = Tally(fx)
    got = same(c, "a pool with 5 of 9 done", fx, t)
    c("…3 problems × 3 configurations = 9 unique solves, 5 finished, 4 to run", (got["problems"], got["configs"], got["solves"],
      got["finished"], got["to_run"]) == (3, 3, 9, 5, 4), got)

    pool = Pool.init(tmp / "t", uno_bin=fake_bin(tmp / "bin-t"), seed=5)
    t = Tally(pool)
    same(c, "an empty pool", pool, t)
    probs = make_problems(tmp / "probs-t", ["a1", "a2", "a3", "a4"])
    pool.add_request(probs[:2], CFGS[:2], tags=["x"], repeats=3)
    same(c, "repeats", pool, t)
    pool.add_request(probs[1:3], CFGS[1:3], tags=["y"], repeats=2)         # partly there already
    same(c, "work asked for twice", pool, t)
    pool.add_request(probs[:1], CFGS[:1], tags=["z"], time_limit=33)
    got = same(c, "another time limit", pool, t)
    cli("run", pool.root, "--cores", 2, "--poll", 0.2, "--quiet", "--max-solves", 7)
    same(c, "some solves done", pool, t)
    cli("run", pool.root, "--cores", 2, "--poll", 0.2, "--quiet")
    got = same(c, "all done", pool, t)
    c("…nothing left to run", got["to_run"] == 0 and got["finished"] == got["solves"] > 10, got)
    pool.add_request(probs[:1], CFGS[:2], tags=["x"], again=True)
    got = same(c, "a new round (again) of some solves", pool, t)
    c("…they count as to run again, and stay finished", got["again"] == got["to_run"] == 2 and got["finished"] == got["solves"], got)
    w = pool.work()
    sid = next(s for s in w.solves if w.solves[s]["repeat"] == 2)
    pool.rerun([sid], via="check")
    same(c, "one solve run again (an exact list)", pool, t)
    board.hold(pool, [sid], via="check", change="hold")
    got = same(c, "…held in Stage", pool, t)
    c("…1 in Stage", got["staged"] == 1, got)
    pool.add_request(probs[3:], CFGS, tags=["new"])
    new = [s for s in pool.work().solves if pool.work().solves[s]["tags"] == {"new"}]
    board.hold(pool, new, via="check", change="hold")
    got = same(c, "new work held in Stage", pool, t)
    cli("run", pool.root, "--cores", 2, "--poll", 0.2, "--quiet")
    got = same(c, "run: only Stage is left", pool, t)
    c("…the rest of the rounds done, Stage waiting", got["to_run"] == got["staged"] == 1 + len(new), got)

    # a newer round with another outcome, the same attempt written twice, a row half written
    f = pool.results_files()[0]
    rows = list(csv.DictReader(open(f, newline="")))
    w = pool.work()
    again = next(a for a in w.done if len(w.solves[w.attempts[a][0]]["rounds"]) > 1)
    solve, rnds = w.attempts[again][0], sorted(w.solves[w.attempts[again][0]]["rounds"])
    g = pool.path("results.d", "zz-other.1.csv")                 # read after the real ones, however it is read
    base = next(r for r in rows)
    line = {k: base.get(k, "") for k in RESULT_COLUMNS}
    with open(g, "w", newline="") as fh:
        wr = csv.DictWriter(fh, fieldnames=RESULT_COLUMNS)
        wr.writeheader()
        for rnd in rnds:
            wr.writerow({**line, **pool._id_fields(w, f"{solve}@{rnd}", node="n", job="1", started="", finished="", cpu=(line["cpu_model"], line["core_kind"]), commit=("", "")), "category": "crash"})
    same(c, "rows written twice (the first counts)", pool, t)
    with open(g, "a", newline="") as fh:
        fh.write(",".join(["0123456789abcdef@x"] + [""] * 3))              # no newline yet
    before = t.read()
    c("a row half written is not read yet", before == t.read() and before["finished"] == Tally(pool).read()["finished"], before)
    a, b = Tally(pool).read(), t.read()
    c("a tally that followed the pool equals one made now", a == b, (a, b))

    # the newest round's outcome, whichever file it is read from first
    two = Pool.init(tmp / "two", uno_bin=fake_bin(tmp / "bin-two"), seed=6)
    two.add_request(probs[:1], CFGS[:1], tags=["r"])
    two.add_request(probs[:1], CFGS[:1], tags=["r"], again=True)
    w = two.work()
    s = next(iter(w.solves))
    old, new_ = sorted(w.solves[s]["rounds"])
    for name, rnd, cat in (("a.1.csv", new_, "solved"), ("b.1.csv", old, "timeout")):
        with open(two.path("results.d", name), "w", newline="") as fh:
            wr = csv.DictWriter(fh, fieldnames=RESULT_COLUMNS)
            wr.writeheader()
            wr.writerow({**line, **two._id_fields(w, f"{s}@{rnd}", node="n", job="1", started="", finished="", cpu=("x", "x"), commit=("", "")), "category": cat})
    got = same(c, "two rounds of one solve, the newer read first", two, Tally(two))
    c("…the newest round's outcome counts", got["outcomes"].get("solved") == 1 and not got["outcomes"].get("timeout"), got)


def park_checks(c: Checks, tmp: Path) -> None:
    """Park rules (the command line's `pool park`) hold solves back as Stage does: the boxes count them
    as the board does (seen on Improv, where the boxes did not)."""
    from tres.core.priority import Priority, op_park, op_unpark
    pool = Pool.init(tmp / "park", uno_bin=fake_bin(tmp / "bin-park"), seed=15)
    probs = make_problems(tmp / "probs-park", ["k1", "k2", "k3"])
    pool.add_request(probs, CFGS[:2], tags=["now"])
    pool.add_request(probs[:2], CFGS[2:3], tags=["later"])
    prio, t = Priority(pool), Tally(pool)
    ix = PoolIndex(roots=[])
    ix.default_root = str(pool.root)
    entry = lambda: next(x for x in ix.list()["pools"] if x["key"] == pool_key(pool.root))
    prio.apply(op_park({"tags": ["later"]}), via="check", change="park later")
    got = same(c, "a park rule by tag", pool, t)
    c("…2 of 8 held back; the pool can still run", got["staged"] == 2 and got["to_run"] == 8 and entry()["status"] == "ready", (got, entry()["status"]))
    cli("run", pool.root, "--cores", 2, "--poll", 0.2, "--quiet")
    got = same(c, "run: only what the rule holds is left", pool, t)
    c("…its box says so (nothing to run: no Run)", got["staged"] == got["to_run"] == 2 and entry()["status"] == "staged", (got, entry()["status"]))
    w = pool.work()
    sid = w.attempts[w.pending()[0]][0]
    board.move(pool, w, [sid], to="queue", position="top", via="check")
    got = same(c, "one of them released into the Queue (the rule stays)", pool, t)
    c("…1 to run", got["staged"] == 1 and got["to_run"] == 2 and entry()["status"] == "stopped", (got, entry()["status"]))
    pool.add_request(probs, CFGS[:2], tags=["now"], again=True)
    got = same(c, "finished work asked for again, not held", pool, t)
    c("…to run again: 6", got["again"] == 6 and got["staged"] == 1 and got["to_run"] == 8, got)
    prio.apply(op_park({"tags": ["now"]}), via="check", change="park now")
    got = same(c, "…and then held by another rule", pool, t)
    c("…all 6 held, none to run again", got["again"] == 0 and got["staged"] == 7, got)
    prio.apply(op_park({"problems": {"names": ["k1"]}, "configs": {"where": {"hessian_model": "exact"}}}), via="check", change="park k1 exact")
    same(c, "a rule by problem and configuration", pool, t)
    api = PoolApi(str(pool.root))
    api.work()
    c("the same with the work the helper has in memory", Tally(pool).read(api._work) == t.read(), (Tally(pool).read(api._work), t.read()))
    prio.apply(op_unpark(None), via="check", change="unpark all")
    got = same(c, "no rules any more", pool, t)
    c("…nothing held", got["staged"] == 0 and got["again"] == 6, got)
    cli("run", pool.root, "--cores", 2, "--poll", 0.2, "--quiet")
    same(c, "all of it run", pool, t)


def status_checks(c: Checks) -> None:
    t = {"solves": 9, "to_run": 4, "finished": 5, "staged": 0, "pause": False, "stop": False}
    run, left, never = {"alive": 1, "runners": 1, "jobs": 0}, {"alive": 0, "runners": 2, "jobs": 0}, {"alive": 0, "runners": 0, "jobs": 0}
    cases = [("running", run, {}), ("paused", run, {"pause": True}), ("stopping", run, {"stop": True}),
             ("paused", left, {"pause": True}), ("stopped", left, {"stop": True}), ("stopped", left, {}),
             ("completed", left, {"to_run": 0, "finished": 9}), ("completed", run, {"to_run": 0, "finished": 9, "pause": True}),
             ("ready", never, {"to_run": 9, "finished": 0}), ("empty", never, {"solves": 0, "to_run": 0, "finished": 0}),
             ("queued", {**never, "jobs": 1}, {"to_run": 9, "finished": 0}), ("staged", left, {"staged": 4})]
    bad = [(want, pool_status(x, {**t, **over}), over) for want, x, over in cases if pool_status(x, {**t, **over}) != want]
    c("a pool's status: running, paused, stopping, stopped, completed, queued, staged, ready or empty", not bad, bad)
    c("…a pool whose files cannot be read: what its runners say", [pool_status(x, None) for x in (run, left, never)]
      == ["running", "stopped", "ready"])


def list_checks(c: Checks, tmp: Path) -> None:
    pool = make_fixture_pool(tmp / "lst")
    ix = PoolIndex(roots=[])
    ix.default_root = str(pool.root)
    x = next(p for p in ix.list()["pools"] if p["key"] == pool_key(pool.root))
    c("the pool list: each pool's status, tally and times", x["status"] == "running" and x["tally"]["solves"] == 9
      and x["tally"]["outcomes"]["solved"] == 5 and x["created"] <= x["last_run"] and x["updated"] >= x["created"]
      and x["rate"] == 1.0 and x["eta_s"] == 240 and x["jobs"] == 0 and x["sent"] is None, x)
    from tres.core.priority import Priority, op_pause
    Priority(pool).apply(op_pause, via="check", change="pause")
    x = next(p for p in ix.list()["pools"] if p["key"] == pool_key(pool.root))
    c("…it says paused when the order does", x["status"] == "paused" and x["eta_s"] is None, x["status"])
    pool.path("jobs").mkdir()
    pool.path("jobs", "slot-1.json").write_text(json.dumps({"job": "4242.imgt1", "state": "submitted"}))
    os.unlink(pool.path("status.d", "fixnode.777.json"))
    from tres.core.priority import op_unpause
    Priority(pool).apply(op_unpause, via="check", change="unpause")
    x = next(p for p in ix.list()["pools"] if p["key"] == pool_key(pool.root))
    c("…queued when a PBS job waits for it", x["status"] == "queued" and x["jobs"] == 1, (x["status"], x["jobs"]))
    pool.path("requests.d").rename(pool.path("gone.d"))
    pool.path("requests.d").write_text("not a folder")
    x = [p for p in ix.list()["pools"] if p["key"] == pool_key(pool.root)]
    c("…a pool that cannot be read is still listed", len(x) == 1 and x[0]["status"] in ("stopped", "queued", "ready", "empty"), x)


def listing(root: Path) -> dict:
    return {str(p.relative_to(root)): p.stat().st_size for p in sorted(root.rglob("*")) if p.is_file()
            and "priority.d" not in p.parts and "events.d" not in p.parts}


def trash_checks(c: Checks, tmp: Path) -> None:
    from tres.core.jobs import Jobs, _user_pools
    from tres.core.pool import iso, registered_pools
    from tres.core.priority import Priority, op_pause
    from tres.ui.tests.check_mission import helper
    here = tmp / "folder"
    here.mkdir()
    binp = fake_bin(tmp / "bin-trash")
    pool = Pool.init(here / "doomed", uno_bin=binp, seed=9)
    probs = make_problems(tmp / "probs-trash", ["d1", "d2"])
    pool.add_request(probs, CFGS[:2], tags=["d"])
    cli("run", pool.root, "--cores", 2, "--poll", 0.2, "--quiet")
    other = Pool.init(here / "other", uno_bin=binp, seed=10)
    Priority(pool).apply(op_pause, via="check", change="pause")
    pool.path("jobs", "ended").mkdir(parents=True)
    pool.path("jobs", "ended", "77.json").write_text(json.dumps({"job": "77", "node_hours": 2.5}))
    hours = lambda: sum(Jobs(Pool(p)).usage()["node_hours"] for p in _user_pools(other))
    key, root = pool_key(pool.root), pool.root
    had, hours0 = listing(root), hours()
    api, stop = helper(roots=[here])
    entry = lambda k: next((x for x in api("GET", "/api/pools")[1]["pools"] if x["key"] == k), None)
    trash = lambda **b: api("POST", "/api/pools/trash", {"key": key, "name": "doomed", "via": "page", **b})
    qstat = tmp / "qstat"
    saved = os.environ.get("TRES_QSTAT")
    try:
        c("(a pool to delete: 4 solves done, paused)", entry(key)["status"] == "completed" and entry(key)["tally"]["finished"] == 4, entry(key))
        st, d = trash(name="other-name")
        st2, d2 = trash(name="")
        st3, d3 = trash(key="000000000000")
        c("delete refused: another name 409, no name 400, an unknown pool 404", (st, st2, st3) == (409, 400, 404)
          and "called 'doomed'" in d["error"], (st, d, st2, d2, st3, d3))

        # in use: a runner there; one that stopped updating; a PBS job
        sf = pool.path("status.d", "far.1234.json")
        status = {"runner": "far.1234", "node": "far", "job": "1234", "pid": 1, "time": iso(), "state": "running", "running": []}
        os.environ["TRES_QSTAT"] = str(qstat)
        job = lambda text, code=0: (qstat.write_text(f"#!/bin/sh\ncat <<'X'\n{text}\nX\nexit {code}\n"), qstat.chmod(0o755))
        job("    job_state = R")
        sf.write_text(json.dumps(status))
        st, d = trash()
        c("refused while a runner is there", st == 409 and "far.1234 is there" in d["error"] and root.is_dir(), (st, d))
        os.utime(sf, (0, __import__("time").time() - 600))
        st, d = trash()
        c("…and while one that stopped updating may be", st == 409 and "may still be there" in d["error"], (st, d))
        job("qstat: Unknown Job Id 1234", 153)
        pool.path("jobs", "slot-1.json").write_text(json.dumps({"job": "5555.imgt1", "state": "submitted", "walltime_s": 60, "nodes": 1}))
        job("Job Id: 5555.imgt1\n    job_state = Q")
        st, d = trash()
        c("…and while a job of it is queued", st == 409 and "5555.imgt1 is queued or running" in d["error"], (st, d))
        job("qstat: Unknown Job Id", 153)                    # both gone now
        v0 = Priority(pool).current()
        st, d = trash()
        bin_dir = here / ".trash"
        dest = Path(d.get("path", "/nowhere"))
        c("deleted: the folder is in .trash beside it, whole", st == 200 and not root.exists() and dest.parent == bin_dir
          and dest.name.startswith("doomed-") and {k: v for k, v in listing(dest).items() if not k.startswith(("trash.json", "jobs/", "status.d/"))}
          == {k: v for k, v in had.items() if not k.startswith(("jobs/", "status.d/"))}, (st, d))
        c("…and no longer listed (its key unknown)", entry(key) is None and api("GET", f"/api/pool/status?pool={key}")[0] == 404
          and pool_key(dest) not in [x["key"] for x in api("GET", "/api/pools")[1]["pools"]])
        c("…its jobs' node hours still count against the caps", hours() >= hours0 >= 2.5
          and str(dest) in registered_pools() and str(root) not in registered_pools(), (hours0, hours()))

        again = Pool.init(root, uno_bin=binp, seed=11)        # the name is free again
        again.add_request(probs[:1], CFGS[:1], tags=["n"])
        x = entry(key)
        c("a new pool in the same place is its own (nothing kept of the old one)", x and x["tally"]["solves"] == 1
          and x["tally"]["finished"] == 0 and x["status"] == "ready", x)
        st, d2 = api("POST", "/api/pools/restore", {"trash": d["trash"], "via": "page"})
        c("restore refused while something else is in its place", st == 409 and "exists now" in d2["error"] and dest.is_dir(), (st, d2))
        st, d3 = trash()
        c("(that one deleted too)", st == 200 and d3["path"] != d["path"], (st, d3))
        st, d4 = api("POST", "/api/pools/restore", {"trash": d["trash"], "via": "page"})
        cur = Priority(pool).current()
        x = entry(key)
        c("restored: back in its place as it was (4 done, paused, not stopped)", st == 200 and x and x["tally"]["finished"] == 4
          and cur["pause"] and not cur["stop"] and v0["pause"] and not root.joinpath("trash.json").exists()
          and str(root) in registered_pools() and str(dest) not in registered_pools(), (st, d4, x, cur))
        st, d5 = api("POST", "/api/pools/restore", {"trash": d["trash"], "via": "page"})
        c("…once only", st == 404, (st, d5))

        r = cli("trash", root)
        path = next((ln.split("restore ", 1)[1].strip() for ln in r.stdout.splitlines() if "pool restore " in ln), "")
        gone = not root.exists()
        r2 = cli("restore", path)
        c("the command line: trash, then restore", r.returncode == 0 and gone and r2.returncode == 0 and root.is_dir(), (r.stdout, r.stderr, r2.stderr))
        r = cli("trash", root)
        path = Path(next(ln.split("restore ", 1)[1].strip() for ln in r.stdout.splitlines() if "pool restore " in ln))
        info = json.loads((path / "trash.json").read_text())
        (path / "trash.json").write_text(json.dumps({**info, "from": str(tmp / "elsewhere")}))
        r2 = cli("restore", path)
        c("a pool is only ever restored beside its trash", r2.returncode != 0 and not (tmp / "elsewhere").exists() and path.is_dir(), r2.stderr)

        real = Pool.init(tmp / "real-place" / "linked", uno_bin=binp, seed=12)
        (here / "linked").symlink_to(real.root)
        st, d = api("POST", "/api/pools/trash", {"key": pool_key(real.root), "name": "linked", "via": "page"})
        c("a pool listed through a link is not deleted", st == 409 and "link" in d["error"] and real.exists, (st, d))
    finally:
        stop()
        if saved is None:
            os.environ.pop("TRES_QSTAT", None)
        else:
            os.environ["TRES_QSTAT"] = saved


def run(ctx) -> Checks:
    c = Checks("pools")
    with tempfile.TemporaryDirectory(prefix="tres-pools-") as tmp:
        tmp = Path(tmp)
        tally_checks(c, tmp)
        park_checks(c, tmp)
        status_checks(c)
        list_checks(c, tmp)
        trash_checks(c, tmp)
    return c


if __name__ == "__main__":
    main_for(run)
