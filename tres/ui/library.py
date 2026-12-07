"""What the Build tab chooses from (plans/frontend.md, "Build"): the problem library and the space of
UNO configurations, read from this checkout. Stdlib only.

- Problem sets: problems/sets/*.json. Problems carry what is known of them: size (CUTE's
  problems/CUTE/summary.csv, else the .nl header), CUTE classification, best known objective,
  UNO's benchmark subset, and whether the file is here (the set may name files this machine does
  not have; adding them needs the file, checked by content when work is added).
- The configuration space: the six ingredients and their values (tres/core/uno_search_space.json),
  every UNO option and whether Build may vary it, the deferred combinations (refused by the runners
  unless asked), and how a Build "configuration spec" (rows of option values, every combination of
  them; a list) expands to option sets. Build runs no presets: a preset is rebuilt from the options
  it sets (`preset_options`).
"""
from __future__ import annotations

import collections
import csv
import itertools
import json
import math
import os
import re
from pathlib import Path

from tres.core.problem_sets import nl_size
from tres.core.search_space import (deferred_relation, ingredients, load_catalog, load_search_space,
                                    preset_ingredients, validate_config)
from tres.core.utils import REPO_ROOT

SETS_DIR = REPO_ROOT / "problems" / "sets"
CUTE_SUMMARY = REPO_ROOT / "problems" / "CUTE" / "summary.csv"
DEFAULTS_FILE = Path(__file__).with_name("build_defaults.json")
NAME_RE = re.compile(r"[A-Za-z0-9_.-]{1,80}")


class LibraryError(ValueError):
    """A Build request this library refuses, with a message for the user."""


def defaults() -> dict:
    """The default Build selection (tracked: tres/ui/build_defaults.json)."""
    return json.loads(DEFAULTS_FILE.read_text())


# --------------------------------------------------------------------------- #
# problems
# --------------------------------------------------------------------------- #
_CUTE: dict | None = None
_SIZES: dict = {}


def _cute() -> dict:
    """name -> the CUTE summary row's useful fields (read once)."""
    global _CUTE
    if _CUTE is None:
        _CUTE = {}
        try:
            with open(CUTE_SUMMARY, newline="") as fh:
                for r in csv.DictReader(fh):
                    _CUTE[r["name"]] = {
                        "n": int(r["N"]) if r.get("N", "").strip().isdigit() else None,
                        "m": int(r["M"]) if r.get("M", "").strip().isdigit() else None,
                        "class": r.get("classification") or None,
                        "fbest": r.get("Fbest") or None,
                        "uno_subset": r.get("in_uno_429_subset") == "True"}
        except OSError:
            pass
    return _CUTE


def set_path(rel: str) -> Path:
    """A problem set's file, which must be one of problems/sets/*.json."""
    p = (REPO_ROOT / str(rel)).resolve()
    if p.parent != SETS_DIR.resolve() or p.suffix != ".json" or not p.is_file():
        raise LibraryError("a problem set must be one of problems/sets/*.json")
    return p


def _entries(p: Path) -> list[Path]:
    """The set's problem files (resolved the way tres.core.problem_sets does; not checked)."""
    data = json.loads(p.read_text())
    base = None
    if isinstance(data, dict):
        base, entries = data.get("base_dir"), data.get("problems") or []
    else:
        entries = data
    out = []
    for e in entries:
        e = str(e)
        if e.endswith(".nl"):
            q = Path(e)
        elif base:
            q = Path(base) / f"{e}.nl"
        else:
            continue
        out.append(q if q.is_absolute() else REPO_ROOT / q)
    return out


def problem_sets() -> list[dict]:
    out = []
    for p in sorted(SETS_DIR.glob("*.json")):
        try:
            data = json.loads(p.read_text())
            files = _entries(p)
        except (OSError, ValueError):
            continue
        out.append({"path": str(p.relative_to(REPO_ROOT)), "name": (data.get("name") if isinstance(data, dict) else None) or p.stem,
                    "description": data.get("description", "") if isinstance(data, dict) else "",
                    "problems": len(files), "here": sum(1 for f in files if f.is_file())})
    return out


