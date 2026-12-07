"""Checks of the database of finished solves (tres/core/index.py) and the Results tab's numbers from it
(tres/ui/results.py): python -m tres.ui.tests.run --only index

On random pools (check_engine.py) what it says must be what the result files say, worked out here the slow way;
where a pool has no repeats, also what the tab said before plans/database.md (oracle.py). Then: killed again and
again while it reads, several processes reading at once, files that shrink, a damaged database, another pool's.
"""
from __future__ import annotations

import collections
import csv
import json
import multiprocessing as mp
import os
import random
import signal
import tempfile
import time
from pathlib import Path

from tres.core import index as index_mod
from tres.core import report
from tres.core.classify import TIME_SOURCES, charged_time
from tres.core.index import CATS, Index, group_key
from tres.core.pool import RESULT_COLUMNS, Pool, PoolError
from tres.core.problem_sets import problem_hash
from tres.core.tests import oracle
from tres.core.tests.check_engine import RandomPool
from tres.core.tests.check_pool import make_problems
from tres.ui.results import Results
from tres.ui.tests.common import Checks, main_for


def num(v):
    return float(v) if v not in ("", None) else None


def reference(rows: list) -> dict:
    """group -> {(sha, configuration): (round, repeat, category, rewritten, times)}, from rows in the order they came."""
    solves: dict = {}
    for r in rows:
        if not r.get("problem_sha") or not r.get("config_id"):
            continue
        k = (group_key(r), r["problem_sha"], int(float(r["repeat"] or 0)), r["config_id"])
        if k in solves and r["round"] <= solves[k]["round"]:
            continue
        solves[k] = r
    cells: dict = collections.defaultdict(dict)
    for (g, sha, rep, cid), r in sorted(solves.items(), key=lambda kv: kv[0][2]):
        old = cells[g].get((sha, cid))
        if old is None or r["round"] > old[0]:
            t = tuple(charged_time(source=s, time_limit=num(r["time_limit"]), timed_out=r["timed_out"] in ("1", "True"), optimization_status=r["optimization_status"],
                                   cpu_seconds=num(r["proc_cpu_time"]), solve_time=num(r["solve_time"]), wall_time=num(r["wall_time"])) for s in TIME_SOURCES)
            cells[g][(sha, cid)] = (r["round"], rep, r["category"], bool(r["rewritten"]), t, r["problem"])
    return {"cells": cells, "outcomes": collections.Counter(r["category"] for r in solves.values()), "solves": solves}


class NoLabels:
    def get(self, cid, default=None):
        return {"label": f"L{cid}"}


def differs(index: Index, ref: dict) -> list:
    """What the database says otherwise than the result files."""
    bad, res = [], Results(index)
    if {k: n for k, n in index.outcomes().items()} != {k: n for k, n in ref["outcomes"].items() if n}:
        bad.append(f"outcomes {index.outcomes()} {dict(ref['outcomes'])}")
    if {g["key"]: g["solves"] for g in res.summary()} != {g: len(c) for g, c in ref["cells"].items()}:
        bad.append("groups")
        return bad
    for g, cells in ref["cells"].items():
        probs = {sha for sha, _ in cells}
        for source in TIME_SOURCES:
            si = TIME_SOURCES.index(source)
            for common in (False, True):
                n_cfg = len({c for _, c in cells})
                per = collections.Counter(sha for sha, _ in cells)
                use = {k: v for k, v in cells.items() if not common or per[k[0]] == n_cfg}
                want: dict = {}
                for (sha, cid), v in use.items():
                    t = want.setdefault(cid, [0, 0, 0.0, 0])
                    t[0] += 1
                    t[1] += v[2] == "solved"
                    t[2] += v[4][si]
                    t[3] += v[3]
                rk = res.ranking(g, source, NoLabels(), common=common)
                got = {r["config_id"]: [r["n_done"], r["n_solved"], r["cum_time"], r["n_rewritten"]] for r in rk["rows"]}
                if set(got) != set(want) or any(abs(a - b) > 1e-6 for c in want for a, b in zip(got[c], want[c])):
                    bad.append(f"ranking by {source}{', common problems' if common else ''}")
                order = [(not (common or r["n_done"] == len(probs)), -r["n_solved"] / r["n_done"], round(r["cum_time"], 6)) for r in rk["rows"]]
                if order != sorted(order):
                    bad.append("the ranking's order")
        gr = res.grid(g, "cpu", NoLabels())
        names = {v[5]: sha for (sha, _), v in cells.items()}
        for row, c in zip(gr["rows"], gr["configs"]):
            for ch, name in zip(row, gr["problems"]):
                v = cells.get((names[name], c["config_id"]))
                if ch != ("-" if v is None else {"solved": "s", "unsolved": "u", "timeout": "t", "invalid": "i", "crash": "c"}[v[2]]):
                    bad.append(f"grid {name} {c}")
        ids = sorted({c for _, c in cells})[:2]
        if len(ids) == 2:
            s = res.compare(g, "cpu", NoLabels(), *ids)["summary"]
            both = [(cells[(sha, ids[0])], cells[(sha, ids[1])]) for sha in probs if (sha, ids[0]) in cells and (sha, ids[1]) in cells]
            if s["both"] != sum(a[2] == b[2] == "solved" for a, b in both) or s["neither"] != sum(a[2] != "solved" and b[2] != "solved" for a, b in both):
                bad.append("compare")
        (sha, cid), v = next(iter(cells.items()))
        hit = res.cell(g, cid, v[5])
        if hit is None or hit[0] not in names.values() or hit[2:] != (v[0], v[1], v[2]):
            bad.append(f"cell {hit} {v}")
    n = index.newest(10 ** 6)
    if len(n) != len(ref["solves"]) or [x[5] for x in n] != sorted((x[5] for x in n), reverse=True) \
            or index.newest(3, 2) != n[2:5] or index.newest(10 ** 6, cat="timeout") != [x for x in n if x[4] == "timeout"]:
        bad.append("the newest")
    return bad


