"""The engine as it was before plans/database.md (commit ec483d3), frozen: every solve a record in memory.
check_engine.py holds the new one against it on random pools. Copied, not maintained: never edit it to make
a check pass. Slow and big by design; nothing but the checks imports it.
"""
from __future__ import annotations

import collections
import csv
import hashlib
import json
import math
import sys
from pathlib import Path

from tres.core.classify import TIME_SOURCES, charged_time
from tres.core.pool import Pool, stable_rank
from tres.core.priority import _as_list, is_stage_entry, read_stage_file, stage_ref
from tres.core.problem_sets import load_problem_set, nl_size, problem_hash
from tres.core.search_space import effective_ingredients

Done = collections.namedtuple("Done", "category rewritten cpu solve wall proc finished node job")


def solve_id(problem_sha: str, options: dict, skey: str, repeat: int) -> str:
    """A solve's id: the problem (content hash), the options, the settings key, the repeat."""
    canon = json.dumps(options, sort_keys=True, default=str)
    return hashlib.sha1(json.dumps({"p": problem_sha, "o": canon, "s": skey, "r": repeat},
                                   sort_keys=True).encode()).hexdigest()[:16]


def _num(v: str):
    try:
        return float(v) if v not in ("", None) else None
    except ValueError:
        return None


def _complete_lines(f: Path, off: int, size: int, state: dict, block: int = 4 << 20):
    """The lines of `f` from byte `off` to the last newline before `size`, decoded, read a block at a
    time (a whole results file at once, held by io.StringIO, cost ~4 bytes per character).
    state["tail"] is left as the number of bytes not read (an unfinished last line)."""
    try:
        with open(f, "rb") as fh:
            fh.seek(off)
            left, tail = size - off, b""
            while left > 0:
                buf = fh.read(min(block, left))
                if not buf:
                    break
                left -= len(buf)
                buf = tail + buf
                cut = buf.rfind(b"\n")
                if cut < 0:
                    tail = buf
                    continue
                tail = buf[cut + 1:]
                for ln in buf[:cut + 1].splitlines(keepends=True):
                    yield ln.decode("utf-8", "replace")
            state["tail"] = len(tail) + left
    except OSError:
        state["tail"] = size - off