def _size(f: Path) -> tuple:
    try:
        st = f.stat()
    except OSError:
        return (None, None)
    key = (str(f), st.st_size, st.st_mtime_ns)
    if key not in _SIZES:
        _SIZES[key] = nl_size(f)
    return _SIZES[key]


def repo_rel(f: Path) -> str:
    """A problem file as sets and Build requests name it: relative to the checkout."""
    try:
        return str(Path(f).relative_to(REPO_ROOT))
    except ValueError:
        return str(f)


def problems(set_rel: str) -> list[dict]:
    """The problems of one set, with what is known of each."""
    out = []
    cute = _cute()
    for f in _entries(set_path(set_rel)):
        name = f.stem
        info = cute.get(name)
        here = f.is_file()
        n, m = (info["n"], info["m"]) if info and info["n"] is not None else (_size(f) if here else (None, None))
        rel = repo_rel(f)
        out.append({"name": name, "path": rel, "here": here, "n": n, "m": m,
                    "class": info["class"] if info else None, "fbest": info["fbest"] if info else None,
                    "uno_subset": bool(info and info["uno_subset"]), "constrained": None if m is None else m > 0})
    return out


def problem_files(paths: list) -> list[Path]:
    """Problem paths a client chose (repo-relative, under problems/, .nl): checked, not required to exist."""
    if not isinstance(paths, list) or not paths:
        raise LibraryError("choose at least one problem")
    root = REPO_ROOT / "problems"
    out = []
    for x in paths:                       # by name, not resolved: problems/ may hold links
        p = Path(os.path.normpath(REPO_ROOT / str(x)))
        if root not in p.parents or p.suffix != ".nl":
            raise LibraryError(f"a problem must be an .nl file under problems/: {x}")
        out.append(p)
    return out


# --------------------------------------------------------------------------- #
# configurations
# --------------------------------------------------------------------------- #
MAX_RANGE_POINTS = 100
NOT_VARIED = {"output": "an output option: it changes what UNO prints, which the runner reads",
              "input": "an input option (a file of options)",
              "interface_only": "the preset: Build varies options, not presets (a preset's own options can be rows)",
              "dead_in_build": "has no effect in this UNO build", "single_value": "has a single value"}
NO_PRESETS = ("Build runs no presets: give the options a preset sets as rows instead (the configuration space lists "
              "them under preset_options)")
_NUM_RE = re.compile(r"^[+-]?(\d+\.?\d*|\.\d+)([eE][+-]?\d+)?$|^[+-]?inf$", re.IGNORECASE)


def presets() -> dict:
    """preset name -> the ingredients it sets (from the catalogue's preset bundles)."""
    return {k: v for k, v in preset_ingredients().items() if v}


def preset_options(version: str | None = None) -> dict:
    """preset name -> every option it sets that Build may vary, as Build writes the values: rows
    of one value each (or a list item) rebuild that preset's configuration without `preset`. The
    options it sets that Build may not vary are left out (on UNO 2.9.3, ipopt's barrier_function,
    which has a single value anyway)."""
    from tres.core.activity import Activity
    cat = load_catalog()
    version = version or cat.get("uno_version")
    out = {}
    for name, sets in sorted(Activity(cat, version).preset_sets.items()):
        row = {}
        for k, v in sets.items():
            m = _meta(k)
            if m is not None and settable(k, m, version)[0]:
                row[k] = canon_value(k, m, v)
        out[name] = row
    return out


def canon_number(x: float) -> str:
    """A number as configurations carry it: Python's shortest repr, without a trailing ".0"
    (1e-08, 0.0001, 10000000000); the page writes the same (tresBuild.canonNumber)."""
    if x == 0:
        return "0"
    if math.isinf(x):
        return "inf" if x > 0 else "-inf"
    r = repr(float(x))
    return r[:-2] if r.endswith(".0") else r


