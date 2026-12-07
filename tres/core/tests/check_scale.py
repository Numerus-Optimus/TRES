"""Checks that TRES keeps up with very large pools (plans/database.md): python -m tres.ui.tests.run --only scale

10 million solves (1,000 problems x 10,000 configurations), made directly as files. What is measured runs in a
process of its own, so that its memory is its own.
"""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

from tres.core import pool as pool_mod
from tres.core.pool import RESULT_COLUMNS, Pool, config_id
from tres.core.tests.check_pool import fake_bin, make_problems
from tres.ui.tests.common import Checks, main_for

REPO = Path(__file__).resolve().parents[3]
P, C = 1_000, 10_000
BUILD = "2.9.3-aaaaaaaa"


def big_pool(root: Path, problems: int = P, configs: int = C) -> Pool:
    """A pool whose one request asks for problems x configs solves (no problem files, no UNO)."""
    pool = Pool.init(root, seed=1, share="private")
    pool.path("uno.d", "2.9.3.json").write_text(json.dumps({"label": "2.9.3", "version": "2.9.3", "bin": "/bin/true", "build": BUILD, "added": "x"}))
    cfg = {}
    for i in range(configs):
        o = {"hessian_model": ("exact", "LBFGS")[i % 2], "TR_radius": 1 + i / 1000}
        cfg[config_id(o)] = {"label": f"c{i}", "options": o, "preset_match": "custom"}
    req = {"format": 1, "id": "20261201T000000000000Z-x-1", "created": "x", "round": "20261201_000000", "again": False, "tags": ["big"], "by": "x", "via": "cli",
           "problems": [{"sha1": hashlib.sha1(str(i).encode()).hexdigest(), "name": f"p{i}", "path": f"problems/x/p{i}.nl"} for i in range(problems)],
           "configs": cfg, "settings": {"uno": "2.9.3", "time_limit": 20.0, "threads": 1}, "repeats": 1}
    pool.path("requests.d", f"{req['id']}.json").write_text(json.dumps(req))
    return pool


def measure(code: str, *args) -> dict:
    """Run code in a process of its own; it fills the dict R. Its peak memory is R["mb"]."""
    full = ("import json, resource, sys, time\nR = {}\ndef ms(name, f):\n    t = time.perf_counter(); v = f(); R[name] = round(1000 * (time.perf_counter() - t), 1); return v\n"
            + code + "\nR['mb'] = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss // 1024\nprint(json.dumps(R))\n")
    r = subprocess.run([sys.executable, "-c", full, *map(str, args)], cwd=REPO, capture_output=True, text=True, env=os.environ, timeout=300)
    try:
        return json.loads(r.stdout.splitlines()[-1])
    except (IndexError, ValueError):
        return {"error": (r.stderr or r.stdout)[-600:]}


ENGINE = """
import itertools
from tres.core.pool import Pool
from tres.core.priority import Priority, Ranking, op_first, op_park
from tres.core import board
pool = Pool(sys.argv[1]); prio = Priority(pool)
w = ms("open", lambda: pool.work(bits=True))
R["solves"] = w.n_solves
def rank():
    cur = prio.current()
    return Ranking(w, cur, pool.seed, prio.read_first(cur.get("first")))
rk = ms("rank", rank)
take = lambda k=500: [a for _, a, *_ in itertools.islice(rk.run(), k)]
one = ms("take", take)
ms("counts", rk.counts)
for a in one: w.mark_done(a, {})
two = ms("take more", take)
R["apart"] = not set(one) & set(two)
R["left"] = rk.counts()["pending"]
prio.apply(op_first({"configs": {"where": {"hessian_model": "LBFGS"}}, "problems": {"names": [f"p{i}" for i in range(0, 1000, 2)]}}, "half"), via="check", change="x")
prio.apply(op_park({"problems": {"names": [f"p{i}" for i in range(100)]}}), via="check", change="x")
rk = ms("rank again", rank)
ms("take by rule", take)
R["rules"] = [w.configs[w.record(*w.place(a[:a.index("@")]))["config"]]["options"]["hessian_model"] for a in take(50)] == ["LBFGS"] * 50
R["by_tier"] = ms("count by rule", rk.counts)
last = w.sid(list(rk.slots())[-1], 4321)
R["moved"] = ms("move to top", lambda: board.move(pool, w, [last], to="queue", position="top", via="check"))["moved"]
rk = rank()
R["first"] = take(1)[0].startswith(last)
"""


ADD = """
from pathlib import Path
from tres.core.pool import Pool
from tres.ui import library
pool = Pool(sys.argv[1]); files = sorted(Path(sys.argv[2]).glob("*.nl"))
spec = {"options": {"hessian_model": "all", "TR_radius": {"range": [1, 100], "n": 100}, "LS_backtracking_ratio": {"range": [0.1, 0.9], "n": 100}}}
R["out"] = ms("add", lambda: pool.add_request(files, ((None, o) for o in library.stream_configs(spec, "2.9.3")), tags=["huge"]))
"""
RUN = """
import os
from tres.core.dispatch import Runner
from tres.core.pool import Pool
r = Runner(Pool(sys.argv[1]), cores=4, pin=False, verbose=False, max_solves=60)
R["code"] = ms("run", r.run)
R["done"] = r.work.n_done
"""


