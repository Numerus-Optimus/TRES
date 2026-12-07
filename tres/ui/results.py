"""The Results tab's numbers (plans/frontend.md, "Results"), kept up to date as result rows are read
(Work.read_results(on_row=Results.add)), so a refresh never reads the results again. Stdlib only.

Solves are compared only within a group of the same UNO build, time limit, threads and CPU model
(tres.core.report's comparability key). In a group, each (problem, configuration) counts once: its
latest round, its first result there (a later repeat of the same round does not replace it). Per
configuration the outcome counts and the time charged for each time source (cpu, solve, wall;
tres.core.classify.charged_time: a timeout charges the time limit) are kept by difference as cells
change; the ranking is as tres.core.run_batch.summarize ranks: complete first, then reliability,
then the cumulative time. The grid, performance profiles (Dolan and Moré) and comparisons of two
configurations are computed when asked, and remembered until the results change.
"""
from __future__ import annotations

import math

from tres.core.classify import TIME_SOURCES, charged_time

CATS = ("solved", "unsolved", "timeout", "invalid", "crash")
CODE = {"solved": "s", "unsolved": "u", "timeout": "t", "invalid": "i", "crash": "c"}


def _num(v):
    try:
        return float(v) if v not in ("", None) else None
    except (TypeError, ValueError):
        return None


def group_key(row: dict) -> str:
    tl = _num(row.get("time_limit"))
    return f"{row.get('uno_build')}|{tl:g}|{row.get('threads')}|{row.get('cpu_model')}" if tl is not None else "?"


class Group:
    def __init__(self, key: str):
        self.key = key
        self.cells: dict = {}          # (problem_sha, config_id) -> (round, attempt, category, rewritten, (cpu, solve, wall))
        self.tally: dict = {}          # config_id -> {"n": , cats..., "rewritten": , times: [cpu, solve, wall]}
        self.problems: dict = {}       # problem_sha -> name
        self.per_problem: dict = {}    # problem_sha -> number of configurations with a cell
        self.version = 0

    def _apply(self, cid: str, cell, sign: int) -> None:
        t = self.tally.setdefault(cid, {"n": 0, **{c: 0 for c in CATS}, "rewritten": 0, "times": [0.0, 0.0, 0.0]})
        t["n"] += sign
        t[cell[2]] = t.get(cell[2], 0) + sign
        t["rewritten"] += sign * int(cell[3])
        for i in range(3):
            t["times"][i] += sign * cell[4][i]

    def add(self, row: dict) -> None:
        sha, cid, rnd = row.get("problem_sha"), row.get("config_id"), row.get("round") or ""
        if not sha or not cid:
            return
        k = (sha, cid)
        old = self.cells.get(k)
        if old is not None and (old[1] == row.get("attempt") or rnd <= old[0]):
            return                                         # a duplicate, a repeat, or an older round
        tl = _num(row.get("time_limit")) or 0.0
        cpu = _num(row.get("cpu_time"))
        times = tuple(charged_time(source=s, time_limit=tl, timed_out=row.get("timed_out") in ("1", "True"),
                                   optimization_status=row.get("optimization_status"),
                                   cpu_seconds=cpu if cpu is not None else _num(row.get("proc_cpu_time")),
                                   solve_time=_num(row.get("solve_time")), wall_time=_num(row.get("wall_time")))
                      for s in TIME_SOURCES)
        cat = row.get("category") if row.get("category") in CODE else "crash"
        cell = (rnd, row.get("attempt"), cat, bool(row.get("rewritten")), times)       # (it names what UNO rewrote)
        if old is not None:
            self._apply(cid, old, -1)
        else:
            self.per_problem[sha] = self.per_problem.get(sha, 0) + 1
        self.cells[k] = cell
        self._apply(cid, cell, +1)
        self.problems.setdefault(sha, row.get("problem") or sha[:8])
        self.version += 1


