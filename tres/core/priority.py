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
  rounds: [rounds]          the solves a request asked for first (its round)

Ranking key of a pending attempt: (0, position) if its solve is in `first`; else (1 + i, base)
for the first tier i it matches; else (1 + len(tiers), base). The base rank goes problem by
problem (hash of the seed and the problem), then by repeat, settings and configuration, in the order
their requests came (inside a request, by the configuration's id, a hash), so adding work never
reorders what was already there (decision Q1).

A selector never looks at solves one by one (only `solves` names them): it is a set of problems,
settings and repeats, and in each a set of configurations (Matcher.mask: bits, tres/core/bits.py). So
the order of 100 million solves is not a list but a way to walk them (Ranking).

Stage (the Queue board's held-back solves, plans/queue_board.md) is one entry of `park`:
{"name": "stage", "solves": "stage/<sha1>.csv"}, a content-addressed file of `solve,state` rows,
state `held` (not run until released) or `released` (run although a park rule matches it). Kept
in `park` so a version stays valid to older TRES, whose Matcher reads it as a list of one id that
matches nothing: older runners ignore Stage but keep obeying the rest. A parked solve:
held, or (not released and a park rule matches). `clear` and `unpark --all` keep Stage. A whole request
added to Stage is a park rule of Stage's own, {"name": "stage: <tag>", "rounds": [its round]}, so that no
list of its solves is needed. Stdlib only.
"""
from __future__ import annotations

import copy
import csv
import getpass
import hashlib
import io
import json
import os
import random
import re
import time
from pathlib import Path

from . import bits
from .pool import Pool, PoolError, create_exclusive, iso, stable_rank, write_atomic
from .problem_sets import load_problem_set, nl_size, problem_hash
from .search_space import effective_ingredients

FORMAT = 1
EMPTY = {"format": FORMAT, "version": 0, "based_on": None, "by": None, "pause": False,
         "stop": False, "pause_since": None, "first": None, "tiers": [], "park": []}
SELECTOR_KEYS = {"name", "solves", "tags", "problems", "configs", "settings", "rounds"}
PROBLEM_KEYS = {"names", "set", "min_vars", "max_vars", "min_cons", "max_cons"}
CONFIG_KEYS = {"ids", "labels", "preset", "where"}
SETTING_KEYS = {"uno", "time_limit", "threads", "repeat"}
STAGE_NAME = "stage"
STAGE_RE = re.compile(r"stage/[0-9a-f]{40}\.csv")
FEATURES = ("stage", "rerun-solves", "stage-rounds", "claim-ranges")     # what this TRES's runners understand (their status says so)


def is_stage_entry(sel) -> bool:
    """The park entry that holds Stage: exactly {"name": "stage", "solves": "stage/<sha1>.csv"}."""
    return (isinstance(sel, dict) and set(sel) == {"name", "solves"} and sel.get("name") == STAGE_NAME
            and isinstance(sel.get("solves"), str))


def is_stage_rule(sel) -> bool:
    """A park rule that holds a whole request in Stage."""
    return isinstance(sel, dict) and set(sel) == {"name", "rounds"} and str(sel["name"]).startswith(f"{STAGE_NAME}: ")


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
        self._current = None              # (number of the newest version there is, the one that is valid)
        self._history: dict = {}          # version number -> its history entry (files never change)

    def version_files(self) -> list[tuple[int, Path]]:
        try:
            with os.scandir(self.dir) as it:
                return sorted((int(e.name[:-5]), self.dir / e.name) for e in it if e.name.endswith(".json") and e.name[:-5].isdigit())
        except OSError:
            return []

    def load(self, n: int) -> dict:
        return json.loads(self.dir.joinpath(f"{n:06d}.json").read_text())

    def current(self, errors: list | None = None) -> dict:
        """The highest-numbered valid version (EMPTY if none). Invalid ones are skipped and
        reported in `errors`."""
        return self._newest(self.version_files(), errors)

    def _newest(self, files: list, errors: list | None = None) -> dict:
        """The newest valid one of these versions. Remembered until there is a newer one, since validating
        may read problem sets. (Not until the folder's time changes: some kernels set it only every
        millisecond or more, so two versions can share one time, and the second was never seen.)"""
        at = files[-1][0] if files else 0
        have = self._current
        if have is None or have[0] != at:
            errs: list = []
            have = (at, self._read_current(files, errs))
            if errors is not None:
                errors.extend(errs)
            self._current = None if errs else have
        return copy.deepcopy(have[1])

    def _read_current(self, files: list, errors: list) -> dict:
        for n, f in reversed(files):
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
        for k in range(tries):
            files = self.version_files()             # (one look: the version this is built on is the newest of them)
            base_n = files[-1][0] if files else 0
            new = op(self._newest(files))
            if self._publish(new, base_n, via, change):
                return self.load(base_n + 1)
            time.sleep(random.uniform(0, min(.25, .005 * 2 ** k)))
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
    """Selector matching over a pool's Work, with per-problem facts cached: `mask` for whole problems at
    once, `matches` for one solve."""

    def __init__(self, work):
        self.work = work
        self._sizes: dict = {}
        self._sets: dict = {}
        self._eff: dict = {}
        self._solvesets: dict = {}
        self._problems: dict = {}            # (a selector's part, problem) -> does it match
        self._placed: dict = {}              # a selector -> {slot: its listed solves there}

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

    def placed(self, key, sids) -> dict:
        """Solve ids as {slot: configurations}; those the pool does not have are left out."""
        hit = self._placed.get(key)
        if hit is None:
            at: dict = {}
            for sid in sids:
                p = self.work.place(sid)
                if p is not None:
                    at.setdefault(p[0], []).append(p[1])
            hit = self._placed[key] = {slot: bits.pack(ns) for slot, ns in at.items()}
        return hit

    def _problem_ok(self, pr: dict, sha: str) -> bool:
        key = (json.dumps(pr, sort_keys=True), sha)
        ok = self._problems.get(key)
        if ok is None:
            rec = self.work.problems[sha]
            ok = not ("names" in pr and not (rec["names"] & set(_as_list(pr["names"]))))
            ok = ok and not ("set" in pr and sha not in self.set_hashes(pr["set"]))
            if ok and {"min_vars", "max_vars", "min_cons", "max_cons"} & set(pr):
                nv, nc = self.size(sha)
                for k, val, lo in (("min_vars", nv, True), ("max_vars", nv, False), ("min_cons", nc, True), ("max_cons", nc, False)):
                    if k in pr and (val is None or (val < pr[k] if lo else val > pr[k])):
                        ok = False
            self._problems[key] = ok
        return ok

    def _configs(self, co: dict) -> int:
        """The configurations a selector's `configs` matches."""
        def test(cid, c):
            return not (("ids" in co and cid not in _as_list(co["ids"]))
                        or ("labels" in co and c["label"] not in _as_list(co["labels"]))
                        or ("preset" in co and c.get("preset_match") not in _as_list(co["preset"]))
                        or any(self.effective(cid).get(k) not in [str(w) for w in _as_list(want)] for k, want in (co.get("where") or {}).items()))
        return self.work.configs.matching(json.dumps(co, sort_keys=True), test)

    def mask(self, sel: dict, slot) -> int:
        """The configurations whose solve in this slot a selector matches (-1: all of them)."""
        pr, se, co = sel.get("problems"), sel.get("settings"), sel.get("configs")
        if pr and not self._problem_ok(pr, slot.sha):
            return 0
        if se:
            st = self.work.settings[slot.skey]
            for k in ("uno", "threads"):
                if k in se and str(st[k]) not in [str(x) for x in _as_list(se[k])]:
                    return 0
            if "time_limit" in se and float(st["time_limit"]) not in [float(x) for x in _as_list(se["time_limit"])]:
                return 0
            if "repeat" in se and slot.repeat not in [int(x) for x in _as_list(se["repeat"])]:
                return 0
        m = self._configs(co) if co else -1
        if "tags" in sel:
            want, named = set(_as_list(sel["tags"])), 0
            for no, mask in slot.named:
                if self.work.requests[no].tags & want:
                    named |= mask.value
            m &= named
        if "rounds" in sel:
            want, asked = set(_as_list(sel["rounds"])), 0
            for r in slot.rounds:
                if r.name in want:
                    asked |= r.asked.value
            m &= asked
        if "solves" in sel and m:
            m &= self.placed(("solves", id(sel)), self.solve_set(sel)).get(slot, 0)
        return m

    def matches(self, sel: dict, sid: str) -> bool:
        get = getattr(self.work, "solve", None)
        s = get(sid) if get else self.work.solves[sid]
        if s is None:
            raise KeyError(sid)
        if "solves" in sel and sid not in self.solve_set(sel):
            return False
        if "tags" in sel and not (s["tags"] & set(_as_list(sel["tags"]))):
            return False
        if "rounds" in sel and not set(s["rounds"]) & set(_as_list(sel["rounds"])):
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


class _Place:
    """Where a slot's solves stand in an order: by hand, in which tier, held back."""

    __slots__ = ("first", "parked", "held", "tiers", "plain")

    def __init__(self, first: int, parked: int, held: int, tiers: list):
        self.first, self.parked, self.held, self.tiers = first, parked, held, tiers
        self.plain = not first and not parked and not any(tiers[:-1])      # all in the base order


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
        self._clear()

    def _clear(self) -> None:
        self._at = (self.work.epoch, len(self.work.requests))
        self._places: dict = {}              # slot -> _Place
        self._slots = None
        self._counts = (None, None)
        self.matcher._placed = {}

    def _fresh(self) -> None:
        if self._at != (self.work.epoch, len(self.work.requests)):
            self._clear()

    def place(self, slot) -> _Place:
        pl = self._places.get(slot)
        if pl is None:
            m, full = self.matcher, slot.all.value
            first = m.placed("first", self.first_pos).get(slot, 0)
            held = m.placed("held", self.held).get(slot, 0)
            ruled = staged = 0
            for x in self.park:
                got = m.mask(x, slot)
                ruled |= got
                if is_stage_rule(x):
                    staged |= got
            free = ~m.placed("released", self.released).get(slot, 0)
            parked, held = full & (held | (ruled & free)), held | (staged & free)
            left, tiers = full & ~first, []
            for t in self.tiers:
                got = left & m.mask(t, slot)
                tiers.append(got)
                left &= ~got
            pl = self._places[slot] = _Place(first, parked, held & parked, [*tiers, left])
        return pl

    def slots(self) -> list:
        """The slots in base order."""
        self._fresh()
        if self._slots is None:
            rank: dict = {}
            for s in self.work.slots.values():
                if s.sha not in rank:
                    rank[s.sha] = stable_rank(self.seed, "problem", s.sha)
            self._slots = sorted(self.work.slots.values(), key=lambda s: (rank[s.sha], s.sha, s.repeat, s.skey))
        return self._slots

    # ---- walking the order ----
    def _walk(self, parked: bool, ok=None, skip=None):
        """(tier, slot, configuration) of the solves with something left to run, in order: those held
        back (parked) or those that are not. ok(slot): leave a slot out; skip(slot): these of its solves."""
        self._fresh()
        for sid in self.first_pos:
            p = self.work.place(sid)
            if p is not None and (ok is None or ok(p[0])) and any(not r.is_done(p[1]) for r in p[0].rounds_of(p[1])) \
                    and bool(self.place(p[0]).parked >> p[1] & 1) == parked:
                yield 0, p[0], p[1]
        for t in range(len(self.tiers) + 1):
            for slot in self.slots():
                pend = slot.pend()
                if not pend:
                    continue
                pl = self.place(slot)
                if pl.plain and (parked or t < len(self.tiers)):
                    continue
                x = pend & pl.tiers[t]
                x = x & pl.parked if parked else x & ~pl.parked
                if x and skip is not None:
                    x &= ~skip(slot)
                if x and (ok is None or ok(slot)):
                    for n in bits.ones(x):
                        yield t + 1, slot, n

    def run(self, ok=None, skip=None):
        """(tier, attempt, slot, configuration) of what a runner is to run, best first."""
        for tier, slot, n in self._walk(False, ok, skip):
            for r in sorted(slot.rounds_of(n), key=lambda r: r.name) if len(slot.rounds) > 1 else slot.rounds:
                if not r.is_done(n):
                    yield tier, f"{self.work.sid(slot, n)}@{r.name}", slot, n

    def left_in(self, tier: int, enough: int, ok=None) -> int:
        """How many solves of a tier (as run() numbers them) are to run; counting stops at `enough`."""
        self._fresh()
        if tier == 0:
            return min(enough, len(self.first_pos))
        n = 0
        for slot in self.slots():
            x = slot.pend()
            if x and (ok is None or ok(slot)):
                pl = self.place(slot)
                n += bits.count(x & pl.tiers[tier - 1] & ~pl.parked)
                if n >= enough:
                    break
        return n

    def queue(self):
        """The Queue's solves, in order (ids)."""
        for _, slot, n in self._walk(False):
            yield self.work.sid(slot, n)

    def stage(self):
        """The solves held back."""
        for _, slot, n in self._walk(True):
            yield self.work.sid(slot, n)

    # ---- pages of it ----
    def _solves(self, parked: bool):
        """(tier, slot, its solves waiting there, as bits) in order, but for the hand-placed ones."""
        for t in range(len(self.tiers) + 1):
            for slot in self.slots():
                x = slot.pend()
                if x:
                    pl = self.place(slot)
                    x &= pl.tiers[t]
                    x = x & pl.parked if parked else x & ~pl.parked
                    if x:
                        yield t + 1, slot, x

    def _by_hand(self, parked: bool):
        for sid in self.first_pos:
            p = self.work.place(sid)
            if p is not None and any(not r.is_done(p[1]) for r in p[0].rounds_of(p[1])) and bool(self.place(p[0]).parked >> p[1] & 1) == parked:
                yield p

    def total(self, parked: bool, only=None) -> int:
        """How many solves the Queue has (or Stage: parked). only(slot): count these configurations."""
        self._fresh()
        n = 0
        for slot in self.slots():
            x = slot.pend()
            if x:
                pl = self.place(slot)
                x = x & pl.parked if parked else x & ~pl.parked
                n += bits.count(x if only is None else x & only(slot))
        return n

    def page(self, parked: bool, offset: int, n: int, only=None, skip: dict | None = None) -> list:
        """n solves of the Queue (or of Stage: parked) from the offset-th on, in order, as (slot,
        configuration). only(slot): just these configurations; skip: slot -> those to leave out."""
        self._fresh()
        out: list = []
        for slot, k in self._by_hand(parked):
            if (only is None or only(slot) >> k & 1) and not (skip and skip.get(slot, 0) >> k & 1):
                if offset:
                    offset -= 1
                elif len(out) < n:
                    out.append((slot, k))
        for _, slot, x in self._solves(parked):
            if len(out) >= n:
                break
            x = x if only is None else x & only(slot)
            x = x & ~skip[slot] if skip and slot in skip else x
            c = bits.count(x)
            if offset >= c:
                offset -= c
                continue
            if offset:
                k = bits.nth(x, offset)
                x, offset = x >> k << k, 0
            for k in bits.ones(x):
                out.append((slot, k))
                if len(out) >= n:
                    break
        return out

    def words(self, text: str):
        """What a search for these words matches: slot -> configurations (each word must be in a solve's
        problem, configuration or tags, or be its id); None for no words."""
        ws = [w for w in text.lower().split() if w]
        if not ws:
            return None
        ids = {w: self.work.place(w) for w in ws}

        def only(slot) -> int:
            m = -1
            for w in ws:
                if w in self.work.problems[slot.sha]["name"].lower():
                    continue
                got = self.work.configs.labelled(w)
                for no, mask in slot.named:
                    if any(w in t.lower() for t in self.work.requests[no].tags):
                        got |= mask.value
                if ids[w] is not None and ids[w][0] is slot:
                    got |= 1 << ids[w][1]
                m &= got
            return m
        memo: dict = {}

        def kept(slot) -> int:
            if slot not in memo:
                memo[slot] = only(slot)
            return memo[slot]
        return kept

    def counts(self) -> dict:
        """Attempts left to run: pending (not held back) and by tier, parked (held back), and those of
        them held in Stage by hand."""
        self._fresh()
        if self._counts[0] != self.work.version:
            tiers, parked, held = [0] * (len(self.tiers) + 2), 0, 0
            for slot in self.slots():
                pl = self.place(slot)
                for r in slot.rounds:
                    left = r.asked.count - r.n_done
                    if not left:
                        continue
                    if pl.plain:
                        tiers[-1] += left
                        continue
                    x = r.pend()
                    if pl.parked:
                        k = bits.count(x & pl.parked)
                        parked, held, x = parked + k, held + bits.count(x & pl.held), x & ~pl.parked
                    tiers[0] += bits.count(x & pl.first)
                    for i, t in enumerate(pl.tiers):
                        tiers[i + 1] += bits.count(x & t)
            by: dict = {}
            for i, n in enumerate(tiers):
                if n:
                    by[self._tier_name(i)] = by.get(self._tier_name(i), 0) + n
            self._counts = (self.work.version, {"pending": sum(tiers), "parked": parked, "held": held, "by_tier": by})
        return self._counts[1]

    # ---- one solve ----
    def _one(self, sid: str):
        self._fresh()
        p = self.work.place(sid)
        if p is None:
            raise KeyError(sid)
        return self.place(p[0]), p[1]

    def parked(self, sid: str) -> bool:
        """Held in Stage, or (not released from Stage and) matched by a park rule."""
        pl, n = self._one(sid)
        return bool(pl.parked >> n & 1)

    def parked_by(self, sid: str) -> str | None:
        """Why a solve is held back: "held" (Stage), "rule: <name or selector>", or None."""
        if sid in self.held:
            return "held"
        pl, n = self._one(sid)
        if not pl.parked >> n & 1:
            return None
        if pl.held >> n & 1:
            return "held"
        slot = self.work.place(sid)[0]
        for x in self.park:
            if self.matcher.mask(x, slot) >> n & 1:
                return "rule: " + (x.get("name") or json.dumps(x, sort_keys=True))
        return None

    def tier(self, sid: str) -> int | None:
        if sid in self.first_pos:
            return 0
        pl, n = self._one(sid)
        return next(i + 1 for i, t in enumerate(pl.tiers) if t >> n & 1)

    def key(self, attempt: str) -> tuple:
        sid, _, rnd = attempt.partition("@")
        if sid in self.first_pos:
            return (0, self.first_pos[sid], "", 0, "", 0, rnd)
        slot, n = self.work.place(sid)
        return (self.tier(sid), stable_rank(self.seed, "problem", slot.sha), slot.sha, slot.repeat, slot.skey, n, rnd)

    def _tier_name(self, t: int) -> str:
        if t == 0:
            return "first"
        if t <= len(self.tiers):
            return self.tiers[t - 1].get("name") or f"tier {t}"
        return "base order"

    def tier_name(self, attempt: str) -> str:
        return self._tier_name(self.tier(attempt.partition("@")[0]))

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