class Work:
    """Every solve requested in a pool, its rounds and attempts, and which are done.

    A solve = problem (content hash) x config (options) x settings (UNO build, time limit,
    threads) x repeat index. A round is the date-time stamp of the request that started it;
    a normal request joins a solve's latest round, `--again` starts a new one. An attempt is a
    (solve, round) pair; it is done when a results row names it."""

    def __init__(self, pool: Pool, *, read_results: bool = True, slim: bool = False):
        self.pool = pool
        self.slim = slim
        self.problems: dict = {}      # sha -> {"sha", "name", "paths": [..], "names": set()}
        self.configs: dict = {}       # cid -> {"label", "options", "preset_match"}
        self.settings: dict = {}      # key -> {"uno", "build", "time_limit", "threads"}
        self.solves: dict = {}        # sid -> {...}
        self.attempts: dict = {}      # "sid@round" -> (sid, round)
        self.done: dict = {}          # attempt -> first row (slim: a Done record)
        self._mine: set = set()       # attempts this process recorded (mark_done): not duplicates when read back
        self.duplicates: dict = {}    # attempt -> extra row count
        self.request_ids: list = []
        self._request_seen: set = set()  # the same ids, for membership (a list was quadratic)
        self.rounds: set = set()         # every round named by a request
        self.errors: list = []
        self._offsets: dict = {}
        self._headers: dict = {}
        self._bindings = pool.uno_bindings()
        self.load_requests()
        if read_results:
            self.read_results()

    # ---- requests ----
    def load_requests(self) -> int:
        """Read request files not seen yet; return how many were new."""
        new = 0
        for f in self.pool.request_files():
            if f.stem in self._request_seen:
                continue
            try:
                req = json.loads(f.read_text())
            except (OSError, ValueError) as exc:
                self.errors.append(f"unreadable request {f.name}: {exc}")
                continue
            self.request_ids.append(f.stem)
            self._request_seen.add(f.stem)
            self._expand(req)
            new += 1
        return new

    def new_solves(self, req: dict) -> list[str]:
        """The solves a request would give a new attempt (nothing is changed)."""
        return self._expand(req, apply=False)

    def _skey(self, st: dict) -> str:
        binding = self._bindings.get(st["uno"])
        if binding is None:
            self._bindings = self.pool.uno_bindings()
            binding = self._bindings.get(st["uno"])
        build = binding["build"] if binding else f"unlinked:{st['uno']}"
        return f"{build}|{float(st['time_limit']):g}|{int(st['threads'])}"

    @staticmethod
    def _items(req: dict):
        """(problem, config id, config, repeat) for every solve a request names: problems x configs
        x repeats, or exactly the `solves` it lists (a re-run: "repeats": 0, so older TRES, which
        knows no `solves`, expands nothing)."""
        if req.get("solves"):
            probs = {p["sha1"]: p for p in req["problems"]}
            for x in req["solves"]:
                p, c = probs.get(x["problem"]), req["configs"].get(x["config"])
                if p is not None and c is not None:
                    yield p, x["config"], c, int(x["repeat"])
            return
        for p in req["problems"]:
            for cid, c in req["configs"].items():
                for r in range(int(req.get("repeats", 1))):
                    yield p, cid, c, r

    def _expand(self, req: dict, apply: bool = True) -> list[str]:
        """Give the request's solves their attempts: a new solve, or a new round with `again`.
        Returns the solves that got (apply=False: would get) a new attempt."""
        skey = self._skey(req["settings"])
        new = []
        if apply:
            st = req["settings"]
            build = skey.split("|", 1)[0]
            self.settings.setdefault(skey, {"uno": st["uno"], "build": build,
                                            "time_limit": float(st["time_limit"]),
                                            "threads": int(st["threads"])})
            for cid, c in req["configs"].items():
                self.configs.setdefault(cid, c)
            for p in req["problems"]:
                rec = self.problems.setdefault(p["sha1"], {"sha": p["sha1"], "name": p["name"],
                                                           "paths": [], "names": set()})
                if p["path"] not in rec["paths"]:
                    rec["paths"].append(p["path"])
                rec["names"].add(p["name"])
            self.rounds.add(req["round"])
        tags = set(req.get("tags", []))
        seen = set()
        for p, cid, c, r in self._items(req):
            sid = solve_id(p["sha1"], c["options"], skey, r)
            if sid in seen:
                continue
            seen.add(sid)
            s = self.solves.get(sid)
            if s is None:
                new.append(sid)
                if not apply:
                    continue
                s = self.solves[sid] = {"id": sid, "problem": p["sha1"], "config": cid,
                                        "config_orig": cid, "settings": skey,
                                        "repeat": r, "tags": set(), "rounds": [],
                                        "requests": []}
                s["rounds"].append(req["round"])
                self.attempts[sys.intern(f"{sid}@{req['round']}")] = (sid, req["round"])
            elif req.get("again") and req["round"] not in s["rounds"]:
                new.append(sid)
                if not apply:
                    continue
                s["rounds"].append(req["round"])
                self.attempts[sys.intern(f"{sid}@{req['round']}")] = (sid, req["round"])
            if apply:
                s["tags"] |= tags
                s["requests"].append(req["id"])
        return new

    # ---- results ----
    def _record(self, row: dict):
        if not self.slim:
            return row
        g = row.get
        return Done(sys.intern(g("category") or ""), g("rewritten") == "True", _num(g("cpu_time")),
                    _num(g("solve_time")), _num(g("wall_time")), _num(g("proc_cpu_time")), g("finished") or "",
                    sys.intern(g("node") or ""), sys.intern(g("job") or ""))

    def mark_done(self, attempt: str, row: dict) -> bool:
        """A row this process wrote itself (a runner's finished solve); False if already done."""
        if attempt in self.done:
            return False
        attempt = sys.intern(attempt)
        self.done[attempt] = self._record(row)
        self._mine.add(attempt)
        return True

    def read_results(self, on_row=None) -> list:
        """Read rows added to any results file since the last call. Returns the new rows (slim:
        the attempts that became done, without duplicates); `on_row(row)` is called with each
        new row as a dict, so callers can aggregate without keeping them."""
        new_rows = []
        for f in self.pool.results_files():
            off = self._offsets.get(f, 0)
            try:
                size = f.stat().st_size
            except OSError:
                continue
            if size <= off:
                continue
            state = {"tail": size - off}
            rows = csv.reader(_complete_lines(f, off, size, state))   # streamed, a block at a time
            if f not in self._headers:
                first = next(rows, None)
                if first is None:
                    continue
                self._headers[f] = first
            header = self._headers[f]
            for vals in rows:
                if len(vals) != len(header):
                    continue
                row = dict(zip(header, vals))
                a = row.get("attempt")
                if not a:
                    continue
                a = sys.intern(a)
                if a in self._mine:               # this process's own row, read back from its file
                    self._mine.discard(a)
                    if on_row is not None:
                        on_row(row)
                    continue
                if a in self.done:
                    self.duplicates[a] = self.duplicates.get(a, 0) + 1
                    if not self.slim:
                        new_rows.append(row)
                else:
                    self.done[a] = self._record(row)
                    new_rows.append(a if self.slim else row)
                if on_row is not None:
                    on_row(row)
            self._offsets[f] = size - state["tail"]    # up to the last complete line
        return new_rows

    def pending(self) -> list[str]:
        return [a for a in self.attempts if a not in self.done]


