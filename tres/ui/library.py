"""What the Build tab chooses from (plans/frontend.md, "Build"): the problem library and the space of
UNO configurations, read from this checkout. Stdlib only.

- Problem sets: problems/sets/*.json. Problems carry what is known of them: size (CUTE's
  problems/CUTE/summary.csv, else the .nl header), CUTE classification, best known objective,
  UNO's benchmark subset, and whether the file is here (the set may name files this machine does
  not have; adding them needs the file, checked by content when work is added).
- The configuration space: the six ingredients and their values (tres/core/uno_search_space.json),
  the presets, the deferred combinations (refused by the runners unless asked), and how a Build
  "configuration spec" (a matrix of ingredient values, presets, fixed options, a list) expands to
  option sets.
"""
from __future__ import annotations

import csv
import os
import itertools
import json
import re
from pathlib import Path

from tres.core.problem_sets import nl_size
from tres.core.search_space import (deferred_relation, ingredients, load_catalog, load_search_space,
                                    match_preset, preset_ingredients, validate_config)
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


def problems(set_rel: str) -> list[dict]:
    """The problems of one set, with what is known of each."""
    out = []
    cute = _cute()
    for f in _entries(set_path(set_rel)):
        name = f.stem
        info = cute.get(name)
        here = f.is_file()
        n, m = (info["n"], info["m"]) if info and info["n"] is not None else (_size(f) if here else (None, None))
        try:
            rel = str(f.relative_to(REPO_ROOT))
        except ValueError:
            rel = str(f)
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
def presets() -> dict:
    """preset name -> the ingredients it sets (from the catalogue's preset bundles)."""
    return {k: v for k, v in preset_ingredients().items() if v}


def space() -> dict:
    """The six ingredients and their values, the presets, the deferred rule; and counts."""
    sp = load_search_space()
    cat = load_catalog()
    deferred = [{"id": r["id"], "when": r.get("when"), "reason": r.get("reason")}
                for r in cat.get("relations", []) if r.get("kind") == "deferred"]
    total = 1
    for k in ingredients():
        total *= len(sp[k])
    runnable = sum(1 for c in expand_matrix({}) if not deferred_relation(c))
    return {"uno_version": cat.get("uno_version"), "ingredients": {k: list(sp[k]) for k in ingredients()},
            "presets": presets(), "deferred": deferred, "combinations": total, "runnable": runnable}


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


def expand_configs(spec, uno_version: str | None = None) -> dict:
    """A Build configuration spec -> the option sets to request, and what was left out.

    spec: "all", a list of option objects, or {"matrix": {ingredient: [values] | "all"} | "all" |
    null, "presets": [names], "list": [option objects], "fixed": {...} or "k=v" lines,
    "include_deferred": bool}. Fixed options go into every configuration. Returns {"configs":
    [...], "deferred": [labels], "errors": [...], "counts": {...}}."""
    if spec == "all":
        spec = {"matrix": "all"}
    elif isinstance(spec, list):
        spec = {"list": spec}
    if not isinstance(spec, dict):
        raise LibraryError('configurations: "all", a list of option objects, or {matrix, presets, list, fixed}')
    fixed = parse_fixed(spec.get("fixed"))
    out: list[dict] = []
    if spec.get("matrix") is not None:
        out += expand_matrix({} if spec["matrix"] == "all" else spec["matrix"])
    known = presets()
    for name in spec.get("presets") or []:
        if name not in known and name != "auto":
            raise LibraryError(f"unknown preset {name!r}; one of {sorted(known)}")
        out.append({"preset": name})
    for c in spec.get("list") or []:
        if not isinstance(c, dict) or not c:
            raise LibraryError("each configuration in the list is an object of options")
        out.append({str(k): v for k, v in c.items()})
    if not out:
        raise LibraryError("choose at least one configuration (matrix values, a preset or a list)")
    seen, configs, deferred, errors = set(), [], [], []
    for c in out:
        c = {**c, **fixed}
        key = json.dumps(c, sort_keys=True, default=str)
        if key in seen:
            continue
        seen.add(key)
        if deferred_relation(c) and not spec.get("include_deferred"):
            deferred.append(c)
            continue
        errs = validate_config(c, uno_version) if uno_version else []
        if errs:
            errors += errs[:3]
            continue
        configs.append(c)
    return {"configs": configs, "deferred": deferred, "errors": errors[:20],
            "counts": {"asked": len(seen), "configs": len(configs), "deferred": len(deferred),
                       "presets": sum(1 for c in configs if match_preset(c) != "custom")}}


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
