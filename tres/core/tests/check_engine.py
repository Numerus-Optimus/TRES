"""Checks of the engine, the pool's work, order and counts, against the one it replaced:
python -m tres.ui.tests.run --only engine

Random pools (overlapping requests, again, reruns, repeats, duplicate and unknown rows, a row being written,
tiers, park rules, Stage, hand-placed solves) on which the engine must say what oracle.py, a frozen copy of
the one before plans/database.md, says. What differs by design is checked by itself:
  - inside a problem, waiting solves go by configuration, not by a hash of each solve;
  - rows no request names are counted apart, and are no "done" solves.
"""
from __future__ import annotations

import collections
import csv
import json
import random
import tempfile
from pathlib import Path

from tres.core import bits, board, priority, snapshot
from tres.core.configs import ConfigFile, Configs, ConfigWriter
from tres.core import pool as pool_mod
from tres.core.pool import RESULT_COLUMNS, Pool
from tres.core.priority import Priority
from tres.core.problem_sets import problem_hash
from tres.core.tests import oracle
from tres.core.tests.check_pool import make_problems
from tres.ui.tests.common import Checks, main_for

BUILD = "2.9.3-aaaaaaaa"
POOLS = 300
INGS = {"hessian_model": ["exact", "LBFGS", "identity"], "globalization_mechanism": ["LS", "TR"],
        "inertia_correction_strategy": ["primal", "none"]}
TAGS = ["a", "b", "c"]
CATS = ["solved", "solved", "unsolved", "timeout", "crash"]