def canon_value(name: str, meta: dict, v, notes: list | None = None) -> str:
    """One value of an option, checked and written the one way configurations carry it."""
    kind = meta.get("kind")
    if kind in ("double", "integer"):
        if isinstance(v, bool):
            raise LibraryError(f"{name}: {v!r} is not a number")
        if isinstance(v, (int, float)):
            x = float(v)
        else:
            t = str(v).strip()
            if not _NUM_RE.fullmatch(t):
                raise LibraryError(f"{name}: {v!r} is not a number")
            x = float(t)
        if math.isnan(x):
            raise LibraryError(f"{name}: not a number")
        if kind == "integer":
            if math.isinf(x):
                raise LibraryError(f"{name}: an integer, not {v!r}")
            i = math.floor(x + 0.5)
            if i != x and notes is not None:
                notes.append(f"{name}: {v} rounded to {i} (an integer option)")
            return str(i)
        return canon_number(x)
    if isinstance(v, bool):
        t = "true" if v else "false"
    elif isinstance(v, (int, float)) and float(v).is_integer():
        t = str(int(v))
    else:
        t = str(v).strip()
    vals = meta.get("values")
    if vals is not None and t not in vals:
        raise LibraryError(f"{name}: unknown value(s) [{t!r}]; one of {vals}")
    return t


def range_points(name: str, meta: dict, spec: dict, notes: list | None = None) -> list[str]:
    """N evenly spaced points from lo to hi (ends exact), linear or log; integers rounded and
    deduplicated. Each point rounded to 12 significant digits, as the page does."""
    kind = meta.get("kind")
    if kind not in ("double", "integer"):
        raise LibraryError(f"{name}: a range is for numeric options")
    rng = spec.get("range")
    if not isinstance(rng, list) or len(rng) != 2:
        raise LibraryError(f"{name}: a range is [lo, hi]")
    lo, hi = (float(canon_value(name, {"kind": "double"}, x)) for x in rng)
    try:
        n = int(spec.get("n", 2))
    except (TypeError, ValueError):
        raise LibraryError(f"{name}: n is a whole number of points")
    scale = spec.get("scale", "linear")
    if not 1 <= n <= MAX_RANGE_POINTS:
        raise LibraryError(f"{name}: 1 to {MAX_RANGE_POINTS} points, not {n}")
    if lo > hi:
        raise LibraryError(f"{name}: the range starts above its end ({lo:g} > {hi:g})")
    if scale not in ("linear", "log"):
        raise LibraryError(f"{name}: scale is linear or log")
    if scale == "log" and (lo <= 0 or hi <= 0):
        raise LibraryError(f"{name}: a log range needs both ends > 0")
    if math.isinf(lo) or math.isinf(hi):
        raise LibraryError(f"{name}: a range needs finite ends")
    if n == 1:
        pts = [lo]
    elif scale == "log":
        a, b = math.log10(lo), math.log10(hi)
        pts = [lo] + [float(f"{10 ** (a + (b - a) * i / (n - 1)):.12g}") for i in range(1, n - 1)] + [hi]
    else:
        pts = [lo] + [float(f"{lo + (hi - lo) * i / (n - 1):.12g}") for i in range(1, n - 1)] + [hi]
    out = list(dict.fromkeys(canon_value(name, meta, x) for x in pts))
    if len(out) < n and notes is not None:
        notes.append(f"{name}: {n} points give {len(out)} distinct integers")
    return out


def settable(name: str, meta: dict, version: str | None) -> tuple[bool, str | None]:
    """Whether Build may vary an option, and why not."""
    if name == "time_limit":
        return False, "the time limit is set in Settings"
    if meta.get("kind") == "string":
        return False, "free text (a path), not varied"
    why = NOT_VARIED.get(meta.get("role"))
    if why:
        return False, why
    if version and meta.get("availability") and version not in meta["availability"]:
        return False, f"not in UNO {version}"
    return True, None


def _meta(name: str) -> dict | None:
    """An option's catalogue entry; an ingredient's values from the search space (its order)."""
    m = load_catalog()["options"].get(name)
    if name in ingredients():
        return {**(m or {}), "kind": "ingredient", "values": list(load_search_space()[name])}
    return m


