"""What a pool holds and how far it is, counted from its files without expanding its work
(plans/mission_control.md): Mission Control's boxes ask this for every pool on every refresh, and
the full view (pool.Work) costs ~200 MB and seconds for a large pool.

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

Results are read incrementally (only the bytes added since the last look), keeping one small entry
per finished solve; the requests are counted again only when there are new ones. Only a pool with
park rules has its work expanded, once per set of rules and requests, to see which solves they match.
Stdlib only; the runners never import it.
"""
from __future__ import annotations

import csv
import json
import os
import threading

from .pool import Pool, Work, _complete_lines, solve_id
from .priority import Matcher, Priority, is_stage_entry, read_stage_file, stage_ref

OUTCOMES = ("solved", "unsolved", "timeout", "invalid", "crash", "other")       # at most 8 (3 bits)
_SHIFT = 20                                # configurations per pool < 2**20
_LOW = (1 << _SHIFT) - 1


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
        self._again_all: list = []         # (solve, round) for every solve asked for again
        self._stage: tuple = (None, frozenset(), frozenset())      # (stage file, held and released solves)
        self._rules: tuple = (None, frozenset())        # (park rules and requests, the solves they match)
        self._split: tuple = (None, 0, 0)               # (what it was counted from, staged, again)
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
        self._again = list(self._again_all)             # those of them not done yet

    # ---- requests ----
    def _count_requests(self) -> None:
        files = self.pool.request_files()
        names = tuple(f.name for f in files)
        if names == self._req_names:
            return
        builds = {k: b.get("build") for k, b in self.pool.uno_bindings().items()}
        fmt = self.pool.format
        pno: dict = {}                     # problem -> its number; configuration -> its number
        cno: dict = {}
        options: dict = {}                 # configuration number -> its options
        again: list = []
        groups: dict = {}                  # (settings, repeat) -> the solves in it, as ints
        attempts = 0
        for f in files:
            try:
                req = json.loads(f.read_text())
                st = req["settings"]
                skey = f"{builds.get(st['uno']) or 'unlinked:' + st['uno']}|{float(st['time_limit']):g}|{int(st['threads'])}"   # as Work's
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
            options.update((cno[c], v.get("options")) for c, v in req["configs"].items() if c in cno)
            for r, named in mine.items():
                have = groups.setdefault((skey, r), set())
                new = len(named - have)
                if req.get("again"):       # a new round of those there already
                    shas = list(pno)
                    again += [(int(solve_id(shas[x >> _SHIFT], options[x & _LOW], skey, r, fmt), 16), req.get("round")) for x in named & have]
                    new = len(named)
                attempts += new
                have |= named
        self._req = {"solves": sum(map(len, groups.values())), "problems": len(pno), "configs": len(cno),
                     "attempts": attempts}
        self._again_all, self._again = again, list(again)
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
    @staticmethod
    def _ints(solves) -> frozenset:
        out = set()
        for s in solves:
            try:
                out.add(int(s, 16))
            except ValueError:
                pass
        return frozenset(out)

    def _parked(self, cur: dict, work) -> frozenset:
        """The solves held back, as the board's Stage column says: held in Stage, or matched by a park
        rule and not released from it."""
        ref = stage_ref(cur)
        if self._stage[0] != ref:
            held, released = read_stage_file(self.pool, ref)
            self._stage = (ref, self._ints(held), self._ints(released))
        rules = [p for p in cur.get("park") or [] if not is_stage_entry(p)]
        key = (json.dumps(rules, sort_keys=True), self._req_names) if rules else None
        if self._rules[0] != key:
            ruled = frozenset()
            if rules:
                names = {n[:-len(".json")] for n in self._req_names}
                if work is None or set(work.request_ids) != names:      # (the caller's is the same work: not read twice)
                    work = Work(self.pool, read_results=False)
                m = Matcher(work)
                ruled = self._ints(s for s in list(work.solves) if any(m.matches(x, s) for x in rules))
            self._rules = (key, ruled)
        _, held, released = self._stage
        return held | (self._rules[1] - released) if self._rules[1] else held

    def _waiting(self, cur: dict, work) -> tuple[int, int]:
        """(held back, to run again) of the attempts still to run."""
        parked = self._parked(cur, work)
        key = (self._stage[0], self._rules[0], self._req_names, self._done)
        if self._split[0] != key:
            last, no, more = self._last, self._round_no, self._more

            def done(a) -> bool:
                r = no.get(a[1])
                return r is not None and a[0] in last and (last[a[0]] >> 3 == r or (a[0], r) in more)
            self._again = [a for a in self._again if not done(a)]
            staged_again = sum(1 for a in self._again if a[0] in parked) if parked else 0
            first = len(parked) - len(parked & last.keys()) if parked else 0        # no result yet
            self._split = (key, first + staged_again, len(self._again) - staged_again)
        return self._split[1:]

    def read(self, work=None) -> dict:
        """The counts now. `work`: the pool's Work, if the caller has it (only park rules need it)."""
        with self._lock:
            self._count_requests()
            self._read_results()
            cur = self._prio.current()
            req, finished = self._req, len(self._last)
            to_run = max(0, req["attempts"] - self._done)
            staged, again = self._waiting(cur, work)
            staged = min(staged, to_run)
            again = min(again, to_run - staged)
            return {"solves": req["solves"], "problems": req["problems"], "configs": req["configs"],
                    "finished": finished, "outcomes": {k: n for k, n in zip(OUTCOMES, self._counts) if n or k != "other"},
                    "to_run": to_run, "again": again, "staged": staged,
                    "pause": bool(cur.get("pause")), "stop": bool(cur.get("stop")), "order": cur.get("version") or 0,
                    "times": {"work": _mtime(self.pool.path("requests.d")) if self._req_names else None,
                              "order": _mtime(self.pool.path("priority.d")) if cur.get("version") else None,
                              "results": self._newest}}