def run(ctx) -> Checks:
    c = Checks("scale")
    with tempfile.TemporaryDirectory(prefix="tres-scale-") as tmp:
        tmp = Path(tmp)
        engine(c, tmp)
        added(c, tmp)
        resumed(c, tmp)
    return c


OPEN = """
from tres.core.pool import Pool
w = ms("open", lambda: Pool(sys.argv[1]).work(bits=True))
R["done"], R["from"] = w.n_done, w.snapshot
"""


def resumed(c, tmp: Path) -> None:
    """A runner that starts on a pool with 1.2 million results."""
    pool = big_pool(tmp / "resumed", 100, 20_000)
    w = pool.work(bits=True)
    n, header = 1_200_000, ",".join(RESULT_COLUMNS)
    tail = "," * (len(RESULT_COLUMNS) - 1)
    with open(pool.path("results.d", "n.1.csv"), "w") as fh:
        fh.write(header + "\n")
        done = 0
        for slot in w.slots.values():
            for k in slot.all:
                fh.write(f"{w.sid(slot, k)}@20261201_000000{tail}\n")
                done += 1
                if done == n:
                    break
            if done == n:
                break
    a = measure(OPEN, pool.root)
    b = measure(OPEN, pool.root)
    c("a runner starts on 1.2 million results in under 10 s and 100 MB", a.get("done") == n and a["open"] < 10_000 and a["mb"] < 100, a)
    c("... and the next one, from the snapshot of what is done, in under half a second", b.get("done") == n and b["from"] == n and b["open"] < 500, b)


def added(c, tmp: Path) -> None:
    """10 million solves added as Build adds them (200 problems x 50,000 configurations), and run."""
    pool = Pool.init(tmp / "added", uno_bin=fake_bin(tmp / "bin"), seed=1)
    make_problems(tmp / "pr", [f"q{i}" for i in range(200)])
    r = measure(ADD, pool.root, tmp / "pr")
    size = sum(f.stat().st_size for f in pool.path("requests.d").iterdir()) / 1e6
    c("10 million solves added in under 8 s and 150 MB; the request takes under 20 MB of disk", (r.get("out") or {}).get("new_attempts") == 10_000_000 and r["add"] < 8000 and r["mb"] < 150
      and size < 20 and len(list(pool.path("requests.d").iterdir())) == 2, (r, size))
    r = measure(RUN, pool.root)
    rows = [x for f in pool.path("results.d").glob("*.csv") for x in f.read_text().splitlines()[1:]]
    c("... a runner starts on them and runs 60 in under 5 s and 100 MB", r.get("code") == 0 and r["done"] == 60 == len(rows) and r["run"] < 5000 and r["mb"] < 100, r)
    r = measure(RUN, pool.root)
    w = pool.work(bits=True)
    c("... the next one goes on from there", r.get("done") == 120 == w.n_done and w.n_attempts == 10_000_000, r)
    before = pool_mod.write_atomic

    def crash(path, *a, **k):
        raise OSError("no more disk") if path.parent.name == "requests.d" else before(path, *a, **k)
    pool_mod.write_atomic = crash
    try:
        pool.add_request(sorted((tmp / "pr").glob("*.nl"))[:2], ((None, {"hessian_model": "exact", "TR_radius": i / 10}) for i in range(1, 6000)), tags=["x"])
        ok = False
    except OSError:
        ok = True
    finally:
        pool_mod.write_atomic = before
    w = pool.work(bits=True)
    c("... a crash before a large request is complete: it does not count, and the pool goes on", ok and w.n_attempts == 10_000_000 and not w.errors
      and not list(pool.path("requests.d").glob(".*")), list(pool.path("requests.d").iterdir()))


def engine(c, tmp: Path) -> None:
    pool = big_pool(tmp / "big")
    r = measure(ENGINE, pool.root)
    n = P * C
    c("10 million solves: opened in under 2 s and 150 MB", r.get("solves") == n and r["open"] < 2000 and r["mb"] < 150, r)
    if r.get("solves") != n:
        return
    c("... 500 taken in under 50 ms, and again; counted in under 100 ms", max(r["take"], r["take more"]) < 50 and r["counts"] < 100 and r["rank"] < 100 and r["apart"] and r["left"] == n - 500, r)
    c("... under rules (a tier by option and problem, problems parked): in under half a second", r["rank again"] < 100 and r["take by rule"] < 500 and r["count by rule"] < 500 and r["rules"]
      and r["by_tier"]["parked"] == 100 * C and r["by_tier"]["pending"] + r["by_tier"]["parked"] == n - 500, r)
    c("... one moved from the bottom to the top in under 2 s", r["moved"] == 1 and r["first"] and r["move to top"] < 2000, r)


if __name__ == "__main__":
    main_for(run)