class RandomPool:
    """A pool made at random, grown a step at a time."""

    def __init__(self, root: Path, problems: list, seed: int):
        self.rng = random.Random(seed)
        self.pool = Pool.init(root, seed=seed, share="private")
        fmt = 1 + seed % 2                                          # pools of both formats
        self.pool.path("pool.json").write_text(json.dumps({**self.pool.meta(), "format": fmt}))
        oracle.solve_id = lambda *a: pool_mod.solve_id(*a, fmt)     # (the old engine knows only format 1)
        self.pool.path("uno.d", "2.9.3.json").write_text(json.dumps(
            {"label": "2.9.3", "version": "2.9.3", "bin": "/bin/true", "build": BUILD, "added": "x"}))
        self.problems = problems                                    # (path, name, sha)
        self.cpu = self.rng.choice(["Some, CPU", "Some CPU"])
        opts = [{k: self.rng.choice(v) for k, v in INGS.items()} for _ in range(8)]
        opts = [{**o, **({"TR_radius": self.rng.choice([1, 2.5, 10])} if self.rng.random() < .5 else {})} for o in opts]
        opts += [{"preset": "ipopt"}, {"preset": "filtersqp", "linear_solver": "MA57"}]
        self.entries = Pool._config_entries([(None, o) for o in opts], include_deferred=True)[0]
        self.t, self.node = 0, 0
        self.half = ["", ',"half a ']

    def _write(self, req: dict) -> None:
        self.t += self.rng.randint(1, 70)
        stamp = f"2026120{1 + self.t // 86400}T{self.t // 3600 % 24:02d}{self.t // 60 % 60:02d}{self.t % 60:02d}000000Z"
        req = {"format": 1, "created": "x", "round": stamp[:8] + "_" + stamp[9:15], "by": "x", "via": "cli", **req, "id": f"{stamp}-h-1"}
        self.pool.path("requests.d", f"{req['id']}.json").write_text(json.dumps(req))

    def add(self) -> None:
        r = self.rng
        ps = r.sample(self.problems, r.randint(1, len(self.problems)))
        es = r.sample(self.entries, r.randint(1, len(self.entries)))
        self._write({"again": r.random() < .25, "tags": r.sample(TAGS, r.randint(0, 2)),
                     "problems": [{"path": str(p), "name": n, "sha1": s} for p, n, s in ps],
                     "configs": {e["id"]: {k: e[k] for k in ("label", "options", "preset_match")} for e in es},
                     "settings": {"uno": "2.9.3", "time_limit": r.choice([5.0, 20.0]), "threads": r.choice([1, 1, 2])},
                     "repeats": r.choice([1, 1, 1, 2, 3])})

    def rerun(self) -> None:
        w = oracle.Work(self.pool)
        if not w.solves:
            return
        skey = self.rng.choice(sorted(w.settings))
        sol = [s for s in w.solves.values() if s["settings"] == skey]
        sol = self.rng.sample(sol, self.rng.randint(1, min(5, len(sol))))
        st = w.settings[skey]
        self._write({"kind": "rerun", "again": True, "tags": [], "repeats": 0,
                     "problems": [{"path": w.problems[x]["paths"][0], "name": w.problems[x]["name"], "sha1": x} for x in sorted({s["problem"] for s in sol})],
                     "configs": {s["config"]: w.configs[s["config"]] for s in sol},
                     "settings": {"uno": st["uno"], "time_limit": st["time_limit"], "threads": st["threads"]},
                     "solves": [{"problem": s["problem"], "config": s["config"], "repeat": s["repeat"]} for s in sol]})

    def rows(self) -> None:
        """Some attempts done, in a new results file or an old one; some twice, some nobody asked for, one half-written."""
        r, w = self.rng, oracle.Work(self.pool)
        todo = r.sample(sorted(w.attempts), int(len(w.attempts) * r.random() * .6))
        self.node = max(1, self.node + r.choice([0, 1]))
        f = self.pool.path("results.d", f"n{self.node}.{self.node}.csv")
        new = not f.exists()
        with open(f, "a", newline="") as fh:
            out = csv.DictWriter(fh, fieldnames=RESULT_COLUMNS, restval="", extrasaction="ignore")
            if new:
                out.writeheader()
            if r.random() < .15 and todo:                           # a runner killed while it wrote a row, and back
                fh.write(f"{todo[0]},x,y" + r.choice(self.half))
            for a in todo:
                sid, rnd = w.attempts[a]
                s = w.solves[sid]
                st = w.settings[s["settings"]]
                self.t += 1
                row = {"attempt": a, "solve": sid, "round": rnd, "repeat": s["repeat"], "problem": w.problems[s["problem"]]["name"],
                       "problem_sha": s["problem"], "config_id": s["config"], "uno_build": st["build"], "time_limit": st["time_limit"], "threads": st["threads"],
                       "cpu_model": self.cpu, "core_kind": "uniform", "node": f"n{self.node}", "job": str(self.node),
                       "started": "x", "finished": f"2026-12-06T00:{self.t // 60 % 60:02d}:{self.t % 60:02d}Z", "category": r.choice(CATS),
                       "detail": "two\nlines" if r.random() < .02 else "", "wall_time": round(r.random(), 4), "solve_time": round(r.random(), 4),
                       "proc_cpu_time": round(r.random(), 4), "timed_out": "False", "optimization_status": "Success"}
                out.writerow(row)
                if r.random() < .05:
                    out.writerow({**row, "category": "unsolved"})
                if r.random() < .03:
                    out.writerow({**row, "attempt": f"{r.getrandbits(64):016x}@{rnd}", "config_id": f"{r.getrandbits(48):012x}"})

    def selector(self, w) -> dict:
        r = self.rng
        sel: dict = {}
        if r.random() < .3:
            sel["tags"] = r.sample(TAGS, r.randint(1, 2))
        if r.random() < .3:
            sel["problems"] = r.choice([{"names": [r.choice(self.problems)[1], "nope"]}, {"min_vars": r.randint(3, 8)},
                                        {"max_vars": r.randint(3, 8), "min_cons": 1}])
        if r.random() < .4:
            e = r.choice(self.entries)
            sel["configs"] = r.choice([{"ids": [e["id"]]}, {"labels": [e["label"]]}, {"preset": ["ipopt", "custom"]},
                                       {"where": {"hessian_model": r.choice(["exact", ["LBFGS", "identity"]])}}])
        if r.random() < .25:
            sel["settings"] = r.choice([{"time_limit": 5}, {"threads": [1]}, {"repeat": r.choice([0, 1])}, {"uno": "2.9.3"}])
        if r.random() < .15 and w.solves:
            sel["solves"] = r.sample(sorted(w.solves), min(len(w.solves), r.randint(1, 6))) + ["ffffffffffffffff"]
        return sel

    def reorder(self) -> None:
        r, w, prio = self.rng, oracle.Work(self.pool), Priority(self.pool)
        ids = sorted(w.solves)

        def op(v):
            v["tiers"] = [{**self.selector(w), "name": f"t{i}"} for i in range(r.randint(0, 3))]
            park = [self.selector(w) or {"tags": ["zzz"]} for _ in range(r.randint(0, 2))]
            v["park"] = park
            first = r.sample(ids, r.randint(0, min(6, len(ids))))
            v["first"] = prio.store_first(first + ["eeeeeeeeeeeeeeee"]) if first else None
            held = r.sample(ids, r.randint(0, min(8, len(ids))))
            released = r.sample(ids, r.randint(0, min(8, len(ids))))
            return priority.with_stage(v, prio.store_stage(held, released))
        prio.apply(op, via="check", change="at random")

    def step(self) -> None:
        self.rng.choice([self.add, self.add, self.rerun, self.rows, self.rows, self.reorder])()


