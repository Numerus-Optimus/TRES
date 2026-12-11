"""The Results tab's numbers (plans/frontend.md, "Results"), asked of the pool's database of finished solves
(tres/core/index.py), which keeps the tallies they need as rows arrive. Stdlib only.

Solves are compared only within a group of the same UNO build, time limit, threads and CPU model. In a group
each (problem, configuration) counts once: of its repeats the one with the newest round, then the first. The
ranking is as tres.core.run_batch.summarize ranks: complete first, then reliability, then the cumulative time
charged (a timeout charges the time limit). It, and the grid, give the best LIMIT configurations and say how
many there are; reliability against time has a point per configuration, with the Pareto front; comparisons are of
chosen ones. What takes long is remembered until the results change.
"""
from __future__ import annotations

import itertools

from tres.core.classify import TIME_SOURCES
from tres.core.index import CATS, Index

CODE = {"solved": "s", "unsolved": "u", "timeout": "t", "invalid": "i", "crash": "c"}
LIMIT = 1_000                 # configurations in the ranking and the grid
COMMON_MAX = 2_000            # with more, "common problems" is not worked out
PARETO_LIMIT = 2_000          # configurations drawn against time: the front, then the most reliable others


class Results:
    def __init__(self, index: Index):
        self.index = index
        self._memo: dict = {}

    def _memoized(self, what, fn):
        v = self.index.version
        hit = self._memo.get(what)
        if hit is None or hit[0] != v:
            hit = self._memo[what] = (v, fn())
            while len(self._memo) > 30:
                self._memo.pop(next(iter(self._memo)))
        return hit[1]

    # ---- groups ----
    def summary(self) -> list[dict]:
        out = []
        for no, key in self.index.q("SELECT no, key FROM grp"):
            solves, configs = self.index.q1("SELECT sum(n), count(*) FROM tally WHERE grp=? AND n>0", (no,))
            if not solves:
                continue
            uno, tl, th, cpu = (key.split("|") + ["", "", "", ""])[:4]
            out.append({"key": key, "uno_build": uno, "time_limit": tl, "threads": th, "cpu_model": cpu, "solves": solves,
                        "problems": self.index.q1("SELECT count(*) FROM prob WHERE grp=? AND n>0", (no,))[0], "configs": configs})
        return sorted(out, key=lambda g: -g["solves"])

    def group(self, key: str | None):
        """(number, key) of a group: the one named, else the biggest; None if there is none."""
        gs = self._memoized("groups", self.summary)
        if not gs:
            return None
        k = key if any(g["key"] == key for g in gs) else gs[0]["key"]
        return self.index.q1("SELECT no FROM grp WHERE key=?", (k,))[0], k

    def _problems(self, g: int) -> list:
        """(sha, name, configurations with a result, solved) of a group's problems."""
        return self.index.q("SELECT sha, name, n, solved FROM prob WHERE grp=? AND n>0", (g,))

    # ---- the ranking ----
    def ranking(self, key: str | None, source: str, labels, common: bool = False, limit: int = LIMIT) -> dict:
        """labels: the pool's configurations (id -> {"label"})."""
        at = self.group(key)
        if at is None:
            return {"group": None, "rows": [], "problems": 0, "configs": 0}
        g, gk = at
        probs = self._problems(g)
        n_cfg = self.index.q1("SELECT count(*) FROM tally WHERE grp=? AND n>0", (g,))[0]
        full = [p for p in probs if p[2] == n_cfg]
        col = TIME_SOURCES[TIME_SOURCES.index(source)]

        def rank():
            if common:
                rows = self._common(g, [p[0] for p in full], TIME_SOURCES.index(source)) if n_cfg <= COMMON_MAX else []
                rows.sort(key=lambda r: (-r[2] / r[1], r[8], r[0]))
                return rows[:limit]
            return self.index.q(f"SELECT cid, n, c0, c1, c2, c3, c4, rewritten, {col} FROM tally WHERE grp=? AND n>0 "
                                f"ORDER BY n<?, -1.0*c0/n, {col}, cid LIMIT ?", (g, len(probs), limit))
        rows = []
        for i, (cid, n, solved, *cats, rewritten, t) in enumerate(self._memoized(("rank", g, source, common, limit), rank), 1):
            cid = f"{cid:012x}"
            rows.append({"config_id": cid, "label": _label(labels, cid), "n_done": n, "n_solved": solved, "reliability": solved / n, "cum_time": t,
                         **{f"n_{c}": k for c, k in zip(CATS[1:], cats)}, "n_rewritten": rewritten,
                         "complete": common or n == len(probs), "rank": i})
        out = {"group": gk, "rows": rows, "problems": len(probs), "common_problems": len(full), "time_source": source, "common": common, "configs": n_cfg}
        if common and n_cfg > COMMON_MAX:
            out["note"] = f"too many configurations ({n_cfg:,}) to compare on the problems all of them have finished"
        return out

    def _common(self, g: int, shas: list, si: int) -> list:
        """The ranking's rows over these problems only."""
        out: dict = {}
        for sha in shas:
            for cid, cell in self._cells(g, sha).items():
                t = out.setdefault(cid, [cid, 0, 0, 0, 0, 0, 0, 0, 0.0])
                t[1] += 1
                t[2 + cell[2]] += 1
                t[7] += cell[3]
                t[8] += cell[4 + si]
        return list(out.values())

    def _cells(self, g: int, sha: str, cids=None) -> dict:
        """A problem's results in a group: configuration -> (round, repeat, outcome, rewritten, cpu, solve, wall)."""
        out: dict = {}
        for repeat, slot in self.index.siblings(g, sha):
            sql, args = "SELECT cid, round, cat, rewritten, cpu, solve, wall FROM solve WHERE slot=?", [slot]
            parts = [None] if cids is None else [cids[i:i + 500] for i in range(0, len(cids), 500)]
            for part in parts:
                more = "" if part is None else f" AND cid IN ({','.join('?' * len(part))})"
                for cid, rnd, *rest in self.index.q(sql + more, [*args, *(part or [])]):
                    name = self.index.round_name(rnd)
                    if cid not in out or name > out[cid][0]:
                        out[cid] = (name, repeat, *rest)
        return out

    # ---- the grid ----
    def grid(self, key: str | None, source: str, labels, sort: str = "name") -> dict:
        """Configurations (ranked) x problems: one character per cell (s u t i c, or - when not done)."""
        at = self.group(key)
        if at is None:
            return {"group": None, "configs": [], "problems": [], "rows": []}
        g, gk = at
        rk = self.ranking(gk, source, labels)
        ranked = [r["config_id"] for r in rk["rows"]]

        def build():
            probs = sorted(self._problems(g), key=(lambda p: (-p[3], p[1])) if sort == "solved" else (lambda p: p[1]))
            ids = [int(c, 16) for c in ranked]
            rows = {c: ["-"] * len(probs) for c in ids}
            for i, (sha, *_) in enumerate(probs):
                for cid, cell in self._cells(g, sha, ids if rk["configs"] > len(ids) else None).items():
                    rows[cid][i] = CODE[CATS[cell[2]]]
            return [p[1] for p in probs], ["".join(rows[c]) for c in ids]
        names, rows = self._memoized(("grid", g, sort, source), build)
        return {"group": gk, "problems": names, "configs": [{"config_id": c, "label": _label(labels, c)} for c in ranked], "rows": rows, "n_configs": rk["configs"]}

    # ---- reliability against time: a point per configuration, and the front ----
    def pareto(self, key: str | None, source: str, labels, common: bool = False, limit: int | None = None) -> dict:
        """Each configuration's reliability and cumulative time: over every problem of the group (then only the
        configurations that finished them all are shown), or with common over the problems every configuration
        finished. On the front: no other configuration is as reliable in less time, or more reliable in as little
        (one that solves nothing is never on it). The front whole, then the most reliable of the others, up to limit."""
        limit = PARETO_LIMIT if limit is None else limit
        at = self.group(key)
        if at is None:
            return {"group": None, "points": [], "problems": 0, "configs": 0, "not_finished": 0, "front": 0}
        g, gk = at
        probs = self._problems(g)
        n_cfg = self.index.q1("SELECT count(*) FROM tally WHERE grp=? AND n>0", (g,))[0]
        si = TIME_SOURCES.index(source)

        def tallies():
            if common:
                if n_cfg > COMMON_MAX:
                    return [], 0
                full = [p[0] for p in probs if p[2] == n_cfg]
                return [(r[0], r[1], r[2], r[8]) for r in self._common(g, full, si)], len(full)
            return self.index.q(f"SELECT cid, n, c0, {TIME_SOURCES[si]} FROM tally WHERE grp=? AND n>0", (g,)), len(probs)
        rows, n = self._memoized(("pareto", g, source, common), tallies)
        pts = [(cid, solved / n, t, solved) for cid, done, solved, t in rows if n and done == n]
        front, best = set(), 0.0
        for _, same in itertools.groupby(sorted(pts, key=lambda p: (p[2], -p[1])), key=lambda p: p[2]):
            same = list(same)                      # (by time; at each, the most reliable first)
            if same[0][1] > best:
                best = same[0][1]
                front.update(p[0] for p in same if p[1] == best)
        on = sorted((p for p in pts if p[0] in front), key=lambda p: (p[2], p[0]))
        off = sorted((p for p in pts if p[0] not in front), key=lambda p: (-p[1], p[2], p[0]))

        def point(p):
            cid = f"{p[0]:012x}"
            return {"config_id": cid, "label": _label(labels, cid), "options": dict((labels.get(cid) or {}).get("options") or {}),
                    "reliability": p[1], "n_solved": p[3], "cum_time": p[2], "front": p[0] in front}
        out = {"group": gk, "time_source": source, "common": common, "problems": n, "configs": n_cfg, "not_finished": n_cfg - len(pts),
               "front": len(on), "points": [point(p) for p in on + off[:max(0, limit - len(on))]]}
        if common and n_cfg > COMMON_MAX:
            out["note"] = f"too many configurations ({n_cfg:,}) to compare on the problems all of them have finished"
        return out

    # ---- two configurations, problem by problem ----
    def compare(self, key: str | None, source: str, labels, a: str, b: str) -> dict:
        at = self.group(key)
        if at is None:
            return {"group": None, "rows": []}
        g, gk = at
        si = TIME_SOURCES.index(source)
        rows, summary = [], {"a_only": 0, "b_only": 0, "both": 0, "neither": 0, "a_faster": 0, "b_faster": 0}
        ids = _ints([a, b])
        for sha, name, *_ in sorted(self._problems(g), key=lambda p: p[1]):
            cells = self._cells(g, sha, ids)
            ca, cb = (cells.get(i) for i in (ids if len(ids) == 2 else (None, None)))
            if ca is None or cb is None:
                continue
            sa, sb = ca[2] == 0, cb[2] == 0
            summary["both" if sa and sb else "a_only" if sa else "b_only" if sb else "neither"] += 1
            if sa and sb:
                summary["a_faster" if ca[4 + si] < cb[4 + si] else "b_faster"] += ca[4 + si] != cb[4 + si]
            rows.append({"problem": name, "a": CATS[ca[2]], "b": CATS[cb[2]], "a_time": round(ca[4 + si], 6), "b_time": round(cb[4 + si], 6)})
        return {"group": gk, "a": {"config_id": a, "label": _label(labels, a)}, "b": {"config_id": b, "label": _label(labels, b)},
                "time_source": source, "summary": summary, "rows": rows}

    def cell(self, key: str | None, cid: str, problem: str):
        """What stands for a configuration and a problem (by name): (sha, group key, round, repeat, outcome), or None."""
        at = self.group(key)
        if at is None:
            return None
        g, gk = at
        for sha, name, *_ in self._problems(g):
            if name == problem:
                for c in _ints([cid]):
                    r = self.index.cell(g, sha, c)
                    if r is not None:
                        return sha, gk, r[0], r[1], CATS[r[2]]
        return None


def _ints(cids) -> list:
    out = []
    for c in cids:
        try:
            out.append(int(c, 16))
        except ValueError:
            pass
    return out


def _label(labels, cid: str) -> str:
    c = labels.get(cid)
    return cid if c is None else c["label"]