def option_rows(version: str | None) -> dict:
    """Every option, for Build's left column: kind, values, default, group, role, settable, why."""
    out = {}
    for name in load_catalog()["options"]:
        m = _meta(name)
        ok, why = settable(name, m, version)
        out[name] = {"kind": m.get("kind"), "values": m.get("values"), "default": m.get("default"),
                     "group": m.get("group"), "role": m.get("role"), "settable": ok, "why": why}
    return out


def space() -> dict:
    """The six ingredients and their values, the presets (the ingredients each sets) and their options
    (to rebuild one: Build runs no presets), the deferred rule, every option (for Build's left
    column) and the limits; and counts."""
    sp = load_search_space()
    cat = load_catalog()
    deferred = [{"id": r["id"], "when": r.get("when"), "reason": r.get("reason")}
                for r in cat.get("relations", []) if r.get("kind") == "deferred"]
    total = 1
    for k in ingredients():
        total *= len(sp[k])
    runnable = sum(1 for c in expand_matrix({}) if not deferred_relation(c))
    return {"uno_version": cat.get("uno_version"), "ingredients": {k: list(sp[k]) for k in ingredients()},
            "presets": presets(), "preset_options": preset_options(cat.get("uno_version")), "deferred": deferred, "combinations": total, "runnable": runnable,
            "options": option_rows(cat.get("uno_version")),
            "limits": {"range_points": MAX_RANGE_POINTS}}


def expand_matrix(matrix: dict) -> list[dict]:
    """Every combination of the chosen values (an ingredient left out, or given as "all", takes
    every value)."""
    sp = load_search_space()
    axes = []
    for k in ingredients():
        vals = matrix.get(k, "all") if isinstance(matrix, dict) else "all"
        if vals == "all" or vals is None:
            vals = sp[k]
        if not isinstance(vals, list) or not vals:
            raise LibraryError(f"{k}: choose at least one value")
        bad = [v for v in vals if v not in sp[k]]
        if bad:
            raise LibraryError(f"{k}: unknown value(s) {bad}; one of {sp[k]}")
        axes.append([(k, v) for v in vals])
    return [dict(c) for c in itertools.product(*axes)]


def parse_fixed(fixed) -> dict:
    """Fixed options: {"key": "value"} or text, one key=value per line."""
    if isinstance(fixed, dict):
        return {str(k): str(v) for k, v in fixed.items()}
    out = {}
    for line in str(fixed or "").splitlines():
        line = line.split("#", 1)[0].strip()
        if not line:
            continue
        if "=" not in line:
            raise LibraryError(f"a fixed option is key=value, not {line!r}")
        k, v = (x.strip() for x in line.split("=", 1))
        out[k] = v
    return out


def _value_spec(v) -> dict:
    if isinstance(v, dict) and ("values" in v or "range" in v):
        return dict(v)
    if v == "all":
        return {"values": "all"}
    if isinstance(v, list):
        return {"values": list(v)}
    return {"values": [v]}


