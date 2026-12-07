"""What a pool holds and how far it is, as Mission Control's boxes show it (plans/mission_control.md) for every
pool on every refresh.

  Tally(pool).read() -> {
    "solves", "problems", "configs"   the unique solves requested (a problem x a configuration, with
                                      its settings and repeat: one card of the Queue board), and how
                                      many distinct problems and configurations they come from
    "finished", "outcomes"            the solves with a result, and each one's outcome (its newest
                                      round's; a round's first row counts)
    "to_run", "staged", "again"       attempts still to run; of those, the ones held back (the board's
                                      Stage column: held in Stage, or by a park rule of the command
                                      line); of the others, those that run a solve again
    "pause", "stop", "order"          the order's switches and version
    "times": {work, order, results}   when each last changed (seconds), None if never
  }

Counted from the work as bits (tres.core.work) and the database of finished solves (tres.core.index), so it costs
little however large the pool. Stdlib only; the runners never import it.
"""
from __future__ import annotations

import os
import threading

from . import bits
from .index import CATS, Index
from .pool import Pool
from .priority import Priority, Ranking


def _mtime(path) -> float | None:
    try:
        return os.stat(path).st_mtime
    except OSError:
        return None


def finished(work) -> int:
    """How many solves have a result."""
    n = 0
    for slot in work.slots.values():
        if len(slot.rounds) == 1:
            n += slot.rounds[0].n_done
        else:
            done = 0
            for r in slot.rounds:
                done |= r.done()
            n += bits.count(done)
    return n


def again(work, rk: Ranking) -> int:
    """How many attempts, not held back, run a solve again."""
    n = 0
    for slot in work.slots.values():
        if len(slot.rounds) > 1:
            before = 0
            for r in slot.rounds:
                x = r.pend() & before
                if x:
                    n += bits.count(x & ~rk.place(slot).parked)
                before |= r.asked.value
    return n


def tally(pool: Pool, work, rk: Ranking, index: Index, cur: dict) -> dict:
    outcomes = index.outcomes()
    newest = max((t for t in map(_mtime, pool.results_files()) if t is not None), default=None)
    return {"solves": work.n_solves, "problems": len(work.problems), "configs": len(work.configs), "finished": finished(work),
            "outcomes": {k: outcomes.get(k, 0) for k in CATS}, "to_run": work.n_attempts - work.n_done,
            "again": again(work, rk), "staged": rk.counts()["parked"],
            "pause": bool(cur.get("pause")), "stop": bool(cur.get("stop")), "order": cur.get("version") or 0,
            "times": {"work": _mtime(pool.path("requests.d")) if work.requests else None,
                      "order": _mtime(pool.path("priority.d")) if cur.get("version") else None, "results": newest}}


class Tally:
    """A pool's tally, followed as the pool grows."""

    def __init__(self, pool: Pool):
        self.pool = pool
        self._prio = Priority(pool)
        self._lock = threading.Lock()
        self._work = self._index = None
        self._rk = (None, None)

    def read(self, work=None) -> dict:
        """The counts now. `work`: the pool's Work, up to date, if the caller has it."""
        with self._lock:
            if work is None:
                if self._work is None:
                    self._work = self.pool.work(bits=True)
                else:
                    self._work.load_requests()
                    self._work.read_results()
                work = self._work
            if self._index is None:
                self._index = Index(self.pool)
            self._index.sync()
            cur = self._prio.current()
            key = (id(work), work.epoch, len(work.requests), cur.get("version"))
            if self._rk[0] != key:
                self._rk = (key, Ranking(work, cur, self.pool.seed, self._prio.read_first(cur.get("first"))))
            return tally(self.pool, work, self._rk[1], self._index, cur)
