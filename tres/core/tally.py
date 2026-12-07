"""What a pool holds and how far it is, counted from its files without expanding its work
(plans/mission_control.md): Mission Control's boxes ask this for every pool on every refresh, and
the full view (pool.Work) costs ~200 MB and seconds for a large pool.

  Tally(pool).read() -> {
    "solves", "problems", "configs"   the unique solves requested (a problem x a configuration, with
                                      its settings and repeat: one card of the Queue board), and how
                                      many distinct problems and configurations they come from
    "finished", "outcomes"            the solves with a result, and each one's outcome (its newest
                                      round's; a round's first row counts)
    "to_run", "again", "staged"       attempts still to run; of those, solves with a result already
                                      (asked for again); of those, held in Stage
    "pause", "stop", "order"          the order's switches and version
    "times": {work, order, results}   when each last changed (seconds), None if never
  }

Results are read incrementally (only the bytes added since the last look), keeping one small entry
per finished solve; the requests are counted again only when there are new ones. Stdlib only; the
runners never import it.
"""
from __future__ import annotations

import csv
import json
import os
import threading

from .pool import Pool, Work, _complete_lines
from .priority import Priority, read_stage_file, stage_ref

OUTCOMES = ("solved", "unsolved", "timeout", "invalid", "crash", "other")       # at most 8 (3 bits)
_SHIFT = 20                                # configurations per pool < 2**20


def _mtime(path) -> float | None:
    try:
        return os.stat(path).st_mtime
    except OSError:
        return None