def normalize_configs(spec) -> dict:
    """A configuration spec in its current shape: {options: {name: {"values": [..] | "all"} |
    {"range": [lo, hi], "n": k, "scale": "linear" | "log"}}, list, include_deferred, inactive:
    {name: "merge"}}: every combination of the rows' values, then the list's items. The older shapes
    still work: "all", a list of option objects, {matrix, fixed, ...} (saved selections, the agent,
    older pages; `matrix: null` = no rows, the fixed options going into the list's items). Build runs
    no presets: a spec naming any is refused (the page drops them from older saved selections)."""
    out = {"options": {}, "list": [], "include_deferred": False, "inactive": {}}
    if spec == "all" or spec is None:
        out["options"] = {k: {"values": "all"} for k in ingredients()}
        return out
    if isinstance(spec, list):
        out["list"] = spec
        return out
    if not isinstance(spec, dict):
        raise LibraryError('configurations: "all", a list of option objects, or {options, list}')
    legacy = "matrix" in spec or "fixed" in spec
    if legacy and "options" in spec:
        raise LibraryError("configurations: give options, or the older matrix and fixed, not both")
    if spec.get("presets"):
        raise LibraryError(NO_PRESETS)
    if spec.get("product") is False:
        raise LibraryError("product: Build always combines the rows; give single configurations in list")
    out["list"] = list(spec.get("list") or [])
    out["include_deferred"] = bool(spec.get("include_deferred"))
    inactive = spec.get("inactive") or {}
    if not isinstance(inactive, dict) or any(v not in ("keep", "merge") for v in inactive.values()):
        raise LibraryError('inactive: {option: "keep" | "merge"}')
    out["inactive"] = {k: v for k, v in inactive.items() if v == "merge"}
    if legacy:
        m = spec.get("matrix")
        if m is not None:
            for k in ingredients():
                vals = m.get(k, "all") if isinstance(m, dict) else "all"
                out["options"][k] = {"values": "all" if vals is None else vals}
        fixed = parse_fixed(spec.get("fixed"))
        if fixed and out["list"]:
            out["list"] = [{**c, **fixed} if isinstance(c, dict) else c for c in out["list"]]
        if m is not None:                                  # (no matrix: the fixed options went with the presets)
            for k, v in fixed.items():
                out["options"][k] = {"values": [v]}
        return out
    opts = spec.get("options") or {}
    if not isinstance(opts, dict):
        raise LibraryError("options: {option: values or a range}")
    out["options"] = {str(k): _value_spec(v) for k, v in opts.items()}
    return out


def row_values(name: str, meta: dict, vs: dict, notes: list) -> list[str]:
    """A row's values, checked and canonical (in the order given; duplicates dropped)."""
    if "range" in vs:
        return range_points(name, meta, vs, notes)
    vals = vs.get("values")
    if vals == "all" or vals is None:
        if not meta.get("values"):
            raise LibraryError(f"{name}: give its values (a list or a range)")
        return list(meta["values"])
    if not isinstance(vals, list) or not vals:
        raise LibraryError(f"{name}: choose at least one value")
    return list(dict.fromkeys(canon_value(name, meta, v, notes) for v in vals))


def _axes(s: dict, version, notes: list) -> list:
    """A normalized spec's rows: [(option, its values)]."""
    axes = []
    for name, vs in s["options"].items():
        meta = _meta(name)
        if meta is None:
            raise LibraryError(f"unknown UNO option {name!r}")
        ok, why = settable(name, meta, version)
        if not ok:
            raise LibraryError(f"{name}: not varied by Build ({why})")
        axes.append((name, row_values(name, meta, vs, notes)))
    return axes


def count_configs(spec, uno_version: str | None = None) -> int:
    """At most how many configurations a spec gives (duplicates and deferred ones included), from
    its rows: nothing is expanded."""
    s = normalize_configs(spec)
    axes = _axes(s, uno_version or load_catalog().get("uno_version"), [])
    return (math.prod(len(v) for _, v in axes) if axes else 0) + len(s["list"])


def _combinations(s: dict, axes: list):
    """Every configuration of a normalized spec, one by one: its rows multiplied, then its list."""
    listed = []
    for c in s["list"]:
        if not isinstance(c, dict) or not c:
            raise LibraryError("each configuration in the list is an object of options")
        if "preset" in c:
            raise LibraryError(NO_PRESETS)
        listed.append({str(k): v for k, v in c.items()})
    if not axes and not listed:
        raise LibraryError("choose at least one configuration (option values or a list)")
    names = [n for n, _ in axes]
    product = (dict(zip(names, combo)) for combo in itertools.product(*(v for _, v in axes))) if axes else ()
    return itertools.chain(product, listed)


