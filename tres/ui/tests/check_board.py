"""Checks of Mission Control's numbers and the Queue board on random pools, against the engine before
plans/database.md (tres/core/tests/oracle.py): python -m tres.ui.tests.run --only board

The columns (how many, which, in which order, page by page), what a filter finds, the counts, the requests'
progress, the pool's tally; whole requests held in Stage and let go again; a 10-million-solve pool's helper.
"""
from __future__ import annotations

import json
import tempfile
import threading
import time
from pathlib import Path

from tres.core import board
from tres.core.pool import Pool
from tres.core.priority import Priority, is_stage_rule
from tres.core.problem_sets import problem_hash
from tres.core.tests import check_scale, oracle
from tres.core.tests.check_engine import RandomPool
from tres.core.tests.check_pool import CFGS, fake_bin, make_problems
from tres.ui import pool_api
from tres.ui.pool_api import PoolApi, PoolIndex
from tres.ui.tests.common import Checks, main_for


def run(ctx) -> Checks:
    c = Checks("board")
    with tempfile.TemporaryDirectory(prefix="tres-board-") as tmp:
        tmp = Path(tmp)
        random_boards(c, tmp)
        stage(c, tmp)
        adding(c, tmp)
        gone(c, tmp)
        large(c, tmp)
    return c


def random_boards(c, tmp: Path, pools: int = 120) -> None:
    probs = [(p, p.stem, problem_hash(p)) for p in make_problems(tmp / "pr", [f"p{i}" for i in range(5)])]
    wrong: dict = {"columns": [], "filters": [], "requests": [], "tally": []}
    for seed in range(pools):
        with tempfile.TemporaryDirectory(dir=tmp) as d:
            rp = RandomPool(Path(d) / "pool", probs, seed)
            rp.add()
            api = PoolApi(rp.pool.root)
            for _ in range(rp.rng.randint(2, 7)):
                rp.step()
                if rp.rng.random() < .5:
                    api.handle("GET", "board", {}, None)
            say = lambda k, x: wrong[k].append(f"seed {seed}: {x}")
            w = oracle.Work(rp.pool)
            prio = Priority(rp.pool)
            cur = prio.current()
            rk = oracle.Ranking(w, cur, rp.pool.seed, prio.read_first(cur.get("first")))
            queue, held = oracle.solve_lists(w, rk)
            ended = [x for _, x in oracle.completed(w)]
            ids = {"queue": queue, "stage": held, "completed": ended}
            cat = {x: w.done[f"{x}@{max(r for r in w.solves[x]['rounds'] if f'{x}@{r}' in w.done)}"]["category"] for x in ended}
            st, b = api.handle("GET", "board", {"limit": "500"}, None)
            if st != 200 or {k: b["counts"][k] for k in ids} != {k: len(v) for k, v in ids.items()}:
                say("columns", (st, b.get("counts"), {k: len(v) for k, v in ids.items()}))
                continue
            for k, want in ids.items():
                cards = b["columns"][k]["cards"]
                got = [x["solve"] for x in cards]
                if sorted(got) != sorted(want) or b["columns"][k]["total"] != len(want):
                    say("columns", f"{k}: {len(got)} of {len(want)}")
                pages = []
                for off in range(0, len(want) + 3, 3):
                    pages += [x["solve"] for x in api.handle("GET", "board", {"columns": k, "limit": "3", f"offset_{k}": str(off)}, None)[1]["columns"][k]["cards"]]
                if pages != got:
                    say("columns", f"{k}, page by page")
                if k == "completed":
                    if any(x["outcome"] != cat[x["solve"]] for x in cards) or [x["finished"] for x in cards] != sorted((x["finished"] for x in cards), reverse=True):
                        say("columns", "Completed: outcomes or order")
                else:
                    place = lambda i: (rk.tier(i), rk.first_pos[i] if i in rk.first_pos else -1, oracle.stable_rank(rp.pool.seed, "problem", w.solves[i]["problem"]) if i not in rk.first_pos else 0)
                    if [place(i) for i in got] != sorted(place(i) for i in got):
                        say("columns", f"{k}: order")
                    if any(x["parked"] != rk.parked_by(x["solve"]) or x["tags"] != sorted(w.solves[x["solve"]]["tags"]) or x["rounds"] != len(w.solves[x["solve"]]["rounds"]) for x in cards):
                        say("columns", f"{k}: cards")
            for flt in ("p1", "exact", "a", "timeout", "p2 LBFGS", "solved p1", "nothing", "RADIUS=2", (queue + ended + ["zz"])[0]):
                for k, all_ids in ids.items():
                    def hay(x):
                        s = w.solves[x]
                        return " ".join([w.problems[s["problem"]]["name"], w.configs[s["config"]]["label"], *s["tags"], x if len(flt) >= 16 else "", cat[x] if k == "completed" else ""]).lower()
                    want = [x for x in all_ids if all(q in hay(x) for q in flt.lower().split())]
                    col = api.handle("GET", "board", {"columns": k, "limit": "500", "filter": flt}, None)[1]["columns"][k]
                    if sorted(x["solve"] for x in col["cards"]) != sorted(want) or col["total"] != len(want):
                        say("filters", f"{k} {flt!r}: {col['total']} {len(want)}")
                    st, got = 200, None
                    try:
                        got = api._board_solves({"select": {"column": k, "filter": flt}}, k)
                    except Exception as e:
                        st = repr(e)
                    if st != 200 or sorted(got) != sorted(want):
                        say("filters", f"choose {k} {flt!r}: {st}")
            total, done = {}, {}
            for x, s in w.solves.items():
                for rid in set(s["requests"]):
                    total[rid] = total.get(rid, 0) + 1
                    done[rid] = done.get(rid, 0) + (f"{x}@{max(s['rounds'])}" in w.done)
            if {r["id"]: (r["solves"], r["done"]) for r in api.handle("GET", "requests", {}, None)[1]["requests"]} != {r: (total[r], done[r]) for r in total}:
                say("requests", "progress")
            t = api.tally()
            newest: dict = {}
            for a, row in w.done.items():
                if a in w.attempts and a.split("@")[1] >= newest.get(a.split("@")[0], ("",))[0]:
                    newest[a.split("@")[0]] = (a.split("@")[1], row["category"])
            pend = w.pending()
            free = [a for a in pend if not rk.parked(w.attempts[a][0])]
            want = {"solves": len(w.solves), "finished": len(newest), "to_run": len(pend), "staged": len(pend) - len(free),
                    "again": sum(w.attempts[a][1] != w.solves[w.attempts[a][0]]["rounds"][0] for a in free)}
            if {k: t[k] for k in want} != want:
                say("tally", (t, want))
            api.close()
    c(f"{pools} random pools: the board's columns, their cards and order, page by page, as before", not wrong["columns"], wrong["columns"][:3])
    c("... what a filter finds (problem, configuration, tag, outcome, id), and chooses", not wrong["filters"], wrong["filters"][:3])
    c("... the requests' progress", not wrong["requests"], wrong["requests"][:3])
    c("... the pool's tally", not wrong["tally"], wrong["tally"][:3])


