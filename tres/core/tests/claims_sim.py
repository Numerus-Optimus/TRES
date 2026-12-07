"""The claims protocol (tres/core/claims.py) checked without runners: check_claims.py runs these.

A Sim is a runner reduced to its claims: it takes solves, starts and finishes them, hands them back,
leaves, crashes, hangs and comes back, on a clock the check moves. Sims are interleaved at random, also
in the middle of taking work (after it read the table, after it chose). What must hold:
  - a solve never starts while another runner that is there (and never hung) has it, nor once such a
    runner has done it (one that hung, was taken for gone and finished a solve all the same may have
    it run twice: its first row counts);
  - the newest table lists what every runner that is there has;
  - in the end everything is done, and few files are left.
To show that the check can fail, `sabotage` switches a rule of the protocol off.
"""
from __future__ import annotations

import json
import multiprocessing as mp
import os
import random
import tempfile
import time
from pathlib import Path

from tres.core import claims as cm
from tres.core.claims import SolveClaims
from tres.core.pool import Pool, write_atomic


class World:
    """wide: ids as in pools of format 2, of which a runner holds ranges (tidy: it says where others lie in between)."""

    def __init__(self, pool: Pool, n: int, rng: random.Random, wide: bool = False, tidy: bool = True):
        self.pool, self.rng, self.now, self.tidy = pool, rng, time.time(), tidy
        self.order = [f"{i // 25:012x}{i * 3:012x}@r{1 + i // 40}" for i in range(n)] if wide else [f"{i:016x}@r1" for i in range(n)]
        self.done: set = set()                  # solves with a result (the truth)
        self.surely: set = set()                # ... by a runner nobody can have taken for gone
        self.sims: list = []
        self.broken: list = []                  # what must not happen, and did
        self.count = 0

    def clock(self) -> float:
        return self.now

    def join(self) -> "Sim":
        self.count += 1
        s = Sim(self, f"n{self.count}")
        self.sims.append(s)
        return s

    def advance(self, dt: float) -> None:
        self.now += dt
        for s in self.sims:
            s.beat()


class Sim:
    def __init__(self, world: World, name: str):
        self.w, self.name, self.state = world, name, "there"      # there, hung, crashed, left
        self.hung_once = False
        self.c = SolveClaims(world.pool, name, "sim", pid=10_000_000 + world.count, clock=world.clock)
        self.running: list = []
        self.ready: list = []
        self.known: set = set()                 # results it has read (late, like a runner)
        self.doing = None                       # taking work, interrupted half-way
        self.beat()

    @property
    def good(self) -> bool:                     # there, and never thought gone by others
        return self.state == "there" and not self.hung_once

    def beat(self) -> None:
        if self.state == "there":
            f = self.w.pool.path("status.d", f"{self.c.runner}.json")
            write_atomic(f, json.dumps({"runner": self.c.runner, "lease": self.c.lease, "state": "running"}))
            os.utime(f, (self.w.now, self.w.now))

    def read_results(self) -> None:
        self.known = set(self.w.done)
        self.c.results_read()

    def publish(self, holds, ready, based_on, cuts=()) -> bool:
        ok = self.c.publish(holds, ready, based_on, cuts)
        if ok:
            os.utime(self.c.path(self.c.version), (self.w.now, self.w.now))     # on the check's clock
        return ok

    def take(self, k: int):
        """Take up to k solves and start some, pausing where another runner may come in between."""
        for _ in range(6):
            self.c.look()
            if self.c.dropped:
                self.ready, self.c.dropped = [], False
            yield
            if self.c.need_results():
                self.read_results()
            yield
            v, others = self.c.version, self.c.others()
            if self.c.recheck:
                continue
            have = set(self.running) | set(self.ready)
            picks, cuts, between = [], set(), False
            for a in self.w.order:
                if a in self.known:
                    continue
                if a in others or a in have:
                    between = True
                    continue
                if between and self.w.tidy:
                    cuts.add(a)
                between = False
                picks.append(a)
                if len(picks) == k:
                    break
            if not picks:
                return
            yield
            if self.publish(self.running + self.ready + picks, len(self.ready) + len(picks), v, cuts):
                self.ready += picks
                yield
                for _ in range(self.w.rng.randint(1, k)):
                    self.begin()
                return
            yield

    def begin(self) -> None:
        self.c.look()                            # (a runner looks at least every second)
        if self.c.dropped:
            self.ready, self.c.dropped = [], False
        if not self.ready:
            return
        a = self.ready.pop(0)
        if self.good:
            if a in self.w.surely:
                self.w.broken.append(f"{self.name} started {a[:16].lstrip('0')}, which was done")
            for o in self.w.sims:
                if o is not self and o.good and (a in o.running or a in o.ready):
                    self.w.broken.append(f"{self.name} started {a[:16].lstrip('0')}, which {o.name} has")
        self.running.append(a)

    def finish(self) -> None:
        if self.running:
            a = self.running.pop(self.w.rng.randrange(len(self.running)))
            self.w.done.add(a)
            if self.good:
                self.w.surely.add(a)
            self.known.add(a)
            self.c.finished(a)

    def hand_back(self) -> None:
        self.c.look()
        back = self.ready
        if back and self.publish(list(self.running), 0, self.c.version):
            self.ready = []

    def leave(self) -> None:
        self.state, self.doing = "left", None
        (self.w.pool.path("status.d", f"{self.c.runner}.json")).unlink(missing_ok=True)