def run(ctx) -> Checks:
    c = Checks("index")
    with tempfile.TemporaryDirectory(prefix="tres-index-check-") as tmp:
        tmp = Path(tmp)
        random_pools(c, tmp)
        reports(c, tmp)
        crashes(c, tmp)
        files(c, tmp)
    return c


def reports(c, tmp: Path, pools: int = 60) -> None:
    """A very large pool's report, from the database, is what it would be from the rows."""
    probs = [(p, p.stem, problem_hash(p)) for p in make_problems(tmp / "pr2", [f"p{i}" for i in range(5)])]
    wrong, seen, saved = [], 0, report.BY_HAND
    for seed in range(pools):
        with tempfile.TemporaryDirectory(dir=tmp) as d:
            rp = RandomPool(Path(d) / "pool", probs, seed)
            rp.add()
            for _ in range(rp.rng.randint(3, 7)):
                rp.rng.choice([rp.add, rp.rerun, rp.rows, rp.rows])()
            w = oracle.Work(rp.pool)
            sels = [None, {"tags": ["a"]}, {"problems": {"names": ["p1", "p3"]}}, {"configs": {"where": {"hessian_model": "exact"}}}, {"solves": sorted(w.solves)[:9]}]
            for k, sel in enumerate(sels):
                got = []
                for most in (saved, 0):
                    report.BY_HAND = most
                    try:
                        r = report.build_report(rp.pool, f"r{k}-{most}", sel, split=True, repeats="first")
                    except PoolError as e:
                        got.append(str(e))
                        continue
                    finally:
                        report.BY_HAND = saved
                    tables = {}
                    for f in sorted(Path(r["report"]).glob("summary*.csv")):
                        if "common" not in f.name:
                            with open(f, newline="") as fh:
                                tables[f.name] = [{x: v for x, v in row.items()} for row in csv.DictReader(fh)]
                    md = (Path(r["report"]) / "ranking.md").read_text()
                    n = json.loads((Path(r["report"]) / "selection.json").read_text())["counts"]
                    got.append((tables, {x: n[x] for x in ("solves_selected", "rows_used", "not_done")}, [(g["key"], g["configs"], g["common_problems"]) for g in r["groups"]], md.count("\n| ")))
                if isinstance(got[0], str) or isinstance(got[1], str):
                    if got[0] != got[1]:
                        wrong.append((seed, k, got))
                    continue
                seen += 1

                def plain(tables):
                    return {f: {r["config_id"]: {x: (round(float(v), 4) if x.startswith(("cum", "rel")) else v) for x, v in r.items() if x != "rank"} for r in t} for f, t in tables.items()}

                def order(t):
                    return [(r["complete"], r["reliability"], round(float(r["cum_solve_time"]), 4)) for r in t]
                if plain(got[0][0]) != plain(got[1][0]) or got[0][1:3] != got[1][1:3] or any(order(t) != order(got[1][0][f]) for f, t in got[0][0].items()):
                    wrong.append((seed, k, got[0][1:3], got[1][1:3]))
    c("a very large pool's report, from the database, is as one from the rows", not wrong and seen > pools, (seen, wrong[:2]))