def stage(c, tmp: Path) -> None:
    """A whole request added to Stage: one rule, not a list of its solves."""
    pool = Pool.init(tmp / "stage", uno_bin=fake_bin(tmp / "bin"), seed=1)
    probs = make_problems(tmp / "prs", ["s1", "s2", "s3"])
    pool.add_request(probs[:1], CFGS, tags=["old"])
    pool.add_request(probs, CFGS, tags=["new"], before_write=lambda req, n: board.hold_round(pool, req["round"], tag="new", via="check", change="add to Stage"))
    api = PoolApi(pool.root)
    counts = lambda: {k: v for k, v in api.handle("GET", "board", {}, None)[1]["counts"].items() if k in ("queue", "stage")}
    rules = lambda: [p for p in Priority(pool).current()["park"] if is_stage_rule(p)]
    b = api.handle("GET", "board", {}, None)[1]
    c("work added to Stage is held by one rule; what was in the Queue already stays there", counts() == {"queue": 3, "stage": 6} and len(rules()) == 1
      and all(x["parked"] == "held" for x in b["columns"]["stage"]["cards"]), (counts(), rules()))
    ids = [x["solve"] for x in b["columns"]["stage"]["cards"]]
    st, d = api.handle("POST", "board-move", {"solves": ids[:2], "to": "queue", "position": "top"}, {"solves": ids[:2], "to": "queue", "position": "top"})
    c("... some of it moved to the Queue, the rest stays", st == 200 and d["moved"] == 2 and counts() == {"queue": 5, "stage": 4} and len(rules()) == 1, (st, d, counts()))
    api.handle("POST", "board-move", {}, {"solves": ids[:1], "to": "stage"})
    c("... and one back", counts() == {"queue": 4, "stage": 5}, counts())
    api.handle("POST", "board-move", {}, {"select": {"column": "stage"}, "to": "queue", "position": "natural"})
    c("... all of it: the rule has gone too", counts() == {"queue": 9, "stage": 0} and not rules() and not Priority(pool).current()["park"], (counts(), Priority(pool).current()["park"]))
    saved, board.HAND_MAX = board.HAND_MAX, 4
    try:
        api.handle("POST", "add", {}, {"problems": {"paths": []}, "dry_run": True})
        pool.add_request(probs, CFGS, tags=["big"], time_limit=7, before_write=lambda req, n: board.hold_round(pool, req["round"], tag="big", via="check", change="x"))
        st, d = api.handle("POST", "board-move", {}, {"select": {"column": "stage"}, "to": "queue", "position": "top"})
        st2, d2 = api.handle("POST", "board-move", {}, {"select": {"column": "stage"}, "to": "queue", "position": "natural"})
        c("very much in Stage: not moved one by one; let go all at once", st == 409 and "too many" in d["error"] and st2 == 200 and d2["moved"] == 9
          and counts() == {"queue": 18, "stage": 0}, (st, d, st2, d2, counts()))
    finally:
        board.HAND_MAX = saved
    prio = Priority(pool)
    board.hold_round(pool, "20991231_235959", tag="soon", via="check", change="x")
    api.handle("POST", "board-move", {}, {"solves": [x["solve"] for x in api.handle("GET", "board", {}, None)[1]["columns"]["queue"]["cards"][:1]], "to": "queue", "position": "top"})
    c("a hold published before its request is there outlasts other people's moves", any(p["rounds"] == ["20991231_235959"] for p in prio.current()["park"] if is_stage_rule(p)))
    api.close()