def agrees(w: World) -> list:
    """Runners that are there whose solves the newest table does not list."""
    r = SolveClaims(w.pool, "reader", "x", pid=1, clock=w.clock)
    r.look()
    out = []
    for s in w.sims:
        has = cm.Held([r.table.get(s.c.lease) or {}])
        if s.good and not all(a in has for a in s.running + s.ready):
            out.append(s.name)
    return out


def one_run(root: Path, seed: int, steps: int = 220, solves: int = 60) -> tuple[list, int]:
    """One random history; returns what went wrong, and how many files were left."""
    rng = random.Random(seed)
    pool = Pool.init(root, seed=1)
    w = World(pool, solves, rng, wide=seed % 3 > 0, tidy=seed % 3 < 2)
    for _ in range(3):
        w.join()
    for _ in range(steps):
        there = [s for s in w.sims if s.state == "there"]
        if not there or (len(there) < 5 and rng.random() < 0.02):
            there.append(w.join())
        s = rng.choice(there)
        x = rng.random()
        if s.doing is not None and x < 0.6:
            try:
                next(s.doing)
            except StopIteration:
                s.doing = None
        elif s.doing is None and x < 0.45:
            s.doing = s.take(rng.randint(1, 6))
        elif x < 0.62:
            s.begin()
        elif x < 0.80:
            s.finish()
        elif x < 0.86 and s.doing is None:
            s.hand_back()
        elif x < 0.96:
            w.advance(rng.choice([0.2, 1, 3, 8, 15]))
        elif x < 0.975:
            s.leave()
        elif x < 0.985:
            s.state, s.doing = "crashed", None
        else:
            s.state, s.hung_once = "hung", True        # in the middle of whatever it was doing
        for h in w.sims:
            if h.state == "hung" and rng.random() < 0.01:
                w.advance(rng.choice([40, 700]))
                h.state = "there"
                h.beat()
        bad = agrees(w)
        if bad:
            w.broken.append(f"the table misses what {bad} have")
        if w.broken:
            return w.broken, 0
    # the survivors (one at least) do the rest
    for s in w.sims:
        if s.state != "there":
            s.state = "crashed"
    w.advance(700)
    if not [s for s in w.sims if s.state == "there"]:
        w.join()
    for _ in range(4000):
        if len(w.done) == solves:
            break
        s = rng.choice([s for s in w.sims if s.state == "there"])
        for _ in s.take(5):
            pass
        while s.ready:
            s.begin()
        while s.running:
            s.finish()
        w.advance(1)
    if len(w.done) != solves:
        w.broken.append(f"{solves - len(w.done)} solves nobody could take")
    s = next(s for s in w.sims if s.state == "there")
    for _ in range(3):
        w.advance(cm.KEEP_S + 15)
        s.c.look()
        s.publish([], 0, s.c.version)
    return w.broken, len(os.listdir(pool.path("claims")))


def interleavings(tmp: Path, seeds: range, sabotage: dict | None = None) -> tuple[int, list, int]:
    """(histories that broke a rule, the first ones' words, the most files left) over the seeds."""
    saved = {k: getattr(cm, k) for k in sabotage or {}}
    for k, v in (sabotage or {}).items():
        setattr(cm, k, v)
    wrong, words, most = 0, [], 0
    try:
        for seed in seeds:
            with tempfile.TemporaryDirectory(dir=tmp) as d:
                broken, files = one_run(Path(d) / "pool", seed)
            most = max(most, files)
            if broken:
                wrong += 1
                words.append(f"seed {seed}: {broken[0]}")
    finally:
        for k, v in saved.items():
            setattr(cm, k, v)
    return wrong, words[:4], most


