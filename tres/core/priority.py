"""The order of a pool's solves: numbered versions in priority.d/, selectors, ranking.

Each version of the order is a file priority.d/NNNNNN.json, created exclusively (one writer
wins each number; plans/run_queue.md, decision Q14). The highest valid number is the current
order. A change made as an *operation* (first, park, unpark, pause, ...) is re-applied on top
of a newer version if another writer got there first; a *whole-file replacement* (a hand edit,
an order import) made from an older version is refused.

A version:
  {"format": 1, "version": 9, "based_on": 8,
   "by": {"user", "via", "time", "change"},
   "pause": false, "stop": false, "pause_since": null,
   "first": "first/<sha1>.csv" | null,    # explicit per-solve order, run before every tier
   "tiers": [{"name": ..., <selectors>}, ...],
   "park":  [{<selectors>}, ...]}

Selectors (AND between keys, OR inside a list):
  solves: [solve ids]       tags: [tags]
  problems: {names, set (problem-set JSON), min_vars, max_vars, min_cons, max_cons}
  configs:  {ids, labels, preset, where: {option: value | [values]}}
  settings: {uno, time_limit, threads, repeat}

Ranking key of a pending attempt: (0, position) if its solve is in `first`; else (1 + i, base)
for the first tier i it matches; else (1 + len(tiers), base). The base rank goes problem by
problem (hash of the seed and the problem), then by solve (hash of the seed and the solve id),
so adding work never reorders what was already there (decision Q1).

Stage (the Queue board's held-back solves, plans/queue_board.md) is one entry of `park`:
{"name": "stage", "solves": "stage/<sha1>.csv"}, a content-addressed file of `solve,state` rows,
state `held` (not run until released) or `released` (run although a park rule matches it). Kept
in `park` so a version stays valid to older TRES, whose Matcher reads it as a list of one id that
matches nothing: older runners ignore Stage but keep obeying the rest. A parked solve:
held, or (not released and a park rule matches). `clear` and `unpark --all` keep Stage. Stdlib
only.
"""
from __future__ import annotations

import copy
import csv
import getpass
import hashlib
import io
import json
import os
import re
import time
from pathlib import Path

from .pool import Pool, PoolError, create_exclusive, iso, stable_rank, write_atomic
from .problem_sets import load_problem_set, nl_size, problem_hash
from .search_space import effective_ingredients

FORMAT = 1
EMPTY = {"format": FORMAT, "version": 0, "based_on": None, "by": None, "pause": False,
         "stop": False, "pause_since": None, "first": None, "tiers": [], "park": []}
SELECTOR_KEYS = {"name", "solves", "tags", "problems", "configs", "settings"}
PROBLEM_KEYS = {"names", "set", "min_vars", "max_vars", "min_cons", "max_cons"}
CONFIG_KEYS = {"ids", "labels", "preset", "where"}
SETTING_KEYS = {"uno", "time_limit", "threads", "repeat"}
STAGE_NAME = "stage"
STAGE_RE = re.compile(r"stage/[0-9a-f]{40}\.csv")
FEATURES = ("stage", "rerun-solves")       # what this TRES's runners understand (their status says so)


def is_stage_entry(sel) -> bool:
    """The park entry that holds Stage: exactly {"name": "stage", "solves": "stage/<sha1>.csv"}."""
    return (isinstance(sel, dict) and set(sel) == {"name", "solves"} and sel.get("name") == STAGE_NAME
            and isinstance(sel.get("solves"), str))


def stage_ref(version: dict) -> str | None:
    for p in version.get("park", []) or []:
        if is_stage_entry(p):
            return p["solves"]
    return None


def with_stage(version: dict, rel: str | None) -> dict:
    """The version with its Stage entry set to `rel` (none if None), always last in `park`."""
    park = [p for p in version.get("park", []) or [] if not is_stage_entry(p)]
    if rel:
        park.append({"name": STAGE_NAME, "solves": rel})
    version["park"] = park
    return version


def _as_list(v):
    return v if isinstance(v, list) else [v]