# --------------------------------------------------------------------------- #
def same_work(o, n) -> list:
    """What the new Work says otherwise than the old one."""
    bad = []
    if set(o.attempts) != set(n.attempts) or any(tuple(n.attempts[a]) != tuple(v) for a, v in o.attempts.items()):
        bad.append(f"attempts: {len(o.attempts)} {len(n.attempts)}")
    if set(o.solves) != set(n.solves):
        return bad + [f"solves: {len(o.solves)} {len(n.solves)}"]
    for sid, s in o.solves.items():
        t = n.solves[sid]
        d = [k for k in ("problem", "config", "settings", "repeat", "tags", "rounds", "requests") if s[k] != t[k]]
        if d:
            bad.append(f"solve {sid}: {[(k, s[k], t[k]) for k in d]}")
            break
    if o.settings != n.settings or set(o.configs) != set(n.configs) or any(o.configs[c]["label"] != n.configs[c]["label"] or o.configs[c]["options"] != n.configs[c]["options"] for c in o.configs):
        bad.append("settings or configurations")
    if {k: (v["name"], v["paths"], v["names"]) for k, v in o.problems.items()} != {k: (v["name"], v["paths"], v["names"]) for k, v in n.problems.items()}:
        bad.append("problems")
    if set(o.pending()) != set(n.pending()):
        bad.append(f"pending: {len(o.pending())} {len(n.pending())}")
    d = [a for a in o.attempts if (a in o.done) != (a in n.done)]
    if d:
        bad.append(f"done: {d[:3]}")
    if sum(v for a, v in o.duplicates.items() if a in o.attempts) != sum(v for a, v in n.duplicates.items() if a in o.attempts):
        bad.append("duplicates")
    if o.rounds != n.rounds or o.request_ids != n.request_ids:
        bad.append("rounds or requests")
    return bad