def random_pools(c, tmp: Path, pools: int = 120) -> None:
    probs = [(p, p.stem, problem_hash(p)) for p in make_problems(tmp / "pr", [f"p{i}" for i in range(5)])]
    wrong, live, before, rows_seen, batch = [], [], [], 0, index_mod.BATCH
    for seed in range(pools):
        index_mod.BATCH = 3 if seed % 3 else batch            # a few rows at a time, too
        with tempfile.TemporaryDirectory(dir=tmp) as d:
            rp = RandomPool(Path(d) / "pool", probs, seed)
            rp.add()
            kept = Index(rp.pool, Path(d) / "kept.db")
            arrived: list = []
            o = oracle.Work(rp.pool, read_results=False)
            for _ in range(rp.rng.randint(3, 8)):
                rp.rng.choice([rp.add, rp.rerun, rp.rows, rp.rows, rp.rows])()
                o.read_results(on_row=arrived.append)
                kept.sync()
            live += [f"seed {seed}: {x}" for x in differs(kept, reference(arrived))]
            rows: list = []
            old = oracle.Results()
            oracle.Work(rp.pool, read_results=False).read_results(on_row=lambda r: (rows.append(r), old.add(r)))
            rows_seen += len(rows)
            fresh = Index(rp.pool, Path(d) / "fresh.db")
            while not fresh.sync(0.0):                        # a little at a time
                pass
            wrong += [f"seed {seed}: {x}" for x in differs(fresh, reference(rows))]
            if not any(int(r["repeat"] or 0) for r in rows):
                for key in old.groups:
                    a, b = old.ranking(key, "cpu", {})["rows"], Results(fresh).ranking(key, "cpu", {})["rows"]
                    if {x["config_id"]: (x["n_done"], x["n_solved"], round(x["cum_time"], 5), x["complete"]) for x in a} \
                            != {x["config_id"]: (x["n_done"], x["n_solved"], round(x["cum_time"], 5), x["complete"]) for x in b}:
                        before.append(f"seed {seed}")
            kept.close()
            fresh.close()
    index_mod.BATCH = batch
    c(f"{pools} random pools: groups, rankings (every time source, common problems), grid, comparison, outcomes, the newest, as the result files say",
      not wrong and rows_seen > 2000, (rows_seen, wrong[:3]))
    c("... read as they arrive", not live, live[:3])
    c("... the ranking as the Results tab had it before", not before, before[:3])


# --------------------------------------------------------------------------- #
def big_files(pool: Pool, n: int, files: int = 3) -> None:
    """n results, in several files."""
    rng = random.Random(1)
    for k in range(files):
        with open(pool.path("results.d", f"node{k}.{k}.csv"), "w", newline="") as fh:
            w = csv.DictWriter(fh, fieldnames=RESULT_COLUMNS, restval="")
            w.writeheader()
            for i in range(k, n, files):
                w.writerow({"attempt": f"{i:024x}@20261206_000000", "round": "20261206_000000", "repeat": 0, "problem": f"hs{i % 121:03d}", "problem_sha": f"{i % 121:040x}",
                            "config_id": f"{i // 121:012x}", "uno_build": "b", "time_limit": 20.0, "threads": 1, "cpu_model": "AMD EPYC", "node": f"node{k}", "job": k,
                            "finished": f"2026-12-06T{i // 3600 % 24:02d}:{i // 60 % 60:02d}:{i % 60:02d}Z", "category": rng.choice(CATS[:3]), "wall_time": rng.random(),
                            "solve_time": rng.random(), "proc_cpu_time": rng.random(), "timed_out": "False"})