def validate(version: dict, pool: Pool | None = None) -> list[str]:
    """Problems with a version dict (empty list = valid)."""
    errs = []
    extra = set(version) - set(EMPTY)
    if extra:
        errs.append(f"unknown keys: {sorted(extra)}")
    for field in ("tiers", "park"):
        if not isinstance(version.get(field, []), list):
            errs.append(f"{field} must be a list")
            continue
        stages = 0
        for i, sel in enumerate(version.get(field, [])):
            if field == "park" and is_stage_entry(sel):
                stages += 1
                if not STAGE_RE.fullmatch(sel["solves"]):
                    errs.append(f"park[{i}]: the stage list must be 'stage/<sha1>.csv'")
                elif pool is not None and not pool.path("priority.d", sel["solves"]).is_file():
                    errs.append(f"stage list {sel['solves']} is missing")
                continue
            errs += [f"{field}[{i}]: {e}" for e in validate_selector(sel)]
        if stages > 1:
            errs.append("more than one stage entry in park")
    first = version.get("first")
    if first is not None:
        if not (isinstance(first, str) and first.startswith("first/") and first.endswith(".csv")):
            errs.append("first must be 'first/<sha1>.csv' or null")
        elif pool is not None and not pool.path("priority.d", first).is_file():
            errs.append(f"first list {first} is missing")
    for b in ("pause", "stop"):
        if not isinstance(version.get(b, False), bool):
            errs.append(f"{b} must be true or false")
    return errs


def validate_selector(sel: dict) -> list[str]:
    if not isinstance(sel, dict):
        return ["a selector must be an object"]
    errs = []
    extra = set(sel) - SELECTOR_KEYS
    if extra:
        errs.append(f"unknown selector keys {sorted(extra)}")
    if any(isinstance(x, str) and x.startswith("stage/") for x in _as_list(sel.get("solves", []))):
        errs.append("solves: a stage list belongs only in the order's own stage entry")
    for key, allowed in (("problems", PROBLEM_KEYS), ("configs", CONFIG_KEYS),
                         ("settings", SETTING_KEYS)):
        sub = sel.get(key)
        if sub is None:
            continue
        if not isinstance(sub, dict):
            errs.append(f"{key} must be an object")
        elif set(sub) - allowed:
            errs.append(f"unknown {key} keys {sorted(set(sub) - allowed)}")
    if isinstance(sel.get("problems"), dict) and sel["problems"].get("set"):
        try:
            load_problem_set(sel["problems"]["set"])
        except (OSError, ValueError) as exc:
            errs.append(f"problems.set: {exc}")
    return errs