class Matcher:
    """Selector matching over a pool's Work, with per-problem facts cached."""

    def __init__(self, work):
        self.work = work
        self._sizes: dict = {}
        self._sets: dict = {}
        self._eff: dict = {}
        self._solvesets: dict = {}

    def size(self, sha):
        if sha not in self._sizes:
            from tres.core.utils import REPO_ROOT
            rec = self.work.problems[sha]
            self._sizes[sha] = nl_size(REPO_ROOT / rec["paths"][0]) if rec["paths"] else (None, None)
        return self._sizes[sha]

    def set_hashes(self, spec):
        if spec not in self._sets:
            hashes = set()
            for p in load_problem_set(spec):
                if Path(p).is_file():
                    hashes.add(problem_hash(p))
            self._sets[spec] = hashes
        return self._sets[spec]

    def effective(self, cid):
        if cid not in self._eff:
            self._eff[cid] = {k: str(v) for k, v in
                              effective_ingredients(self.work.configs[cid]["options"]).items()}
        return self._eff[cid]

    def solve_set(self, sel: dict) -> frozenset:
        """A selector's `solves` as a set, once per selector (a long list scanned per solve was
        quadratic)."""
        hit = self._solvesets.get(id(sel))
        if hit is None or hit[0] is not sel:
            hit = self._solvesets[id(sel)] = (sel, frozenset(_as_list(sel["solves"])))
        return hit[1]

    def matches(self, sel: dict, sid: str) -> bool:
        s = self.work.solves[sid]
        if "solves" in sel and sid not in self.solve_set(sel):
            return False
        if "tags" in sel and not (s["tags"] & set(_as_list(sel["tags"]))):
            return False
        pr = sel.get("problems")
        if pr:
            rec = self.work.problems[s["problem"]]
            if "names" in pr and not (rec["names"] & set(_as_list(pr["names"]))):
                return False
            if "set" in pr and s["problem"] not in self.set_hashes(pr["set"]):
                return False
            nv, nc = self.size(s["problem"])
            for key, val, lo in (("min_vars", nv, True), ("max_vars", nv, False),
                                 ("min_cons", nc, True), ("max_cons", nc, False)):
                if key in pr:
                    if val is None or (val < pr[key] if lo else val > pr[key]):
                        return False
        co = sel.get("configs")
        if co:
            c = self.work.configs[s["config"]]
            if "ids" in co and s["config"] not in _as_list(co["ids"]):
                return False
            if "labels" in co and c["label"] not in _as_list(co["labels"]):
                return False
            if "preset" in co and c.get("preset_match") not in _as_list(co["preset"]):
                return False
            if "where" in co:
                eff = self.effective(s["config"])
                for k, want in co["where"].items():
                    if eff.get(k) not in [str(w) for w in _as_list(want)]:
                        return False
        se = sel.get("settings")
        if se:
            st = self.work.settings[s["settings"]]
            for k in ("uno", "threads"):
                if k in se and str(st[k]) not in [str(x) for x in _as_list(se[k])]:
                    return False
            if "time_limit" in se and float(st["time_limit"]) not in [float(x) for x in _as_list(se["time_limit"])]:
                return False
            if "repeat" in se and s["repeat"] not in [int(x) for x in _as_list(se["repeat"])]:
                return False
        return True