# --------------------------------------------------------------------------- #
# A kill before every file operation in turn
# --------------------------------------------------------------------------- #
def _doomed(root: str, t0: float, n: int, wide: bool) -> None:
    """In a child: a runner that takes, starts, finishes, hands back, takes again and leaves, killed
    (no clean-up) before its n-th file operation."""
    left = [n]

    def deadly(f):
        def g(*a, **kw):
            left[0] -= 1
            if left[0] <= 0:
                os._exit(9)
            return f(*a, **kw)
        return g
    w = World(Pool(root), 12, random.Random(0), wide)
    w.now, w.count = t0, 500
    s = w.join()
    for mod, names in ((os, ("link", "unlink", "replace", "rename", "chmod")), (tempfile, ("mkstemp",))):
        for k in names:
            setattr(mod, k, deadly(getattr(mod, k)))
    for _ in s.take(4):
        pass
    while len(s.running) > 1:
        s.ready.append(s.running.pop())                      # some not started, to hand back
    if s.running:
        with open(Path(root) / "done.txt", "a") as fh:       # its row, before anything says it is finished
            fh.write(s.running[0] + "\n")
        s.finish()
    s.hand_back()
    w.now += cm.KEEP_S + 5                                   # its first versions are old enough to delete
    s.beat()
    for _ in s.take(3):
        pass
    s.leave()
    os._exit(0)


def crashes(tmp: Path, wide: bool = False) -> tuple[int, list]:
    """(how many kills were tried, what went wrong)."""
    ctx, wrong, n = mp.get_context("fork"), [], 0
    while n < 80:
        n += 1
        with tempfile.TemporaryDirectory(dir=tmp) as d:
            root = Path(d) / "pool"
            w = World(Pool.init(root, seed=1), 12, random.Random(0), wide)
            by = w.join()                       # a bystander, there throughout
            for _ in by.take(3):
                pass
            p = ctx.Process(target=_doomed, args=(str(root), w.now, n, wide))
            p.start()
            p.join(30)
            f = root / "done.txt"
            w.done = set(f.read_text().split()) if f.is_file() else set()
            w.now += 1
            w.advance(700)                      # whatever is left of it goes stale
            new = w.join()
            new.read_results()
            for _ in new.take(50):
                pass
            got, his = set(new.running + new.ready), set(by.running + by.ready)
            if got & his:
                wrong.append(f"kill {n}: a newcomer took what the bystander has")
            if got | his | w.done != set(w.order):
                wrong.append(f"kill {n}: {len(set(w.order) - got - his - w.done)} solves nobody can take")
            if agrees(w):
                wrong.append(f"kill {n}: the table misses {agrees(w)}")
            if p.exitcode == 0:                 # it got to its end: every operation has had its turn
                return n - 1, wrong
            if p.exitcode != 9:
                wrong.append(f"kill {n}: the child ended with {p.exitcode}")
    return n, wrong


# --------------------------------------------------------------------------- #
# Several processes taking from one pool until it is empty
# --------------------------------------------------------------------------- #
def _taker(root: str, i: int, n: int, barrier, out, wide: bool) -> None:
    pool = Pool(root)
    c = SolveClaims(pool, f"t{i}", "race")
    write_atomic(pool.path("status.d", f"{c.runner}.json"), json.dumps({"lease": c.lease, "state": "running"}))
    ids = World(pool, n, random.Random(0), wide).order
    got: list = []
    barrier.wait()
    while True:
        c.look()
        others, have = c.others(), set(got)
        c.results_read()                        # (nothing finishes here)
        picks = [a for a in ids if a not in others and a not in have][:7]
        if not picks:
            break
        if c.publish(got + picks, 0, c.version):
            got += picks
    out.put(got)


def race(tmp: Path, trials: int = 30, procs: int = 4, n: int = 150) -> list:
    """What went wrong when `procs` processes take n solves from a pool at once."""
    ctx, wrong = mp.get_context("fork"), []
    for t in range(trials):
        with tempfile.TemporaryDirectory(dir=tmp) as d:
            root = Path(d) / "pool"
            Pool.init(root, seed=1)
            barrier, q = ctx.Barrier(procs), ctx.Queue()
            ps = [ctx.Process(target=_taker, args=(str(root), i, n, barrier, q, bool(t % 2))) for i in range(procs)]
            for p in ps:
                p.start()
            got = [q.get(timeout=60) for _ in ps]
            for p in ps:
                p.join()
            flat = [a for g in got for a in g]
            if len(flat) != len(set(flat)) or len(flat) != n:
                wrong.append(f"trial {t}: {len(flat)} taken, {len(set(flat))} different, of {n}")
    return wrong