# --------------------------------------------------------------------------- #
# Versions
# --------------------------------------------------------------------------- #
class Priority:
    def __init__(self, pool: Pool):
        self.pool = pool
        self.dir = pool.path("priority.d")
        self._current = None              # (stamp of priority.d, version, errors)
        self._history: dict = {}          # version number -> its history entry (files never change)

    def version_files(self) -> list[tuple[int, Path]]:
        out = []
        for f in self.dir.glob("*.json"):
            if f.stem.isdigit():
                out.append((int(f.stem), f))
        return sorted(out)

    def load(self, n: int) -> dict:
        return json.loads(self.dir.joinpath(f"{n:06d}.json").read_text())

    def _stamp(self):
        try:
            st = os.stat(self.dir)
            return (st.st_mtime_ns, st.st_size, st.st_nlink)
        except OSError:
            return None

    def current(self, errors: list | None = None) -> dict:
        """The highest-numbered valid version (EMPTY if none). Invalid ones are skipped and
        reported in `errors`. Remembered until priority.d/ changes (a new version is a new file
        there), since validating may read problem sets."""
        stamp = self._stamp()
        if self._current is not None and stamp is not None and self._current[0] == stamp:
            if errors is not None:
                errors.extend(self._current[2])
            return copy.deepcopy(self._current[1])
        errs: list = []
        v = self._read_current(errs)
        self._current = (stamp, v, errs)
        if errors is not None:
            errors.extend(errs)
        return copy.deepcopy(v)

    def _read_current(self, errors: list) -> dict:
        for n, f in reversed(self.version_files()):
            try:
                v = json.loads(f.read_text())
            except (OSError, ValueError) as exc:
                if errors is not None:
                    errors.append(f"version {n}: unreadable ({exc})")
                continue
            problems = validate(v, self.pool)
            if problems:
                if errors is not None:
                    errors.append(f"version {n}: " + "; ".join(problems))
                continue
            return v
        return copy.deepcopy(EMPTY)

    def latest_number(self) -> int:
        files = self.version_files()
        return files[-1][0] if files else 0

    def _publish(self, new: dict, base_n: int, via: str, change: str) -> bool:
        new = dict(new)
        new.update({"format": FORMAT, "version": base_n + 1, "based_on": base_n,
                    "by": {"user": getpass.getuser(), "via": via, "time": iso(), "change": change}})
        errs = validate(new, self.pool)
        if errs:
            raise PoolError("invalid order: " + "; ".join(errs))
        return create_exclusive(self.dir / f"{base_n + 1:06d}.json", json.dumps(new, indent=1) + "\n")

    def apply(self, op, *, via: str, change: str, tries: int = 20) -> dict:
        """Apply an operation (current dict -> new dict) as the next version; on a conflict
        re-read and re-apply. Returns the version written."""
        for _ in range(tries):
            base_n = self.latest_number()
            cur = self.current()
            new = op(copy.deepcopy(cur))
            if self._publish(new, base_n, via, change):
                return self.load(base_n + 1)
        raise PoolError("could not write a new version of the order (too many concurrent writers)")

    def replace(self, new: dict, *, based_on: int | None = None, via: str, change: str,
                force: bool = False) -> dict:
        """Write a whole new order. Refused if the order changed since `based_on`."""
        base_n = self.latest_number()
        if not force and based_on is not None and based_on != base_n:
            since = [h for h in self.history() if h["version"] > based_on]
            lines = [f"version {h['version']} by {h['via']} at {h['time']}: {h['change']}" for h in since]
            raise PoolError("the order changed since you started (version "
                            f"{based_on} -> {base_n}):\n  " + "\n  ".join(lines))
        body = {k: new.get(k, EMPTY[k]) for k in ("pause", "stop", "pause_since", "first", "tiers", "park")}
        if not self._publish(body, base_n, via, change):
            raise PoolError("someone else wrote a new version at the same moment; read it and retry")
        return self.load(base_n + 1)

    def history(self) -> list[dict]:
        out = []
        for n, f in self.version_files():
            h = self._history.get(n)
            if h is None:
                try:
                    v = json.loads(f.read_text())
                    by = v.get("by") or {}
                    errs = validate(v, self.pool)
                    h = {"version": n, "user": by.get("user"), "via": by.get("via"),
                         "time": by.get("time"), "change": by.get("change"), "valid": not errs}
                    if errs and all(e.endswith(" is missing") for e in errs):
                        h["pruned"] = True           # its first/stage file was pruned (prune_files)
                    self._history[n] = h             # a version file never changes once written
                except (OSError, ValueError):
                    h = {"version": n, "valid": False, "change": "unreadable"}
            out.append(h)
        return out

    # ---- first lists ----
    def _store(self, sub: str, text: str) -> str:
        """A content-addressed list file (first/ or stage/); an existing one is touched, so
        prune_files never deletes a file a new version is about to name again."""
        rel = f"{sub}/{hashlib.sha1(text.encode()).hexdigest()}.csv"
        path = self.dir / rel
        if path.exists():
            try:
                os.utime(path)
            except OSError:
                pass
        else:
            write_atomic(path, text)
        return rel

    def store_first(self, solve_ids: list[str]) -> str:
        return self._store("first", "solve\n" + "".join(f"{s}\n" for s in solve_ids))

    def store_stage(self, held, released=()) -> str | None:
        """Stage's file (held and released solves); None when both are empty."""
        rows = sorted([("held", s) for s in set(held)] + [("released", s) for s in set(released) - set(held)])
        if not rows:
            return None
        return self._store("stage", "solve,state\n" + "".join(f"{s},{st}\n" for st, s in rows))

    def read_stage(self, rel: str | None) -> tuple[frozenset, frozenset]:
        return read_stage_file(self.pool, rel)

    def prune_files(self, keep_versions: int = 20, min_age_s: float = 3600.0) -> list[str]:
        """Delete first/ and stage/ files that none of the newest `keep_versions` versions (nor the
        current valid one) names and that are older than `min_age_s`. Versions older than that
        can then no longer be restored (their history says pruned). Never called by runners."""
        refs = set()
        versions = [f for _, f in self.version_files()[-keep_versions:]]
        for f in versions:
            try:
                v = json.loads(f.read_text())
            except (OSError, ValueError):
                continue
            refs |= {r for r in (v.get("first"), stage_ref(v)) if r}
        cur = self.current()
        refs |= {r for r in (cur.get("first"), stage_ref(cur)) if r}
        now, out = time.time(), []
        for sub in ("first", "stage"):
            for f in sorted((self.dir / sub).glob("*.csv")):
                rel = f"{sub}/{f.name}"
                try:
                    if rel in refs or now - f.stat().st_mtime < min_age_s:
                        continue
                    f.unlink()
                    out.append(rel)
                except OSError:
                    continue
        return out

    def read_first(self, rel: str | None) -> list[str]:
        if not rel:
            return []
        try:
            text = (self.dir / rel).read_text()
        except OSError:
            return []
        rows = list(csv.reader(io.StringIO(text)))
        return [r[0] for r in rows[1:] if r]