def adding(c, tmp: Path) -> None:
    """While very much work is being added, the page goes on."""
    from tres.ui import library
    hs = library.REPO_ROOT / "problems" / "HS_model" / "hs071.nl"
    if not hs.is_file():
        return
    pool = Pool.init(tmp / "adding", uno_bin=fake_bin(tmp / "bin2"), seed=1)
    api, go, out = PoolApi(pool.root), threading.Event(), {}
    real = library.stream_configs

    def slow(spec, version=None):
        for i, x in enumerate(real(spec, version)):
            if i == 3000:
                go.wait(20)
            yield x
    body = {"problems": {"paths": ["problems/HS_model/hs071.nl"]}, "tag": "huge", "via": "page", "client_key": "k1",
            "configs": {"options": {"TR_radius": {"range": [1, 2], "n": 100}, "LS_backtracking_ratio": {"range": [0.1, 0.9], "n": 60}}}}
    library.stream_configs = slow
    try:
        ts = [threading.Thread(target=lambda k=k: out.update({k: api.handle("POST", "add", {}, dict(body))})) for k in (1, 2)]   # (and once more, by mistake)
        for t in ts:
            t.start()
        time.sleep(.3)
        t0 = time.time()
        st, b = api.handle("GET", "board", {}, None)
        took = time.time() - t0
        waiting = all(t.is_alive() for t in ts)
        go.set()
        for t in ts:
            t.join(30)
    finally:
        library.stream_configs = real
    b = api.handle("GET", "board", {}, None)[1]
    c("while 6,000 configurations are being added, the page's questions are answered", st == 200 and took < 1 and waiting, (st, took, waiting))
    c("... then they are there, once, though Add was asked twice", {out[1][0], out[2][0]} == {200} and b["counts"]["queue"] == 6000 and len(pool.request_files()) == 1
      and len(list(pool.path("requests.d").glob("*.db"))) == 1 and sum(bool(x[1].get("repeated")) for x in out.values()) == 1, (out, b["counts"]))
    st, d = api.handle("POST", "add", {}, {**body, "client_key": "k2", "to": "stage", "time_limit": 9})
    n = api.handle("GET", "board", {}, None)[1]["counts"]
    c("... very much work added to Stage", st == 200 and d["staged"] == 6000 and (n["queue"], n["stage"]) == (6000, 6000), (st, d, n))
    saved, pool_api.BUNDLE_MAX = pool_api.BUNDLE_MAX, 1000
    st, d = api.handle("GET", "export-work", {}, None)
    pool_api.BUNDLE_MAX = saved
    st2, d2 = api.handle("GET", "export-work", {}, None)
    c("... too large to send from the page: said, with what to do; else sent", st == 413 and "push work" in d["error"] and st2 == 200 and d2["requests"] == 2, (st, d, st2))
    st, d = api.handle("GET", "requests", {}, None)
    c("... and the list of requests says how many configurations each has", [(r["configs"], r["solves"], r["done"]) for r in d["requests"]] == [(6000, 6000, 0)] * 2, d)
    api.close()