def stream_configs(spec, uno_version: str | None = None):
    """The configurations expand_configs gives, one by one (some twice: whoever writes them drops
    duplicates), for a spec that gives very many."""
    from tres.core.activity import Activity
    s = normalize_configs(spec)
    cat = load_catalog()
    version = uno_version or cat.get("uno_version")
    axes = _axes(s, version, [])
    act = Activity(cat, version)
    rows = [n for n, _ in axes]
    cons = [c for c in act.constraints if c.options & set(rows) and c.enforced]
    merge = [n for n in rows if s["inactive"].get(n) == "merge"]
    kept: set = set()                                # groups of which one configuration was kept
    for c in _combinations(s, axes):
        if not s["include_deferred"] and deferred_relation(c):
            continue
        if uno_version and validate_config(c, uno_version):
            continue
        if any(act.check(k, c) == (False, True) for k in cons):
            continue
        drop = False
        for name in merge:
            if name in c and act.status(name, c)[0] is False:
                if act.self_ref(name):
                    key = hash(json.dumps({**c, name: "*"}, sort_keys=True, default=str))
                    if key in kept:
                        drop = True
                        break
                    kept.add(key)
                else:
                    c = {k: v for k, v in c.items() if k != name}
        if not drop:
            yield c


def expand_configs(spec, uno_version: str | None = None) -> dict:
    """A Build configuration spec -> the option sets to request, and what was left out.

    The rows (spec "options") multiply into every combination; the list's items are taken as given
    (no `preset` in them: Build runs no presets). Then: duplicates dropped, deferred combinations set aside (unless include_deferred),
    each configuration checked (options, values, UNO's enforced constraints), and the options UNO
    would ignore found (tres/core/activity.py): kept, or merged where the spec says so. Returns
    {"configs", "deferred", "errors", "warnings", "inactive": [...], "counts"}."""
    from tres.core.activity import Activity
    s = normalize_configs(spec)
    cat = load_catalog()
    version = uno_version or cat.get("uno_version")
    notes: list = []
    axes = _axes(s, version, notes)
    out = _combinations(s, axes)
    act = Activity(cat, version)
    rows = [n for n, _ in axes]
    cons = [c for c in act.constraints if c.options & set(rows)]
    seen, configs, deferred, errors, warnings = set(), [], [], [], list(notes)
    broken: dict = {}
    for c in out:
        key = json.dumps(c, sort_keys=True, default=str)
        if key in seen:
            continue
        seen.add(key)
        if deferred_relation(c) and not s["include_deferred"]:
            deferred.append(c)
            continue
        errs = validate_config(c, uno_version) if uno_version else []
        if errs:
            errors += errs[:3]
            continue
        refused = False
        for k in cons:
            holds, applies = act.check(k, c)
            if holds is False:
                vals = ", ".join(f"{o}={c[o]}" for o in sorted(k.options) if o in c)
                hard = k.enforced and applies is True
                b = broken.setdefault((k.id, vals, hard), [k, 0])
                b[1] += 1
                refused = refused or hard
        if refused:
            continue
        configs.append(c)
    for (kid, vals, hard), (k, n) in broken.items():
        msg = f"{vals}: breaks {'UNO' if k.enforced else 'the catalogue'}'s rule “{k.text}” in {n} configuration(s)"
        (errors if hard else warnings).append(msg + (": refused" if hard else ""))
    inactive, merged = _inactive(configs, rows, s["inactive"], act)
    if merged:
        configs = merged["configs"]
    return {"configs": configs, "deferred": deferred, "errors": errors[:20], "warnings": warnings[:20], "inactive": inactive,
            "counts": {"asked": len(seen), "configs": len(configs), "deferred": len(deferred),
                       "merged": merged["n"] if merged else 0, "refused": sum(n for (_, _, h), (_, n) in broken.items() if h)}}