class Ranking:
    """The dispatch order of a pool's pending attempts under one version of the order."""

    def __init__(self, work, version: dict, seed: int, first_ids: list[str], stage=None):
        self.work, self.version, self.seed = work, version, seed
        self.matcher = Matcher(work)
        self.first_pos = {sid: i for i, sid in enumerate(first_ids)}
        self.tiers = version.get("tiers", [])
        self.park = [p for p in version.get("park", []) if not is_stage_entry(p)]
        if stage is None:                    # Stage's file, read here so every caller sees it
            stage = read_stage_file(getattr(work, "pool", None), stage_ref(version))
        self.held, self.released = stage
        self._cache: dict = {}
        self._parked: dict = {}

    def base(self, sid: str) -> tuple:
        s = self.work.solves[sid]
        return (stable_rank(self.seed, "problem", s["problem"]),
                stable_rank(self.seed, "solve", sid), s["repeat"])

    def parked(self, sid: str) -> bool:
        """Held in Stage, or (not released from Stage and) matched by a park rule."""
        p = self._parked.get(sid)
        if p is None:
            p = self._parked[sid] = sid in self.held or (
                sid not in self.released and any(self.matcher.matches(x, sid) for x in self.park))
        return p

    def parked_by(self, sid: str) -> str | None:
        """Why a solve is held back: "held" (Stage), "rule: <name or selector>", or None."""
        if sid in self.held:
            return "held"
        if sid in self.released:
            return None
        for x in self.park:
            if self.matcher.matches(x, sid):
                return "rule: " + (x.get("name") or json.dumps(x, sort_keys=True))
        return None

    def tier(self, sid: str) -> int | None:
        if sid in self.first_pos:
            return 0
        for i, t in enumerate(self.tiers):
            if self.matcher.matches(t, sid):
                return 1 + i
        return 1 + len(self.tiers)

    def key(self, attempt: str) -> tuple:
        k = self._cache.get(attempt)
        if k is None:
            sid, rnd = self.work.attempts[attempt]
            if sid in self.first_pos:
                k = (0, self.first_pos[sid], 0, 0, rnd)
            else:
                k = (self.tier(sid), *self.base(sid), rnd)
            self._cache[attempt] = k
        return k

    def tier_name(self, attempt: str) -> str:
        t = self.key(attempt)[0]
        if t == 0:
            return "first"
        if t <= len(self.tiers):
            return self.tiers[t - 1].get("name") or f"tier {t}"
        return "base order"

    def order(self, attempts) -> list[str]:
        return sorted(attempts, key=self.key)


def solve_lists(work, rk: Ranking) -> tuple[list[str], list[str]]:
    """The pending solves in rank order, one entry each (its first pending attempt): the Queue
    (runnable) and Stage (parked)."""
    queue, stage, seen = [], [], set()
    for a in rk.order(work.pending()):
        sid = work.attempts[a][0]
        if sid in seen:
            continue
        seen.add(sid)
        (stage if rk.parked(sid) else queue).append(sid)
    return queue, stage


def pending_solves(work) -> set:
    return {work.attempts[a][0] for a in work.attempts if a not in work.done}


def completed(work) -> list[tuple[str, str]]:
    """(finished, solve) for every solve with no attempt left to run, oldest first."""
    pend = pending_solves(work)
    last: dict = {}
    for a, d in work.done.items():
        sid = work.attempts.get(a, (None,))[0]
        if sid is None or sid in pend:
            continue
        t = (d.finished if hasattr(d, "finished") else d.get("finished")) or ""
        if t > last.get(sid, ""):
            last[sid] = t
    return sorted((t, sid) for sid, t in last.items())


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
        cell = (rnd, row.get("attempt"), cat, row.get("rewritten") in ("1", "True"), times)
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