def same_order(pool, o, n, rng, make_selector) -> list:
    bad = []
    prio = Priority(pool)
    cur = prio.current()
    first = prio.read_first(cur.get("first"))
    ro, rn = oracle.Ranking(o, cur, pool.seed, first), priority.Ranking(n, cur, pool.seed, first)
    mo, mn = oracle.Matcher(o), priority.Matcher(n)
    for _ in range(4):
        sel = make_selector(o)
        want = {s for s in o.solves if mo.matches(sel, s)}
        if want != {s for s in o.solves if mn.matches(sel, s)}:
            bad.append(f"selector {sel}, solve by solve")
        if want != {n.sid(slot, k) for slot in n.slots.values() for k in bits.ones(slot.all.value & mn.mask(sel, slot))}:
            bad.append(f"selector {sel}, whole problems at once")
    for s in o.solves:
        if ro.parked(s) != rn.parked(s) or ro.parked_by(s) != rn.parked_by(s) or ro.tier(s) != rn.tier(s):
            bad.append(f"solve {s}: parked {ro.parked(s)} {rn.parked(s)} by {ro.parked_by(s)} {rn.parked_by(s)}, tier {ro.tier(s)} {rn.tier(s)}")
            break
    if any(ro.tier_name(a) != rn.tier_name(a) for a in o.attempts):
        bad.append("tier names")

    def shape(work, rk, ids):                     # hand-placed ones exactly; else tier and problem, in order
        return [(i, None) if i in rk.first_pos else (rk.tier(i), work.solves[i]["problem"]) for i in ids]
    oq, os_ = oracle.solve_lists(o, ro)
    nq, ns = board.solve_lists(n, rn)
    if set(oq) != set(nq) or set(os_) != set(ns) or len(nq) != len(oq) or len(ns) != len(os_):
        bad.append(f"board: Queue {len(oq)} {len(nq)}, Stage {len(os_)} {len(ns)}")
    elif shape(o, ro, oq) != shape(n, rn, nq):
        bad.append("the Queue's order")
    if set(oracle.pending_solves(o)) != set(board.pending_solves(n)):
        bad.append("pending solves")
    pend = [a for a in o.pending()]
    parked = [a for a in pend if ro.parked(o.attempts[a][0])]
    tiers: dict = {}
    for a in pend:
        if not ro.parked(o.attempts[a][0]):
            tiers[ro.tier_name(a)] = tiers.get(ro.tier_name(a), 0) + 1
    k = rn.counts()
    if (k["pending"], k["parked"], k["by_tier"]) != (len(pend) - len(parked), len(parked), tiers) \
            or k["held"] != sum(o.attempts[a][0] in ro.held for a in parked):
        bad.append(f"counts {k}: {len(pend)} pending, {len(parked)} parked, {tiers}")
    run = [a for _, a, *_ in rn.run()]
    if len(run) != len(set(run)) or set(run) != set(pend) - set(parked) or run != rn.order(run):
        bad.append("what runs, and when")
    return bad


def run(ctx) -> Checks:
    c = Checks("engine")
    with tempfile.TemporaryDirectory(prefix="tres-engine-") as tmp:
        tmp = Path(tmp)
        probs = [(p, p.stem, problem_hash(p)) for p in make_problems(tmp / "pr", [f"p{i}" for i in range(5)])]
        small_sets(c)
        config_files(c, tmp)
        large_requests(c, tmp, probs)
        random_pools(c, tmp, probs)
        for seed in (5, 6):                          # format 2, format 1
            by_design(c, tmp, probs, seed)
        snapshots(c, tmp, probs)
    return c