HELPER = """
import os
os.environ["TRES_INDEX_DIR"] = sys.argv[2]
from tres.ui.pool_api import PoolApi, PoolIndex
import json as _j
pool = sys.argv[1]
ix = PoolIndex(pool, roots=[])
R["list cold"] = 0
d = ms("list cold", ix.list)
R["tally"] = {k: d["pools"][0]["tally"][k] for k in ("solves", "to_run", "staged", "finished")}
api = ix.api(d["pools"][0]["key"])
get = lambda sub, **q: api.handle("GET", sub, {k: str(v) for k, v in q.items()}, None)
post = lambda sub, body: api.handle("POST", sub, {}, body)
for _ in range(2):
    ms("list", ix.list); ms("overview", lambda: get("overview", limit=15)); st, b = ms("board", lambda: get("board", limit=100))
R["counts"] = b["counts"]
ms("deep page", lambda: get("board", columns="queue", limit=100, offset_queue=7_654_321))
R["found"] = ms("filter", lambda: get("board", columns="queue", limit=100, filter="p77 c123"))[1]["columns"]["queue"]["total"]
ms("filter again", lambda: get("board", columns="queue", limit=100, filter="p77 c123"))
last = get("board", columns="queue", limit=1, offset_queue=b["counts"]["queue"] - 1)[1]["columns"]["queue"]["cards"][0]["solve"]
R["move"] = ms("move ms", lambda: post("board-move", {"solves": [last], "to": "queue", "position": "top"}))[1]["moved"]
R["first"] = get("board", columns="queue", limit=1)[1]["columns"]["queue"]["cards"][0]["solve"] == last
ms("requests", lambda: get("requests")); ms("ranking", lambda: get("results-ranking"))
"""


def gone(c, tmp: Path) -> None:
    pool = Pool.init(tmp / "pools" / "gone", uno_bin=fake_bin(tmp / "bin3"), seed=1)
    pool.add_request(make_problems(tmp / "prg", ["g1"]), CFGS, tags=["g"])
    ix = PoolIndex(roots=[tmp / "pools"])
    ix.list()
    f = next(iter(ix._apis.values())).index.path
    there = Path(f).is_file()
    pool.root.rename(tmp / "elsewhere")
    left = [x["name"] for x in ix.list()["pools"] if x["name"] == "gone"]
    c("a pool that has gone takes its database with it", there and not left and not Path(f).exists(), (there, left))
    (tmp / "elsewhere").rename(pool.root)
    c("... and back, it is made again", [x["tally"]["solves"] for x in ix.list()["pools"] if x["name"] == "gone"] == [3] and Path(f).is_file())


def large(c, tmp: Path) -> None:
    pool = check_scale.big_pool(tmp / "big")
    (tmp / "ix").mkdir()
    r = check_scale.measure(HELPER, pool.root, tmp / "ix")
    n = check_scale.P * check_scale.C
    c("a 10-million-solve pool: its list entry, overview and board in under 100 ms each, the helper in under 150 MB", r.get("tally") == {"solves": n, "to_run": n, "staged": 0, "finished": 0}
      and max(r["list"], r["overview"], r["board"], r["deep page"]) < 100 and r["list cold"] < 2000 and r["mb"] < 150 and r["counts"]["queue"] == n, json.dumps(r))
    if "found" in r:
        c("... a search in it (p77 and p770 to p779, c123 and c1230 to c1239), a solve moved from its bottom to its top, in under a second", r["found"] == 11 * 11 and r["filter"] < 1000 and r["filter again"] < 200 and r["move ms"] < 1000 and r["move"] == 1 and r["first"], r)


if __name__ == "__main__":
    main_for(run)