_STAGE_CACHE: dict = {}                    # (pool root, rel) -> (held, released); the files never change


def read_stage_file(pool, rel: str | None) -> tuple[frozenset, frozenset]:
    """Stage's held and released solves (empty sets when there is no stage list or no file)."""
    if not rel or pool is None:
        return frozenset(), frozenset()
    key = (str(pool.root), rel)
    hit = _STAGE_CACHE.get(key)
    if hit is None:
        held, released = set(), set()
        try:
            lines = pool.path("priority.d", rel).read_text().splitlines()
        except OSError:
            return frozenset(), frozenset()
        for line in lines[1:]:
            sid, _, state = line.partition(",")
            (released if state.strip() == "released" else held).add(sid.strip())
        hit = (frozenset(held), frozenset(released))
        while len(_STAGE_CACHE) >= 4:
            _STAGE_CACHE.pop(next(iter(_STAGE_CACHE)))
        _STAGE_CACHE[key] = hit
    return hit


# --------------------------------------------------------------------------- #
# Operations (current dict -> new dict)
# --------------------------------------------------------------------------- #
def op_first(sel: dict, name: str | None = None):
    def op(v):
        tier = {k: val for k, val in sel.items() if k != "name"}
        if name:
            tier["name"] = name
        # the same tier again moves it to the top instead of adding a copy
        v["tiers"] = [tier] + [t for t in v.get("tiers", []) if t != tier]
        return v
    return op


def op_park(sel: dict):
    def op(v):
        if sel not in v.get("park", []):
            v["park"] = v.get("park", []) + [sel]
        return v
    return op


def op_unpark(sel: dict | None):
    """Lift one park rule, or every rule (None); Stage stays (it is not a rule)."""
    def op(v):
        v["park"] = [p for p in v.get("park", []) if (is_stage_entry(p) if sel is None else p != sel)]
        return v
    return op


def op_pause(v):
    v["pause"] = True
    v["pause_since"] = iso()
    return v


def op_unpause(v):
    v["pause"] = False
    v["stop"] = False
    v["pause_since"] = None
    return v


def op_stop(v):
    v["stop"] = True
    return v


def op_clear(v):
    """Back to the base order: no tiers, park rules or first list. Stage stays."""
    v["tiers"], v["first"] = [], None
    v["park"] = [p for p in v.get("park", []) if is_stage_entry(p)]
    return v


def op_set_first(rel: str | None):
    def op(v):
        v["first"] = rel
        return v
    return op


def chain(*ops):
    def op(v):
        for o in ops:
            v = o(v)
        return v
    return op


# --------------------------------------------------------------------------- #
# Matching and ranking
# --------------------------------------------------------------------------- #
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
            from .utils import REPO_ROOT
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


def selector_from_args(*, solves=None, tags=None, problems=None, problem_set=None,
                       configs=None, labels=None, preset=None, where=None, settings=None,
                       min_vars=None, max_vars=None, min_cons=None, max_cons=None) -> dict:
    """Build a selector from CLI-style arguments (None = not given)."""
    sel: dict = {}
    if solves:
        sel["solves"] = list(solves)
    if tags:
        sel["tags"] = list(tags)
    pr = {}
    if problems:
        pr["names"] = list(problems)
    if problem_set:
        pr["set"] = problem_set
    for k, v in (("min_vars", min_vars), ("max_vars", max_vars), ("min_cons", min_cons),
                 ("max_cons", max_cons)):
        if v is not None:
            pr[k] = int(v)
    if pr:
        sel["problems"] = pr
    co = {}
    if configs:
        co["ids"] = list(configs)
    if labels:
        co["labels"] = list(labels)
    if preset:
        co["preset"] = list(preset)
    if where:
        co["where"] = dict(where)
    if co:
        sel["configs"] = co
    if settings:
        sel["settings"] = dict(settings)
    return sel