class Results:
    def __init__(self):
        self.groups: dict[str, Group] = {}
        self._memo: dict = {}

    def add(self, row: dict) -> None:
        gk = group_key(row)
        g = self.groups.get(gk)
        if g is None:
            g = self.groups[gk] = Group(gk)
        g.add(row)

    def group(self, key: str | None) -> Group | None:
        if key and key in self.groups:
            return self.groups[key]
        return max(self.groups.values(), key=lambda g: len(g.cells), default=None)   # the biggest

    def summary(self) -> list[dict]:
        out = []
        for g in sorted(self.groups.values(), key=lambda g: -len(g.cells)):
            uno, tl, th, cpu = (g.key.split("|") + ["", "", "", ""])[:4]
            out.append({"key": g.key, "uno_build": uno, "time_limit": tl, "threads": th, "cpu_model": cpu,
                        "solves": len(g.cells), "problems": len(g.problems), "configs": len(g.tally)})
        return out

    def _memoized(self, g: Group, what: str, fn):
        k = (g.key, what)
        hit = self._memo.get(k)
        if hit and hit[0] == g.version:
            return hit[1]
        v = fn()
        self._memo[k] = (g.version, v)
        return v

    # ---- the ranking ----
    def ranking(self, key: str | None, source: str, labels: dict, common: bool = False) -> dict:
        g = self.group(key)
        if g is None:
            return {"group": None, "rows": [], "problems": 0}
        si = TIME_SOURCES.index(source)
        if not common:
            tallies, n_problems = g.tally, len(g.problems)
        else:
            tallies, n_problems = self._memoized(g, "common", lambda: self._common_tally(g)), None
        n_cfg = len(g.tally)
        full = {sha for sha, n in g.per_problem.items() if n == n_cfg}
        rows = []
        for cid, t in tallies.items():
            if not t["n"]:
                continue
            rows.append({"config_id": cid, "label": labels.get(cid, cid), "n_done": t["n"], "n_solved": t["solved"],
                         "reliability": t["solved"] / t["n"], "cum_time": t["times"][si],
                         **{f"n_{c}": t[c] for c in CATS if c != "solved"}, "n_rewritten": t["rewritten"],
                         "complete": common or t["n"] == len(g.problems)})
        rows.sort(key=lambda r: (not r["complete"], -r["reliability"], r["cum_time"]))
        for i, r in enumerate(rows, 1):
            r["rank"] = i
        return {"group": g.key, "rows": rows, "problems": len(g.problems), "common_problems": len(full),
                "time_source": source, "common": common}

    def _common_tally(self, g: Group) -> dict:
        n_cfg = len(g.tally)
        full = {sha for sha, n in g.per_problem.items() if n == n_cfg}
        out: dict = {}
        for (sha, cid), cell in g.cells.items():
            if sha not in full:
                continue
            t = out.setdefault(cid, {"n": 0, **{c: 0 for c in CATS}, "rewritten": 0, "times": [0.0, 0.0, 0.0]})
            t["n"] += 1
            t[cell[2]] += 1
            t["rewritten"] += int(cell[3])
            for i in range(3):
                t["times"][i] += cell[4][i]
        return out

    # ---- the grid ----
    def grid(self, key: str | None, source: str, labels: dict, sort: str = "name") -> dict:
        """Configurations (ranked) × problems: one character per cell (s u t i c, or - when not done)."""
        g = self.group(key)
        if g is None:
            return {"group": None, "configs": [], "problems": [], "rows": []}
        ranked = [r["config_id"] for r in self.ranking(g.key, source, labels)["rows"]]

        def build():
            probs = sorted(g.problems, key=lambda sha: g.problems[sha])
            if sort == "solved":
                solved = {sha: 0 for sha in probs}
                for (sha, cid), cell in g.cells.items():
                    solved[sha] += cell[2] == "solved"
                probs.sort(key=lambda sha: (-solved[sha], g.problems[sha]))
            col = {sha: i for i, sha in enumerate(probs)}
            rows = {cid: ["-"] * len(probs) for cid in ranked}
            for (sha, cid), cell in g.cells.items():
                if cid in rows:
                    rows[cid][col[sha]] = CODE[cell[2]]
            return {"problems": [g.problems[s] for s in probs], "rows": {cid: "".join(r) for cid, r in rows.items()}}
        b = self._memoized(g, f"grid:{sort}:{source}", build)
        return {"group": g.key, "problems": b["problems"], "configs": [{"config_id": c, "label": labels.get(c, c)} for c in ranked],
                "rows": [b["rows"][c] for c in ranked]}

    # ---- performance profiles ----
    def profile(self, key: str | None, source: str, labels: dict, configs: list[str], taus: list[float] | None = None) -> dict:
        """Dolan-Moré: for each configuration, the share of the problems (that some chosen
        configuration solved) it solved within tau times the best time."""
        g = self.group(key)
        if g is None or not configs:
            return {"group": None, "taus": [], "series": []}
        si = TIME_SOURCES.index(source)
        chosen = set(configs)
        best: dict = {}
        times: dict = {c: {} for c in configs}
        for (sha, cid), cell in g.cells.items():
            if cid in chosen and cell[2] == "solved":
                t = max(cell[4][si], 1e-6)
                times[cid][sha] = t
                best[sha] = min(best.get(sha, math.inf), t)
        n = len(best)
        if not taus:                       # 81 log-spaced points from 1 to a round number past the largest ratio
            worst = max((t / best[sha] for c in configs for sha, t in times[c].items()), default=1.0)
            top = next((v for v in (b * 10 ** k for k in range(5) for b in (2, 5, 10)) if v >= worst * 1.05), 10 ** 4)
            taus = [round(top ** (i / 80), 4) for i in range(81)]
        series = []
        for cid in configs:
            ratios = sorted(times[cid][sha] / best[sha] for sha in times[cid])
            vals, j = [], 0
            for tau in taus:
                while j < len(ratios) and ratios[j] <= tau * (1 + 1e-9):
                    j += 1
                vals.append(j / n if n else 0.0)
            series.append({"config_id": cid, "label": labels.get(cid, cid), "values": vals, "solved": len(ratios)})
        return {"group": g.key, "taus": taus, "problems": n, "time_source": source, "series": series}

    # ---- two configurations, problem by problem ----
    def compare(self, key: str | None, source: str, labels: dict, a: str, b: str) -> dict:
        g = self.group(key)
        if g is None:
            return {"group": None, "rows": []}
        si = TIME_SOURCES.index(source)
        rows, summary = [], {"a_only": 0, "b_only": 0, "both": 0, "neither": 0, "a_faster": 0, "b_faster": 0}
        for sha, name in sorted(g.problems.items(), key=lambda kv: kv[1]):
            ca, cb = g.cells.get((sha, a)), g.cells.get((sha, b))
            if ca is None or cb is None:
                continue
            sa, sb = ca[2] == "solved", cb[2] == "solved"
            summary["both" if sa and sb else "a_only" if sa else "b_only" if sb else "neither"] += 1
            if sa and sb:
                summary["a_faster" if ca[4][si] < cb[4][si] else "b_faster"] += ca[4][si] != cb[4][si]
            rows.append({"problem": name, "a": ca[2], "b": cb[2], "a_time": round(ca[4][si], 6), "b_time": round(cb[4][si], 6)})
        return {"group": g.key, "a": {"config_id": a, "label": labels.get(a, a)}, "b": {"config_id": b, "label": labels.get(b, b)},
                "time_source": source, "summary": summary, "rows": rows}