def sound(index: Index, n: int) -> tuple:
    return (index.q1("PRAGMA integrity_check")[0], index.q1("SELECT count(*) FROM solve")[0] == n, index.q1("SELECT sum(n) FROM tally")[0] == n,
            sum(index.outcomes().values()) == n, index.q1("SELECT sum(n) FROM prob")[0] == n, index.behind()[0] == index.behind()[1])


GOOD = ("ok", True, True, True, True, True)


def _read(root, path):
    index_mod.BATCH = 100
    Index(Pool(root), path).sync()


def crashes(c, tmp: Path) -> None:
    pool = Pool.init(tmp / "crash", seed=1, share="private")
    n = 60_000
    big_files(pool, n)
    ctx, rng, kills = mp.get_context("fork"), random.Random(3), 0
    db = tmp / "crash.db"
    for _ in range(400):
        p = ctx.Process(target=_read, args=(pool.root, db))
        p.start()
        p.join(rng.uniform(.01, .15))
        if not p.is_alive():
            break
        os.kill(p.pid, signal.SIGKILL)
        p.join()
        kills += 1
    i = Index(pool, db)
    i.sync()
    c("killed again and again while it reads: nothing lost, nothing counted twice", kills >= 5 and sound(i, n) == GOOD, (kills, sound(i, n)))
    i.close()
    db = tmp / "many.db"
    ps = [ctx.Process(target=_read, args=(pool.root, db)) for _ in range(4)]
    for p in ps:
        p.start()
    for p in ps:
        p.join(120)
    i = Index(pool, db)
    c("four processes reading the same results into it at once", all(p.exitcode == 0 for p in ps) and sound(i, n) == GOOD, ([p.exitcode for p in ps], sound(i, n)))
    i.close()
    t0 = time.time()
    i = Index(pool, tmp / "speed.db")
    i.sync()
    s = time.time() - t0
    c("... at 20,000 results a second or more", n / s > 20_000, f"{n / s:.0f}")
    i.close()


def files(c, tmp: Path) -> None:
    pool = Pool.init(tmp / "files", seed=1, share="private")
    big_files(pool, 3000)
    db = tmp / "files.db"
    i = Index(pool, db)
    i.sync()
    ok = sound(i, 3000)
    f = sorted(pool.path("results.d").glob("*.csv"))[0]
    lines = f.read_text().splitlines(keepends=True)
    f.write_text("".join(lines[:501]))
    i.sync()
    c("a results file that became shorter: all read again", ok == GOOD and sound(i, 2500) == GOOD, sound(i, 2500))
    i.close()
    for what, text in (("damaged", b"not a database at all" * 500), ("empty", b"")):
        db.write_bytes(text)
        for x in ("-wal", "-shm"):
            Path(str(db) + x).unlink(missing_ok=True)
        i = Index(pool, db)
        i.sync()
        c(f"a database that is {what}: made again", sound(i, 2500) == GOOD, sound(i, 2500))
        i.close()
    other = Pool.init(tmp / "other", seed=2, share="private")
    big_files(other, 60)
    i = Index(other, db)
    i.sync()
    c("another pool's database in its place (a pool deleted and made anew): made again", sound(i, 60) == GOOD, sound(i, 60))
    i.close()
    c("only its user can read it", (os.stat(db).st_mode & 0o777) == 0o600)
    saved = {k: os.environ.pop(k, None) for k in ("TRES_INDEX_DIR", "HOME")}
    real = index_mod._filesystem
    try:
        os.environ["HOME"] = str(tmp / "home")
        (tmp / "home").mkdir()
        got = []
        for kinds in ({"home": "ext4"}, {"home": "gpfs", "/tmp": "xfs"}, {"home": "nfs4", "/tmp": "tmpfs", "/var": "gpfs"}):
            index_mod._filesystem = lambda p, kinds=kinds: kinds["home"] if str(p).startswith(str(tmp / "home")) else kinds.get("/var") if str(p).startswith("/var") else kinds.get("/tmp", "")
            d = index_mod.index_dir()
            got.append(None if d is None else str(d).replace(str(tmp / "home"), "~"))
        c("it lies on a local disk: the home directory's, else /tmp's; on none, in memory", got == ["~/.tres/index", f"/tmp/tres-{os.getuid()}/index", None], got)
    finally:
        index_mod._filesystem = real
        for k, v in saved.items():
            if v is not None:
                os.environ[k] = v


if __name__ == "__main__":
    main_for(run)