def _inactive(configs: list, rows: list, merges: dict, act) -> tuple[list, dict | None]:
    """Per row option: the configurations where UNO ignores it, how many of those are duplicates
    in effect; with "merge", the option dropped there (or, when its own value decides its effect,
    one configuration kept per group) and the duplicates removed."""
    from tres.core.build_option_docs import render
    entries = []
    for name in rows:
        affected, unknown, reasons = [], 0, collections.Counter()
        for i, c in enumerate(configs):
            if name not in c:
                continue
            st, why = act.status(name, c)
            if st is False:
                affected.append(i)
                reasons[why] += 1
            elif st is None:
                unknown += 1
        if not affected:
            continue
        keys = {json.dumps({**configs[i], name: "*"}, sort_keys=True, default=str) for i in affected}
        meta = act.options.get(name) or {}
        reason = reasons.most_common(1)[0][0]
        expr = meta.get("active_when") if reason == "not read" else meta.get("effective_when")
        entries.append({"option": name, "reason": reason, "when": render(expr) if expr is not None else "",
                        "configs": len(affected), "of": len(configs), "duplicates": len(affected) - len(keys),
                        "unknown": unknown, "decision": merges.get(name, "keep"), "merged": 0})
    todo = [e for e in entries if e["decision"] == "merge"]
    if not todo:
        return entries, None
    before = len(configs)
    for e in todo:
        name, kept, seen = e["option"], [], set()
        for c in configs:
            if name in c and act.status(name, c)[0] is False:
                if act.self_ref(name):
                    key = json.dumps({**c, name: "*"}, sort_keys=True, default=str)
                    if key in seen:
                        continue
                    seen.add(key)
                    kept.append(c)
                    continue
                c = {k: v for k, v in c.items() if k != name}
            key = json.dumps(c, sort_keys=True, default=str)
            if key in seen:
                continue
            seen.add(key)
            kept.append(c)
        e["merged"] = len(configs) - len(kept)
        configs = kept
    return entries, {"configs": configs, "n": before - len(configs)}


# --------------------------------------------------------------------------- #
# what a Build request names
# --------------------------------------------------------------------------- #
FILTER_KEYS = {"search", "n_min", "n_max", "m_min", "m_max", "constrained", "class", "uno_subset"}


def _passes(p: dict, f: dict) -> bool:
    if f.get("search") and str(f["search"]).lower() not in p["name"].lower():
        return False
    for key, field, cmp in (("n_min", "n", lambda a, b: a >= b), ("n_max", "n", lambda a, b: a <= b),
                            ("m_min", "m", lambda a, b: a >= b), ("m_max", "m", lambda a, b: a <= b)):
        if f.get(key) is not None and (p[field] is None or not cmp(p[field], f[key])):
            return False
    if f.get("constrained") is not None and p["constrained"] is not bool(f["constrained"]):
        return False
    if f.get("class") and str(f["class"]).upper() not in (p["class"] or ""):
        return False
    if f.get("uno_subset") and not p["uno_subset"]:
        return False
    return True


def choose(spec) -> list[Path]:
    """The problem files a Build request names: {"set": problems/sets/X.json} (every problem of
    it), narrowed by "names" or "filters" ({search, n_min, n_max, m_min, m_max, constrained,
    class, uno_subset}), or exact repo-relative "paths". Files may be missing here (a preview
    lists them; adding refuses)."""
    if isinstance(spec, str):
        spec = {"set": spec}
    if not isinstance(spec, dict):
        raise LibraryError("problems: {set, names | filters | paths}")
    if spec.get("paths") is not None:
        return problem_files(spec["paths"])
    if not spec.get("set"):
        raise LibraryError("problems: give a set (problems/sets/*.json) or a list of paths")
    rows = problems(spec["set"])
    names = spec.get("names")
    if names is not None:
        if not isinstance(names, list):
            raise LibraryError("problems.names is a list of names")
        known = {p["name"] for p in rows}
        unknown = [n for n in names if n not in known]
        if unknown:
            raise LibraryError(f"not in {spec['set']}: {', '.join(map(str, unknown[:10]))}")
        want = set(names)
        rows = [p for p in rows if p["name"] in want]
    f = spec.get("filters") or {}
    if not isinstance(f, dict) or set(f) - FILTER_KEYS:
        raise LibraryError(f"problems.filters keys: {sorted(FILTER_KEYS)}")
    rows = [p for p in rows if _passes(p, f)]
    if not rows:
        raise LibraryError("no problem left with that choice")
    return [REPO_ROOT / p["path"] for p in rows]