def snapshots(c, tmp: Path, probs: list, pools: int = 80) -> None:
    """A Work that starts from a snapshot of what is done is one that has read every result."""
    real_load, worth = snapshot.load, snapshot.WORTH
    snapshot.WORTH = 5
    wrong, used, spoilt, again = [], [], collections.Counter(), []

    def state(w):
        return (w.n_attempts, w.n_done, sorted(w.pending()), sorted(w._orphans))

    def load(w):
        ok = real_load(w)
        used.append(ok)
        return ok

    def without(pool):
        snapshot.load = lambda w: False
        try:
            return pool_mod.Work(pool, bits=True)
        finally:
            snapshot.load = load
    snapshot.load = load
    try:
        for seed in range(1, 2 * pools, 2):                          # (format 2)
            with tempfile.TemporaryDirectory(dir=tmp) as d:
                rp = RandomPool(Path(d) / "pool", probs, seed)
                rp.half = ["", ",half a "]               # (an open quote hides the rest of the file, or up to where it was read: no one way to count it)
                rp.add()
                live = pool_mod.Work(rp.pool, bits=True)
                for k in range(rp.rng.randint(4, 8)):
                    rp.rng.choice([rp.add, rp.rerun, rp.rows, rp.rows])()
                    if rp.rng.random() < .5:
                        live.load_requests()
                        live.read_results()                          # (writes them)
                    if rp.rng.random() < .3 and rp.rng.random() < .5:   # an import with an older date
                        f = rp.rng.choice(rp.pool.request_files())
                        req = json.loads(f.read_text())
                        rid = f"20200101T{rp.rng.randint(0, 235959):06d}000000Z-h-{k}"
                        rp.pool.path("requests.d", f"{rid}.json").write_text(json.dumps({**req, "id": rid, "round": f"20200101_{rp.rng.randint(0, 235959):06d}"}))
                    w = pool_mod.Work(rp.pool, bits=True)
                    if state(w) != state(without(rp.pool)):
                        wrong.append(f"seed {seed}, step {k}: {state(w)[:2]} {state(without(rp.pool))[:2]}")
                have = snapshot.newest(rp.pool)
                if have is None:
                    continue
                good, want = have[1].read_bytes(), state(without(rp.pool))
                if len(list(rp.pool.path("done.d").iterdir())) > 2:
                    wrong.append(f"seed {seed}: {len(list(rp.pool.path('done.d').iterdir()))} files")
                head, _, data = good.partition(b"\n")
                h = json.loads(head)
                other = {**h, "pool": ["x", 1]}
                ahead = {**h, "files": {k: v + 10 ** 6 for k, v in h["files"].items()}}
                gone = {**h, "requests": h["requests"] + ["nothing"]}
                elsewhere = {**h, "rounds": [["0" * 40, *r[1:]] for r in h["rounds"]]}
                for what, text in (("cut short", good[:len(good) // 2]), ("empty", b""), ("changed", head + b"\n" + data[:-3] + b"xyz"), ("another pool's", json.dumps(other).encode() + b"\n" + data),
                                   ("ahead of the files", json.dumps(ahead).encode() + b"\n" + data), ("of requests that have gone", json.dumps(gone).encode() + b"\n" + data),
                                   ("of problems that have gone", json.dumps(elsewhere).encode() + b"\n" + data)):
                    for f in rp.pool.path("done.d").iterdir():
                        f.unlink()
                    bad = have[1].with_name(f"{10 ** 9}.bin") if rp.rng.random() < .5 else have[1]
                    bad.write_bytes(text)
                    spoilt[what] += 1
                    got = state(pool_mod.Work(rp.pool, bits=True))
                    if got != want or used[-1]:
                        wrong.append(f"seed {seed}, {what}: {got[:2]} {want[:2]}")
                    got = state(pool_mod.Work(rp.pool, bits=True))   # the first one wrote a good one in its place
                    again.append(used[-1])
                    if got != want or used[-1] != (want[1] >= snapshot.WORTH):
                        wrong.append(f"seed {seed}, {what}, then: {got[:2]} {want[:2]} {used[-1]}")
    finally:
        snapshot.load, snapshot.WORTH = real_load, worth
    c(f"{pools} random pools opened from a snapshot of what is done: as if every result had been read", not [x for x in wrong if "step" in x] and sum(used) > pools, (sum(used), len(used), wrong[:3]))
    c("... one that is damaged, or does not fit the pool, is not used, and makes way for one that does; only two are kept", sum(again) > 100 and not [x for x in wrong if "step" not in x] and len(spoilt) == 7 and min(spoilt.values()) > 20, (wrong[:3], spoilt))


def small_sets(c) -> None:
    """tres/core/bits.py, against sets."""
    rng, bad = random.Random(7), []
    for _ in range(300):
        ns = rng.sample(range(rng.choice([10, 300, 60_000])), rng.randint(0, 9))
        x, m = bits.pack(ns), bits.Mask.of(ns)
        if (list(bits.ones(x)), bits.count(x), list(m), m.value, m.count) != (sorted(ns), len(ns), sorted(ns), x, len(ns)):
            bad.append(ns)
        if [bits.nth(x, k) for k in range(len(ns))] != sorted(ns) or any(bits.rank(x, n) != sorted(ns).index(n) for n in ns):
            bad.append(ns)
        if any((n in m) != (n in ns) for n in [*ns, 0, 5, 59_999, 10 ** 6]):
            bad.append(ns)
    c("sets of numbers as bits: in, how many, in order, the k-th, how many before", not bad, bad[:2])


def config_files(c, tmp: Path) -> None:
    """tres/core/configs.py: numbers for configurations, some in files, against dicts."""
    rng, bad = random.Random(1), []

    def opts(k):
        return {"hessian_model": ["exact", "LBFGS"][k % 2], "TR_radius": k / 7}
    for trial in range(80):
        have, want = Configs(), {}
        for q in range(rng.randint(1, 5)):
            ks = rng.sample(range(60), rng.randint(1, 40))
            cfg = {pool_mod.config_id(opts(k)): {"label": pool_mod.config_label(opts(k)), "options": opts(k), "preset_match": f"p{k % 3}"} for k in ks}
            f = tmp / f"cfg-{trial}-{q}.db"
            if rng.random() < .5:
                w = ConfigWriter(f)
                for k in ks + ks[:3]:
                    w.add(pool_mod.config_id(opts(k)), opts(k), pool_mod.config_label(opts(k)), f"p{k % 3}")
                ok = w.close() == len(ks)
                f = ConfigFile(f)
                ok &= {have.cid(n) for n in have.known_file(f)} == set(cfg) & set(want)
                m = have.add_file(f)
            else:
                ok, m = True, have.add(cfg)
            for k, r in cfg.items():
                want.setdefault(k, r)
            ok &= {have.cid(n) for n in m} == set(cfg) and m.count == len(cfg) and len(have) == len(want) and set(have) == set(want)
            ok &= all(have[k] == r and have.at(have.number(k)) == r and have.cid(have.number(k)) == k for k, r in want.items())
            ok &= {have.cid(n) for n in bits.ones(have.matching("x", lambda k, r: r["preset_match"] == "p1"))} == {k for k, r in want.items() if r["preset_match"] == "p1"}
            for word in ("exact", "radius=1", pool_mod.config_label(opts(3)).lower()[:9], "zzz"):
                ok &= {have.cid(n) for n in bits.ones(have.labelled(word))} == {k for k, r in want.items() if word in r["label"].lower()}
            if not ok:
                bad.append((trial, q))
    c("configurations numbered, some requests' in files, overlapping at random", not bad and "nope" not in have and have.number("0" * 12) is None, bad[:3])


def large_requests(c, tmp: Path, probs: list) -> None:
    """A request whose configurations are in a file is, to everyone, the same as one that has them."""
    pools = []
    for k, most in ((1, 10 ** 9), (2, 3)):
        pool_mod.LARGE, saved = most, pool_mod.LARGE
        try:
            rp = RandomPool(tmp / f"large{k}", probs, 8)
            rp.pool.path("pool.json").write_text(json.dumps({**rp.pool.meta(), "format": 2}))
            for es, kw in ((rp.entries[:6], {}), (rp.entries[2:9], {"tags": ["b"]}), (rp.entries[:6], {"again": True}), (rp.entries[:2], {"repeats": 2})):
                rp.pool.add_request([p for p, _, _ in probs[:3]], [(e["label"], e["options"]) for e in es], include_deferred=True, **kw)
            pools.append(rp.pool)
        finally:
            pool_mod.LARGE = saved
    a, b = (p.work() for p in pools)
    dbs = [len(list(p.path("requests.d").glob("*.db"))) for p in pools]
    sol = [sorted((s["problem"], s["config"], s["repeat"], len(s["rounds"]), len(s["requests"]), sorted(s["tags"])) for s in w.solves.values()) for w in (a, b)]
    c("a large request's configurations in a file: the same work as with them in the request", dbs == [0, 3] and sol[0] == sol[1] and a.n_attempts == b.n_attempts
      and {k: (v["label"], v["options"], v["preset_match"]) for k, v in a.configs.items()} == {k: (v["label"], v["options"], v["preset_match"]) for k, v in b.configs.items()}, dbs)
    pools[1].export_work(tmp / "large.tar.gz")
    third = Pool.init(tmp / "large3", seed=3, share="private")
    third.path("uno.d", "2.9.3.json").write_text(pools[1].path("uno.d", "2.9.3.json").read_text())
    rep = third.import_work(tmp / "large.tar.gz")
    w = third.work()
    c("... sent to another pool", rep["requests"] == 4 and set(w.attempts) == set(b.attempts) and len(list(third.path("requests.d").glob("*.db"))) == 3, rep)
    got, want = [], (b.n_attempts, b.n_solves, set(b.attempts))
    for f in sorted([*third.path("requests.d").glob("*.db"), *third.request_files()]):
        away = f.rename(tmp / "away")                    # (whichever it is: the first one's, between others or the last one's)
        if f.suffix == ".json":
            f.write_text("{")                            # (there, but not to be read)
        w, live = pool_mod.Work(third), pool_mod.Work(third, bits=True)
        part, said, epoch = w.n_attempts, len(w.errors), live.epoch
        rk = priority.Ranking(live, priority.EMPTY, 1, [])
        rk.counts()
        away.replace(f)
        w.load_requests()
        live.load_requests()
        got.append((f.name, part < want[0] and said == 1, (w.n_attempts, w.n_solves, set(w.attempts)) == want, (live.n_attempts, live.n_solves, set(live.pending())) == want,
                    rk.counts()["pending"] == want[0], live.epoch - epoch))
    c("... a file that cannot be read is tried again: then all is as if it had been there", len(got) == 7 and all(all(x[1:5]) for x in got) and 0 in [x[5] for x in got] and 1 in [x[5] for x in got], got)


def by_design(c, tmp: Path, probs: list, seed: int) -> None:
    """What the new engine does that the old one did not."""
    rp = RandomPool(tmp / f"late{seed}", probs, seed)
    pool = rp.pool
    e = rp.entries[0]
    req = {"format": 1, "created": "x", "by": "x", "tags": ["t"], "problems": [{"path": str(probs[0][0]), "name": "p0", "sha1": probs[0][2]}],
           "configs": {e["id"]: {k: e[k] for k in ("label", "options", "preset_match")}}, "repeats": 1,
           "settings": {"uno": "2.9.3", "time_limit": 5.0, "threads": 1}}

    def write(stamp, **kw):
        rid = f"{stamp}000000Z-h-1"
        pool.path("requests.d", f"{rid}.json").write_text(json.dumps({**req, "round": stamp[:8] + "_" + stamp[9:], "id": rid, **kw}))

    def row(attempt, rnd):
        f = pool.path("results.d", "n.1.csv")
        new = not f.exists()
        with open(f, "a", newline="") as fh:
            out = csv.DictWriter(fh, fieldnames=RESULT_COLUMNS, restval="")
            if new:
                out.writeheader()
            out.writerow({"attempt": attempt, "round": rnd, "repeat": 0, "problem": "p0", "problem_sha": probs[0][2], "config_id": e["id"],
                          "uno_build": BUILD, "time_limit": 5.0, "threads": 1, "category": "solved"})
    sid = pool_mod.solve_id(probs[0][2], e["options"], f"{BUILD}|5|1", 0, pool.format)
    w = pool_mod.Work(pool, bits=True)
    row(f"{sid}@20261202_000000", "20261202_000000")
    w.read_results()
    before = (w.n_done, w.n_attempts)
    write("20261202T000000")
    w.load_requests()
    c("a row read before its request (a quick solve of work just added): done once the request is there", before == (0, 0) and (w.n_done, w.n_attempts) == (1, 1)
      and not w.pending(), (before, w.n_done, w.n_attempts))
    write("20261201T000000")                          # an import, with an older date
    w.load_requests()
    n = pool_mod.Work(pool)
    c("an older request that arrives late does not make finished solves run again", not w.pending() and not n.pending() and n.n_done == 1
      and n.is_done(f"{sid}@20261202_000000") and n.is_done(f"{sid}@20261201_000000"), (w.pending(), n.pending()))
    write("20261203T000000", again=True)
    n = pool_mod.Work(pool)
    c("... but asked again, they do", n.pending() == [f"{sid}@20261203_000000"], n.pending())
    row("ffffffffffffffff@20261202_000000", "20261202_000000")
    with open(pool.path("results.d", "n.1.csv"), "a") as fh:
        fh.write("0123456789abcdef@20261202_000000,0123456789abcdef,20261202_000000,0,px," + "0" * 40 + ",000000000000,x,5,1," + "," * 21 + "\n")
    n = pool_mod.Work(pool)
    c("rows no request names are no done solves", n.n_done == 1 and len(n.done) == 1 and n.n_attempts - n.n_done == len(n.pending()) == 1 and n._orphans, (n.n_done, list(n._orphans)))

    link = pool.path("uno.d", "2.9.3.json")
    text = link.read_text()
    link.unlink()
    w = pool_mod.Work(pool)
    gone = w.n_done
    link.write_text(text)
    w.load_requests()
    c("an UNO linked after its requests were read: their solves are found again", gone == 0 and w.n_done == 1 and w.n_solves == 1 and not w._unlinked, (gone, w.n_done))

    w = pool_mod.Work(pool, bits=True)
    w.n_solves = 400_000
    try:
        w._dicts = (-1, {}, {})
        w.solves
        ok = False
    except pool_mod.PoolError as ex:
        ok = "too many" in str(ex)
    c("solves are not made into records when there are very many", ok)


def random_pools(c, tmp: Path, probs: list, pools: int = POOLS) -> None:
    wrong: dict = {"fresh": [], "kept up": [], "order": [], "runner": []}
    solves = 0
    for seed in range(pools):
        with tempfile.TemporaryDirectory(dir=tmp) as d:
            rp = RandomPool(Path(d) / "pool", probs, seed)
            rp.add()
            live_o, live_n, live_b = oracle.Work(rp.pool), pool_mod.Work(rp.pool), pool_mod.Work(rp.pool, bits=True)
            for k in range(rp.rng.randint(2, 7)):
                rp.step()
                x = rp.rng.random()                          # a process that stays open sees it bit by bit:
                for w in (live_o, live_n, live_b):
                    if x < .5:
                        w.load_requests()
                    if x < .8:                               # (also results before the request that asked for them)
                        w.read_results()
            for w in (live_o, live_n, live_b):
                w.load_requests()
                w.read_results()
            o, n = oracle.Work(rp.pool), pool_mod.Work(rp.pool)
            for kind, w, like in (("opened", pool_mod.Work(rp.pool, bits=True), n), ("kept up", live_b, live_n)):
                if set(w.pending()) != set(like.pending()) or (w.n_done, w.n_attempts) != (like.n_done, like.n_attempts) or w.duplicates != like.duplicates:
                    wrong["runner"].append(f"seed {seed}, {kind}: {w.n_done} {like.n_done} of {w.n_attempts} {like.n_attempts}")
            solves += len(o.solves)
            wrong["fresh"] += [f"seed {seed}: {x}" for x in same_work(o, n)]
            wrong["kept up"] += [f"seed {seed}: {x}" for x in same_work(live_o, live_n)]
            wrong["order"] += [f"seed {seed}: {x}" for x in same_order(rp.pool, o, n, rp.rng, rp.selector)]
    c(f"{pools} random pools, opened: solves, attempts, tags, rounds, requests, what is done and waiting, as before", not wrong["fresh"] and solves > 10 * pools, (solves, wrong["fresh"][:3]))
    c("... kept up as requests and results arrive", not wrong["kept up"], wrong["kept up"][:3])
    c("... and as a runner reads it (only what is done)", not wrong["runner"], wrong["runner"][:3])
    c("... selectors, tiers, Stage, hand-placed solves, the Queue and Stage columns, as before", not wrong["order"], wrong["order"][:3])


if __name__ == "__main__":
    main_for(run)
