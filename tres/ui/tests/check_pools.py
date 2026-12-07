"""Checks of what Mission Control's boxes rest on (plans/mission_control.md):
python -m tres.ui.tests.run --only pools

The tally (tres/core/tally.py): counted from a pool's files, it equals the full view (pool.Work, the
Queue board) for repeats, two time limits, work asked for twice, a new round, a solve run again,
rows written twice, a row half written, and Stage; it follows a pool that grows. The status word of
a pool, one case each, and the pool list's new fields.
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
    return {"solves": len(w.solves), "problems": len(w.problems), "configs": len(w.configs), "finished": len(newest),
            "outcomes": dict(Counter(cat for _, cat in newest.values())), "to_run": len(pend),
            "again": sum(1 for a in pend if w.attempts[a][0] in newest), "staged": PoolApi(str(pool.root)).counts()["staged"]}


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
            wr.writerow({**line, "attempt": f"{solve}@{rnd}", "solve": solve, "round": rnd, "category": "crash"})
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
            wr.writerow({**line, "attempt": f"{s}@{rnd}", "solve": s, "round": rnd, "category": cat})
    got = same(c, "two rounds of one solve, the newer read first", two, Tally(two))
    c("…the newest round's outcome counts", got["outcomes"].get("solved") == 1 and not got["outcomes"].get("timeout"), got)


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


def run(ctx) -> Checks:
    c = Checks("pools")
    with tempfile.TemporaryDirectory(prefix="tres-pools-") as tmp:
        tmp = Path(tmp)
        tally_checks(c, tmp)
        status_checks(c)
        list_checks(c, tmp)
    return c


if __name__ == "__main__":
    main_for(run)