class Tally:
    def __init__(self, pool: Pool):
        self.pool = pool
        self._prio = Priority(pool)
        self._lock = threading.Lock()
        self._req_names: tuple | None = None
        self._req = {"solves": 0, "problems": 0, "configs": 0, "attempts": 0}
        self._stage: tuple = (None, frozenset())        # (stage file, its held solves as ints)
        self._reset()

    def _reset(self) -> None:
        """Forget the results (read again from the start)."""
        self._offsets: dict = {}
        self._columns: dict = {}           # file -> (its number of columns, where attempt and category are)
        self._rounds: list = []
        self._round_no: dict = {}
        self._last: dict = {}              # solve (an int) -> its newest round's number << 3 | outcome
        self._more: set = set()            # (solve, round) for solves with several rounds
        self._counts = [0] * len(OUTCOMES)
        self._done = 0                     # attempts with a result
        self._newest: float | None = None  # the newest results file's mtime

    # ---- requests ----
    def _count_requests(self) -> None:
        files = self.pool.request_files()
        names = tuple(f.name for f in files)
        if names == self._req_names:
            return
        builds = {k: b.get("build") for k, b in self.pool.uno_bindings().items()}
        pno: dict = {}                     # problem -> its number; configuration -> its number
        cno: dict = {}
        groups: dict = {}                  # (settings, repeat) -> the solves in it, as ints
        attempts = 0
        for f in files:
            try:
                req = json.loads(f.read_text())
                st = req["settings"]
                skey = (builds.get(st["uno"]) or st["uno"], float(st["time_limit"]), int(st["threads"]))
                mine: dict = {}            # repeat -> the solves this request names
                if req.get("solves"):      # exactly those listed (a run again)
                    for p, cid, _, r in Work._items(req):
                        i, j = pno.setdefault(p["sha1"], len(pno)), cno.setdefault(cid, len(cno))
                        mine.setdefault(r, set()).add(i << _SHIFT | j)
                else:
                    ps = {pno.setdefault(p["sha1"], len(pno)) << _SHIFT for p in req["problems"]}
                    cs = {cno.setdefault(c, len(cno)) for c in req["configs"]}
                    names_all = {i | j for i in ps for j in cs}
                    for r in range(int(req.get("repeats", 1))):
                        mine[r] = names_all
            except (OSError, ValueError, KeyError, TypeError, AttributeError):
                continue                   # unreadable: left out, as Work does
            for r, named in mine.items():
                have = groups.setdefault((skey, r), set())
                new = len(named - have)
                attempts += len(named) if req.get("again") else new    # again: a new round of those there
                have |= named
        self._req = {"solves": sum(map(len, groups.values())), "problems": len(pno), "configs": len(cno),
                     "attempts": attempts}
        self._req_names = names

    # ---- results ----
    def _read_results(self) -> None:
        files = self.pool.results_files()
        sizes = {}
        for f in files:
            try:
                st = f.stat()
            except OSError:
                continue
            sizes[f] = st.st_size
            if self._newest is None or st.st_mtime > self._newest:
                self._newest = st.st_mtime
        if any(sizes.get(f, 0) < off for f, off in self._offsets.items()):
            self._reset()                  # a file shrank or went (not how a pool changes): count again
            for f in sizes:
                m = _mtime(f)
                if m is not None and (self._newest is None or m > self._newest):
                    self._newest = m
        for f, size in sizes.items():
            off = self._offsets.get(f, 0)
            if size > off:
                self._read_file(f, off, size)

    def _read_file(self, f, off: int, size: int) -> None:
        state = {"tail": size - off}
        rows = csv.reader(_complete_lines(f, off, size, state))
        if f not in self._columns:
            head = next(rows, None)
            if head is None:
                return
            try:
                self._columns[f] = (len(head), head.index("attempt"), head.index("category"))
            except ValueError:
                return
        n, ia, ic = self._columns[f]
        last, more, rounds, round_no, counts = self._last, self._more, self._rounds, self._round_no, self._counts
        outcome = {k: i for i, k in enumerate(OUTCOMES)}
        other = outcome["other"]
        for vals in rows:
            if len(vals) != n:
                continue
            sid, _, rnd = vals[ia].partition("@")
            try:
                solve = int(sid, 16)
            except ValueError:
                continue
            r = round_no.get(rnd)
            if r is None:
                r = round_no[rnd] = len(rounds)
                rounds.append(rnd)
            o = outcome.get(vals[ic], other)
            was = last.get(solve)
            if was is None:
                last[solve] = r << 3 | o
                counts[o] += 1
                self._done += 1
                continue
            wr = was >> 3
            if wr == r or (solve, r) in more:
                continue                   # the same attempt again: its first row counts
            more.add((solve, wr))
            more.add((solve, r))
            self._done += 1
            if rnd > rounds[wr]:           # a newer round of the same solve: its outcome now
                counts[was & 7] -= 1
                counts[o] += 1
                last[solve] = r << 3 | o
        self._offsets[f] = size - state["tail"]

    # ---- the order ----
    def _held(self, cur: dict) -> frozenset:
        ref = stage_ref(cur)
        if self._stage[0] != ref:
            held = set()
            for s in read_stage_file(self.pool, ref)[0]:
                try:
                    held.add(int(s, 16))
                except ValueError:
                    pass
            self._stage = (ref, frozenset(held))
        return self._stage[1]

    def read(self) -> dict:
        with self._lock:
            self._count_requests()
            self._read_results()
            cur = self._prio.current()
            held = self._held(cur)
            req, finished = self._req, len(self._last)
            to_run = max(0, req["attempts"] - self._done)
            again = max(0, to_run - max(0, req["solves"] - finished))
            held_done = len(held & self._last.keys()) if held else 0
            # held solves with no result, and those asked for again (a held one that was running
            # when it was held, and finished, is no longer waiting)
            staged = min(to_run, len(held) - held_done + min(held_done, again))
            return {"solves": req["solves"], "problems": req["problems"], "configs": req["configs"],
                    "finished": finished, "outcomes": {k: n for k, n in zip(OUTCOMES, self._counts) if n or k != "other"},
                    "to_run": to_run, "again": again, "staged": staged,
                    "pause": bool(cur.get("pause")), "stop": bool(cur.get("stop")), "order": cur.get("version") or 0,
                    "times": {"work": _mtime(self.pool.path("requests.d")) if self._req_names else None,
                              "order": _mtime(self.pool.path("priority.d")) if cur.get("version") else None,
                              "results": self._newest}}
