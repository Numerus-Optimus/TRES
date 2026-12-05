#!/usr/bin/env python3
"""Build the UNO option catalogue ``tres/core/uno_config_options.json`` (schema v3).

The catalogue is the single source of truth for UNO run-time options: every option
name known to UNO 2.7.4 / 2.8.0 / 2.9.3, its type, legal values, defaults, per-version
availability, and its **dependencies** -- when UNO actually reads it (``active_when``),
when it actually changes behaviour (``effective_when``), and the relations between
options (preset bundles, silent rewrites, invalid / deferred combinations, numeric
constraints, renames). The option tables ``docs/uno_options_*.md`` are generated from it by
``tres/core/build_option_docs.py``.

Two steps (run from the repo root):

  python -m tres.core.build_option_catalog --probe
      Needs the UNO 2.9.3 binary and the UNO source tree (~/sandbox/Uno). Older binaries
      (2.7.4, 2.8.0) are probed when present; a missing one keeps its last probed data
      (availability, --dump-options, reported version) from tres/core/uno_option_probe.json.
      Parses the
      option registry / defaults / presets / docs from the source, dumps each binary's
      options, probes which option names each binary accepts, and runs the validation
      checks listed in tres/core/uno_option_dependencies.json on UNO 2.9.3 (single solves
      of small HS problems). Writes tres/core/uno_option_probe.json.

  python -m tres.core.build_option_catalog
      Offline. Merges the probe file with the curated dependency file
      (tres/core/uno_option_dependencies.json) into tres/core/uno_config_options.json and
      runs consistency checks. Edit the curated file, then re-run this.

UNO is only run as a subprocess (via tres.core.run_uno); nothing in UNO is modified.
Stdlib only.
"""
from __future__ import annotations

import argparse
import datetime as _dt
import itertools
import json
import re
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

HERE = Path(__file__).resolve().parent                # tres/core/: the catalogue data files live here
REPO_ROOT = HERE.parents[1]
sys.path.insert(0, str(REPO_ROOT))

from tres.core.uno_runner import run_uno  # noqa: E402
from tres.core.utils import PREFERRED_UNO_BIN, project_path  # noqa: E402

DEPS = HERE / "uno_option_dependencies.json"
PROBE = HERE / "uno_option_probe.json"
CATALOG = HERE / "uno_config_options.json"
SEARCH_SPACE = HERE / "uno_search_space.json"
LEGACY_DOC = REPO_ROOT / "References" / "uno-options-2.8.0.md"   # UNO 2.8.0 manual tables
HS_DIR = REPO_ROOT / "problems" / "HS_model"

PRIMARY = "2.9.3"
VERSIONS = ["2.7.4", "2.8.0", "2.9.3"]
DEFAULT_BINS = {
    "2.7.4": Path.home() / "opt" / "uno" / "2.7.4-22cc5792" / "bin" / "uno_ampl",
    "2.8.0": None,   # no 2.8.0 install in TRES: carried forward unless --bin 2.8.0=PATH
    "2.9.3": PREFERRED_UNO_BIN,
}
DEFAULT_UNO_SRC = Path.home() / "sandbox" / "Uno"

INGREDIENTS = ["constraint_relaxation_strategy", "inequality_handling_method", "hessian_model",
               "inertia_correction_strategy", "globalization_mechanism", "globalization_strategy"]
SOLVERS = ["QP_solver", "LP_solver", "linear_solver"]
INTEGER_ENUMS = {"funnel_update_strategy": ["1", "2", "3"]}
UNKNOWN_NAME_MARKERS = ("could not be found", "does not exist")


# =========================================================================== #
# Source / docs parsing (probe step)
# =========================================================================== #
def parse_registry(src: Path) -> tuple[dict, dict]:
    """Option name -> type, and enumerated string values, from uno/options/Options.cpp."""
    text = (src / "uno" / "options" / "Options.cpp").read_text()
    types = dict(re.findall(r'\{"([A-Za-z0-9_]+)",\s*OptionType::(\w+)\}', text))
    block = text.split("possible_string_values = {", 1)[1].split("\n      };", 1)[0]
    values = {}
    for m in re.finditer(r'\{"(\w+)",\s*\{((?:\s*\{[^{}]*\},?)*)\s*\}\s*\}', block, re.S):
        items = re.findall(r'\{"([^"]+)"(?:,\s*(true|false))?\}', m.group(2))
        values[m.group(1)] = {"values": [v for v, _ in items],
                              "case_insensitive": [v for v, cs in items if cs == "false"]}
    return types, values


def parse_source_defaults(src: Path) -> dict:
    text = (src / "uno" / "options" / "DefaultOptions.cpp").read_text()
    out = {}
    for name, raw in re.findall(r'options\.set_\w+\("(\w+)",\s*(.+?)\);', text):
        out.setdefault(name, raw.strip().strip('"'))
    return out


def parse_presets(src: Path) -> dict:
    """{preset: {option: value}} from the Presets::set(options, Preset) bundles."""
    text = (src / "uno" / "options" / "Presets.cpp").read_text()
    body = text.split("void Presets::set(Options& options, Preset preset)", 1)[1]
    presets, current = {}, None
    for line in body.splitlines():
        m = re.search(r"preset == Preset::(\w+)", line)
        if m:
            current = m.group(1).lower()
            presets[current] = {}
            continue
        m = re.search(r'options\.set_\w+\("(\w+)",\s*(.+?)\);', line)
        if m and current:
            presets[current][m.group(1)] = m.group(2).strip().strip('"')
    return presets


def parse_doc_tables(path: Path, strip_numbering: bool = False) -> dict:
    """`option` -> {group, cells} from the markdown option tables of a doc."""
    rows, section = {}, None
    for line in path.read_text().splitlines():
        h = re.match(r"^##\s+(.+?)\s*$", line)
        if h:
            section = h.group(1)
            if strip_numbering:
                section = re.sub(r"^\d+\.\s*", "", section)
            section = re.sub(r"\s+options$", "", section, flags=re.I)
            continue
        m = re.match(r"^\|\s*`([A-Za-z0-9_]+)`\s*\|(.*)\|\s*$", line)
        if m:
            cells = [c.strip() for c in m.group(2).split("|")]
            while cells and not cells[-1]:
                cells.pop()
            rows.setdefault(m.group(1), {"group": section, "cells": cells})
    return rows


def git_describe(src: Path) -> str | None:
    try:
        return subprocess.run(["git", "-C", str(src), "describe", "--tags"], capture_output=True,
                              text=True, timeout=10).stdout.strip() or None
    except (OSError, subprocess.SubprocessError):
        return None


# =========================================================================== #
# Running UNO (probe step)
# =========================================================================== #
def _nl(problem: str) -> Path:
    return HS_DIR / f"{problem}.nl"


def _run(binary, problem: str, options: dict | None):
    return run_uno(_nl(problem), options=dict(options or {}), uno_bin=str(binary),
                   capture_stdout=True, timeout=60)


def _message(stdout: str | None) -> str | None:
    """The first error-ish line UNO printed (setup error, invalid value, run-time error)."""
    for line in (stdout or "").splitlines():
        low = line.lower()
        if any(k in low for k in ("error occurred", "failed with the following error", "is not valid",
                                  "does not exist", "could not be found", "is unknown", "should be",
                                  "is negative", "cannot be solved", "no appropriate representation",
                                  "negative curvature", "unbounded, this should not happen")):
            return line.strip()[:400]
    return None


_DATE = re.compile(r"^\w{3} \w{3} +\d+ \d\d:\d\d:\d\d \d{4}$")
_SECONDS = re.compile(r"\b\d+(?:\.\d+)?(?:e[-+]?\d+)?s\b")


def normalize_trace(stdout: str | None) -> str:
    """Strip everything that legitimately differs between two runs of the same solve: the
    echoed "User options:" block, the model path line, the date, timing lines/columns."""
    out, skipping = [], False
    for line in (stdout or "").splitlines():
        if line.startswith("User options:"):
            skipping = True
            continue
        if skipping:
            if not line.strip():
                skipping = False
            continue
        if line.startswith("Model ") or _DATE.match(line.strip()) or "time:" in line.lower():
            continue
        out.append(_SECONDS.sub("<t>", line.rstrip()))
    return "\n".join(out).strip()


def _summ(res) -> dict:
    return {"outcome": res.outcome, "optimization_status": res.optimization_status,
            "solution_status": res.solution_status, "banner": res.banner,
            "iterations": res.iterations, "message": _message(res.stdout)}


def probe_value(name: str, version: str, dumps: dict, src_defaults: dict, tmp: Path):
    special = {"option_file": str(tmp / "empty.opt"), "dump_kkt_path": str(tmp / "kkt"),
               "libhsl_path": str(tmp / "nohsl.so"), "logger": "INFO", "preset": "filtersqp",
               "QP_solver": "BQPD", "LP_solver": "BQPD", "linear_solver": "MUMPS",
               "constraint_relaxation_strategy": "feasibility_restoration",
               "inequality_handling_method": "inequality_constrained", "hessian_model": "exact",
               "inertia_correction_strategy": "none", "globalization_mechanism": "TR",
               "globalization_strategy": "fletcher_filter_method"}
    if name in special:
        return special[name]
    for d in (dumps.get(version, {}), dumps.get(PRIMARY, {})):
        if name in d:
            return d[name]
    return src_defaults.get(name, "1")


def run_probe(args) -> int:
    src = Path(args.uno_src).expanduser()
    bins = dict(DEFAULT_BINS)
    for item in args.bin or []:
        ver, path = item.split("=", 1)
        bins[ver] = Path(path).expanduser()
    old = json.loads(PROBE.read_text()) if PROBE.is_file() else {}
    carried = {}   # version -> old probe's binaries entry (binary absent: reuse its data)
    for ver in VERSIONS:
        b = bins.get(ver)
        if b and Path(b).is_file():
            continue
        if ver == PRIMARY:
            print(f"error: UNO {ver} binary not found: {b}", file=sys.stderr)
            return 2
        if ver not in old.get("dumps", {}):
            print(f"error: UNO {ver} binary not found ({b}) and no earlier probe data to carry "
                  f"forward; pass --bin {ver}=PATH", file=sys.stderr)
            return 2
        carried[ver] = {**old["binaries"][ver], "carried_from_probe": old["generated"]}
        print(f"[probe] {ver}: no binary; carrying forward its data from the probe of {old['generated']}")
    live = [v for v in VERSIONS if v not in carried]
    deps = json.loads(DEPS.read_text())

    print(f"[probe] UNO source {src} ({git_describe(src)})")
    types, possible = parse_registry(src)
    src_defaults = parse_source_defaults(src)
    presets = parse_presets(src)
    docs = parse_doc_tables(src / "docs" / "options.md")
    legacy_docs = (parse_doc_tables(LEGACY_DOC, strip_numbering=True) if LEGACY_DOC.is_file()
                   else old.get("legacy_docs", {}))

    dumps, versions = {}, {}
    for ver in carried:
        dumps[ver] = old["dumps"][ver]
        versions[ver] = carried[ver]["reported_version"]
    for ver in live:
        b = bins[ver]
        out = subprocess.run([str(b), "--dump-options"], capture_output=True, text=True,
                             env=_env(b), timeout=30).stdout
        dumps[ver] = {line.split("\t")[0]: line.split("\t")[1].strip()
                      for line in out.splitlines() if "\t" in line}
        head = subprocess.run([str(b)], capture_output=True, text=True, env=_env(b), timeout=30).stdout
        m = re.search(r"Uno (\d+(?:\.\d+)+)", head)
        versions[ver] = m.group(1) if m else None
        print(f"[probe] {ver}: {b} reports {versions[ver]}, --dump-options lists {len(dumps[ver])}")

    universe = sorted(set(types) | set(deps["options"]) | {n for d in dumps.values() for n in d})
    with tempfile.TemporaryDirectory(prefix="uno_probe_") as tmpdir:
        tmp = Path(tmpdir)
        (tmp / "empty.opt").write_text("")
        (tmp / "kkt").mkdir()

        # --- 1. which option names each binary accepts (one hs071 run per name) ---
        def name_job(job):
            ver, name = job
            res = _run(bins[ver], "hs071", {name: probe_value(name, ver, dumps, src_defaults, tmp)})
            text = res.stdout or ""
            return ver, name, not any(k in text for k in UNKNOWN_NAME_MARKERS)

        availability = {n: {} for n in universe}
        for ver in carried:   # names never probed on a carried version are taken as absent
            for n in universe:
                availability[n][ver] = bool(old["availability"].get(n, {}).get(ver, False))
        with ThreadPoolExecutor(args.workers) as pool:
            for ver, name, ok in pool.map(name_job, [(v, n) for v in live for n in universe]):
                availability[name][ver] = ok
        print("[probe] names accepted: " + ", ".join(
            f"{v}={sum(a[v] for a in availability.values())}" for v in VERSIONS))

        # --- 2. every enumerated value on 2.9.3 (+ one illegal value per option) ---
        value_jobs = []
        for name, spec in possible.items():
            for v in spec["values"] + ["bogus_value_xyz"]:
                value_jobs.append((name, v))
        for name, vals in INTEGER_ENUMS.items():
            value_jobs += [(name, v) for v in vals]

        def value_job(job):
            name, v = job
            res = _run(bins[PRIMARY], "hs071", {"preset": "filtersqp", name: v} if name != "preset" else {name: v})
            msg = _message(res.stdout)
            rejected = bool(msg) and "is not valid" in msg
            return name, v, {"accepted_by_parser": not rejected, "message": msg if rejected else None}

        value_checks: dict = {}
        with ThreadPoolExecutor(args.workers) as pool:
            for name, v, r in pool.map(value_job, value_jobs):
                value_checks.setdefault(name, {})[v] = r
        bad = [(n, v) for n, d in value_checks.items() for v, r in d.items()
               if (v == "bogus_value_xyz") == r["accepted_by_parser"]]
        print(f"[probe] enum values checked: {len(value_jobs)}; unexpected: {bad or 'none'}")

        # --- 3. curated validation checks on 2.9.3 ---
        rel_by_id = {r["id"]: r for r in deps["relations"]}
        results = {}
        for chk in deps.get("validation_checks", []):
            results[chk["id"]] = run_check(chk, bins[PRIMARY], rel_by_id)
            print(f"[probe] {chk['id']:28s} {results[chk['id']]['verdict']}")

    probe = {
        "generated": _dt.datetime.now().isoformat(timespec="seconds"),
        "uno_source": {"path": project_path(src), "describe": git_describe(src)},   # paths relative to the repo
        "binaries": {v: carried.get(v) or {"path": project_path(bins[v]), "reported_version": versions[v]}
                     for v in VERSIONS},
        "registry": types,
        "possible_values": possible,
        "source_defaults": src_defaults,
        "presets": presets,
        "docs": {n: r for n, r in docs.items()},
        "legacy_docs": {n: r for n, r in legacy_docs.items()},
        "dumps": dumps,
        "availability": availability,
        "value_checks": value_checks,
        "checks": results,
    }
    PROBE.write_text(json.dumps(probe, indent=1, ensure_ascii=False) + "\n")
    print(f"[probe] wrote {project_path(PROBE)}")
    return 0


def _env(binary):
    from tres.core.uno_runner import _bundled_env
    return _bundled_env(str(binary))


def run_check(chk: dict, binary, rel_by_id: dict) -> dict:
    kind, prob = chk["kind"], chk.get("problem", "hs071")
    if kind == "inactive_trace":
        opt, val = chk["option"], chk["value"]
        base = _run(binary, prob, chk["base"])
        pert = _run(binary, prob, {**chk["base"], opt: val})
        same = normalize_trace(base.stdout) == normalize_trace(pert.stdout)
        out = {"kind": kind, "option": opt, "value": val, "problem": prob, "inactive_config": chk["base"],
               "inactive_trace_identical": same, "base": _summ(base), "perturbed": _summ(pert)}
        if chk.get("active_base"):
            a0 = _run(binary, prob, chk["active_base"])
            a1 = _run(binary, prob, {**chk["active_base"], opt: val})
            out["active_config"] = chk["active_base"]
            out["active_trace_changed"] = normalize_trace(a0.stdout) != normalize_trace(a1.stdout)
        out["verdict"] = ("confirmed inactive" if same else "TRACE CHANGED where the option should be inactive")
        if "active_trace_changed" in out:
            out["verdict"] += f" (active config: {'changes' if out['active_trace_changed'] else 'no change on ' + prob})"
        return out
    if kind == "enforced_limit":
        res = _run(binary, prob, {**chk["base"], chk["option"]: chk["value"]})
        msg = _message(res.stdout)
        frag = chk.get("expect_fragment") or ""
        hit = bool(msg) and (frag.lower() in msg.lower())
        return {"kind": kind, "option": chk["option"], "value": chk["value"], "base": chk["base"],
                "problem": prob, "enforced": hit, **_summ(res),
                "verdict": "enforced (error raised)" if hit else "NOT enforced on this run"}
    if kind == "combo":
        rel = rel_by_id[chk["relation"]]
        opts = chk.get("options") or rel.get("recheck", {}).get("options")
        prob = rel.get("recheck", {}).get("problem", prob)
        res = _run(binary, prob, opts)
        s = _summ(res)
        refused = res.banner == "strategy combination not initialized"
        # compare on the message text before its first placeholder (N, O, X = a value/name)
        expected = re.split(r"\b[NOX]\b", rel.get("message") or "")[0].strip()[:40].lower()
        matched = bool(s["message"]) and bool(expected) and expected in s["message"].lower()
        if rel["kind"] == "deferred":
            verdict = "still unsupported (deferred)" if refused else "NOW SUPPORTED: run these combos again"
        elif rel["kind"] == "dead_region":
            verdict = f"{res.optimization_status} / {res.solution_status} on {prob}"
        else:
            verdict = ("triggered (expected message)" if matched else
                       "error raised (different message)" if s["message"] else f"not triggered on {prob}")
        return {"kind": kind, "relation": chk["relation"], "options": opts, "problem": prob,
                "refused_at_setup": refused, "message_matched": matched, **s, "verdict": verdict}
    if kind == "rewrite_banner":
        res = _run(binary, prob, chk["options"])
        hit = chk["expect_banner_contains"].lower() in (res.banner or "").lower()
        return {"kind": kind, "relation": chk["relation"], "options": chk["options"], "problem": prob,
                **_summ(res), "verdict": "rewrite observed in banner" if hit else "rewrite NOT observed"}
    raise ValueError(f"unknown check kind {kind!r}")


# =========================================================================== #
# Build step (offline)
# =========================================================================== #
def _num(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _same(a, b) -> bool:
    if a is None or b is None:
        return a is b
    fa, fb = _num(a), _num(b)
    if fa is not None and fb is not None:
        return fa == fb or (fa != fa and fb != fb)
    return str(a).lower() == str(b).lower()


def _kind(name: str, rtype: str | None, possible: dict, legacy: dict) -> str:
    if name in INGREDIENTS:
        return "ingredient"
    if name in SOLVERS:
        return "solver"
    if name in INTEGER_ENUMS:
        return "categorical"
    if rtype == "STRING":
        return "categorical" if name in possible else "string"
    if rtype == "BOOL":
        return "boolean"
    if rtype == "INTEGER":
        return "integer"
    if rtype == "DOUBLE":
        return "double"
    return legacy.get("kind", "double")


def _legacy_v1(old: dict) -> dict:
    """name -> {kind, values, description} from a schema-v1 catalogue (2.8.0-era)."""
    out = {}
    if old.get("schema_version", 1) != 1:
        return out
    for sec, kind in (("ingredients", "ingredient"), ("solvers", "solver"),
                      ("categorical_options", "categorical"), ("boolean_options", "boolean")):
        for k, v in old.get(sec, {}).items():
            if not k.startswith("_") and isinstance(v, dict):
                out[k] = {"kind": kind, "values": v.get("values"), "description": v.get("description")}
    for k, v in old.get("numeric_options", {}).items():
        if not k.startswith("_"):
            out[k] = {"kind": v.get("type", "double"), "description": v.get("description")}
    return out


def evaluate(expr, assignment: dict, states: dict, features: dict | None = None):
    """Three-valued evaluation of an expression: True / False / None (unknown)."""
    if expr is None:
        return True
    if "all" in expr:
        vals = [evaluate(e, assignment, states, features) for e in expr["all"]]
        return False if False in vals else (None if None in vals else True)
    if "any" in expr:
        vals = [evaluate(e, assignment, states, features) for e in expr["any"]]
        return True if True in vals else (None if None in vals else False)
    if "not" in expr:
        v = evaluate(expr["not"], assignment, states, features)
        return None if v is None else not v
    if "state" in expr:
        return evaluate(states[expr["state"]]["expr"], assignment, states, features)
    if "feature" in expr:
        if features is None or expr["feature"] not in features:
            return None
        return features[expr["feature"]] == expr["is"]
    if "option" in expr:
        if expr["option"] not in assignment:
            return None
        val = assignment[expr["option"]]
        if "in" in expr:
            return str(val) in [str(v) for v in expr["in"]]
        op, ref = expr["cmp"], expr["value"]
        x = _num(val)
        return None if x is None else {"<": x < ref, "<=": x <= ref, ">": x > ref,
                                       ">=": x >= ref, "==": x == ref}[op]
    raise ValueError(f"bad expression {expr!r}")


def _walk(expr):
    if not expr:
        return
    yield expr
    for key in ("all", "any"):
        for e in expr.get(key, []):
            yield from _walk(e)
    if "not" in expr:
        yield from _walk(expr["not"])


def build(args) -> int:
    if not PROBE.is_file():
        print(f"error: {project_path(PROBE)} missing -- run with --probe first", file=sys.stderr)
        return 2
    probe = json.loads(PROBE.read_text())
    deps = json.loads(DEPS.read_text())
    old = json.loads(CATALOG.read_text()) if CATALOG.is_file() else {}
    legacy = _legacy_v1(old) or old.get("_legacy_v1", {})
    reg, possible = probe["registry"], probe["possible_values"]
    dumps, avail = probe["dumps"], probe["availability"]
    checks = probe["checks"]

    # ---------------- options ----------------
    order = list(reg) + sorted(n for n in deps["options"] if n not in reg)
    options = {}
    for name in order:
        cur = deps["options"].get(name, {})
        kind = _kind(name, reg.get(name), possible, legacy.get(name, {}))
        if name in possible:
            values = possible[name]["values"]
        elif name in INTEGER_ENUMS:
            values = INTEGER_ENUMS[name]
        elif kind == "boolean":
            values = ["true", "false"]
        else:
            values = (legacy.get(name) or {}).get("values")
        if name in INGREDIENTS:
            default = None
        elif name in dumps[PRIMARY]:
            default = dumps[PRIMARY][name]
        elif name in reg:
            default = probe["source_defaults"].get(name, "")
        else:
            default = next((dumps[v][name] for v in ("2.8.0", "2.7.4") if name in dumps[v]), None)
        by_ver = {v: dumps[v][name] for v in ("2.7.4", "2.8.0")
                  if name in dumps[v] and not _same(dumps[v][name], default)}
        doc = probe["docs"].get(name) or probe["legacy_docs"].get(name) or {}
        # description: 2.9.3 docs table row, else the (2.8.0-era) manual row, else the old
        # catalogue text (last, since it carries 2.8.0-build-specific remarks)
        desc = ""
        for src_doc in (probe["docs"].get(name), probe["legacy_docs"].get(name)):
            if src_doc and len(src_doc["cells"]) >= 3:
                desc = src_doc["cells"][-1]
                break
        if not desc:
            desc = (legacy.get(name) or {}).get("description") or ""
        entry = {
            "kind": kind,
            **({"type": reg[name].lower()} if name in reg else {}),
            **({"values": values} if values else {}),
            "default": default,
            **({"default_source": "preset"} if name in INGREDIENTS else {}),
            **({"defaults_by_version": by_ver} if by_ver else {}),
            "availability": [v for v in VERSIONS if avail.get(name, {}).get(v)],
            "group": cur.get("group") or doc.get("group") or "Other",
            "role": cur.get("role", "tunable"),
            "description": desc,
            "active_when": cur.get("active_when"),
        }
        for key in ("effective_when", "special_values", "note"):
            if cur.get(key) is not None:
                entry[key] = cur[key]
        entry["evidence"] = cur.get("evidence", [])
        val = {"name_accepted": {v: avail.get(name, {}).get(v) for v in VERSIONS}}
        if name in probe["value_checks"]:
            val["values_on_" + PRIMARY] = probe["value_checks"][name]
        own = {cid: c for cid, c in checks.items() if c.get("option") == name}
        if own:
            val["checks"] = own
        entry["validation"] = val
        options[name] = entry

    # ---------------- relations ----------------
    relations = []
    for preset, sets in probe["presets"].items():
        relations.append({"id": f"preset_{preset}", "kind": "sets", "when": {"option": "preset", "in": [preset]},
                          "sets": sets, "evidence": "source", "observed_on": PRIMARY,
                          "ref": ["uno/options/Presets.cpp"],
                          "note": "Applied as defaults -> preset -> user options, so user options override it."})
    alerts = []
    for rel in deps["relations"]:
        r = dict(rel)
        validated = {cid: c for cid, c in checks.items() if c.get("relation") == r["id"]}
        if validated:
            r["validated"] = validated
        if r["kind"] == "deferred":
            ver_checks = [c for c in validated.values() if c.get("kind") == "combo"]
            if ver_checks and not ver_checks[0]["refused_at_setup"]:
                r["status"] = "supported"
                r["supported_from"] = probe["binaries"][PRIMARY]["reported_version"]
                alerts.append(f"DEFERRED COMBINATION NOW SUPPORTED: {r['id']} -- add its combos back to runs")
        relations.append(r)

    # ---------------- search space ----------------
    space = json.loads(SEARCH_SPACE.read_text())
    combos = [dict(zip(space, vals)) for vals in itertools.product(*space.values())]
    states = deps["solver_states"]
    # Counts assume a typical constrained NLP with bounds/inequalities and a Hessian (the HS/CUTE case).
    typical = {"constrained": True, "has_bounds_or_inequalities": True, "is_LP": False, "has_hessian": True}

    def count(expr):
        return sum(1 for c in combos if evaluate(expr, c, states, typical) is True)

    search = {
        "source": "tres/core/uno_search_space.json (read by tres/core/search_space.py: tres.core.run --all enumerates it)",
        "ingredient_options": space,
        "nominal_combinations": len(combos),
        "deferred_combinations": [
            {"relation": r["id"], "status": r.get("status"), "when": r["when"], "n_combos": count(r["when"]),
             "note": r.get("note")} for r in relations if r["kind"] == "deferred"],
        "dead_regions": [
            {"relation": r["id"], "observed_on": r.get("observed_on"), "when": r["when"], "n_combos": count(r["when"])}
            for r in relations if r["kind"] == "dead_region"],
        "invalid_combinations": [
            {"relation": r["id"], "when": r["when"], "n_combos": count(r["when"])}
            for r in relations if r["kind"] == "invalid"],
        "count_assumption": ("n_combos counts the 240 ingredient combos (solver options at their defaults "
                             "unknown -> not counted) for a typical problem: " + json.dumps(typical)),
    }

    catalog = {
        "schema_version": 3,
        "uno_version": PRIMARY,
        "description": ("UNO run-time option catalogue + dependency graph. Single source of truth: "
                        "docs/uno_options_*.md are generated from it (tres/core/build_option_docs.py). "
                        "Built by tres/core/build_option_catalog.py from tres/core/uno_option_dependencies.json "
                        "(curated) and tres/core/uno_option_probe.json (probed)."),
        "versions": {v: {"binary": probe["binaries"][v]["path"],
                         "reported_version": probe["binaries"][v]["reported_version"],
                         "n_options": sum(1 for a in avail.values() if a.get(v))} for v in VERSIONS},
        "source": {"uno_source": probe["uno_source"], "probed": probe["generated"],
                   "availability_method": "each option name passed to each binary on hs071; unknown names "
                                          "are rejected ('could not be found' / 'does not exist')"},
        "notes": [
            "active_when: when UNO reads the option (null = always). effective_when: when its value actually "
            "changes behaviour. Both are expressions over options, problem_features and solver_states.",
            "solver_states are UNO's internal composition, derived from options and problem features, "
            "never set directly: e.g. FUNNEL = the funnel method is built, EQP = each step is one linear "
            "KKT solve.",
            "Every limitation is scoped to the UNO version that shows it (observed_on, reason, ref); none is a "
            "general optimization fact.",
            "interior_point + TR is kept in the search space as a deferred combination: UNO 2.9.3 does not "
            "implement it, a later UNO version is expected to (relation ipm_tr).",
            "The graph is derived from active_when/effective_when (value -> option edges) and relations; no "
            "separate edge list is stored.",
        ],
        "expression_syntax": deps["about"],
        "problem_features": deps["problem_features"],
        "solver_states": deps["solver_states"],
        "search_space": search,
        "options": options,
        "relations": relations,
        "_legacy_v1": legacy,
    }

    # ---------------- consistency checks ----------------
    errors = []
    names = set(options)
    feats = set(deps["problem_features"])

    def check_expr(expr, where):
        for e in _walk(expr):
            if "option" in e:
                if e["option"] not in names:
                    errors.append(f"{where}: unknown option {e['option']!r}")
                elif "in" in e and options[e["option"]].get("values"):
                    legal = [str(v).lower() for v in options[e["option"]]["values"]]
                    for v in e["in"]:
                        if str(v).lower() not in legal:
                            errors.append(f"{where}: {e['option']}={v!r} not a legal value")
            if "state" in e and e["state"] not in states:
                errors.append(f"{where}: unknown solver state {e['state']!r}")
            if "feature" in e and e["feature"] not in feats:
                errors.append(f"{where}: unknown feature {e['feature']!r}")

    for sname, s in states.items():
        check_expr(s["expr"], f"solver state {sname}")
    for n, o in options.items():
        check_expr(o.get("active_when"), f"option {n}.active_when")
        check_expr(o.get("effective_when"), f"option {n}.effective_when")
    for r in relations:
        check_expr(r.get("when"), f"relation {r['id']}")
        for key in ("options", "targets", "old", "new"):
            for n in r.get(key, []) or []:
                if n not in names:
                    errors.append(f"relation {r['id']}: unknown option {n!r} in {key}")
        if r.get("source") and r["source"] not in names:
            errors.append(f"relation {r['id']}: unknown source {r['source']!r}")
    for chk in deps.get("validation_checks", []):
        if chk["id"] not in checks:
            errors.append(f"validation check {chk['id']} has no probe result (re-run --probe)")
    n_ver = {v: sum(1 for o in options.values() if v in o["availability"]) for v in VERSIONS}
    expected = {"2.9.3": len(reg)}
    for v, n in expected.items():
        if n_ver[v] != n:
            errors.append(f"{v}: {n_ver[v]} options available, registry has {n}")
    for n, o in options.items():
        if n in dumps[PRIMARY] and not _same(o["default"], dumps[PRIMARY][n]):
            errors.append(f"{n}: default {o['default']!r} != 2.9.3 dump {dumps[PRIMARY][n]!r}")
    missing = [n for n in names if n not in deps["options"]]
    if missing:
        errors.append(f"options without curated dependency entry: {missing}")

    if errors:
        print("consistency check FAILED:", file=sys.stderr)
        for e in errors:
            print("  - " + e, file=sys.stderr)
        return 1

    CATALOG.write_text(json.dumps(catalog, indent=1, ensure_ascii=False) + "\n")
    print(f"wrote {project_path(CATALOG)}: {len(options)} options "
          f"({', '.join(f'{v}={n}' for v, n in n_ver.items())}), {len(relations)} relations")
    for d in search["deferred_combinations"]:
        print(f"  deferred {d['relation']}: {d['n_combos']} search-space combos, status={d['status']}")
    flagged = [f"{cid}: {c['verdict']}" for cid, c in checks.items()
               if "CHANGED" in c["verdict"] or "NOT" in c["verdict"] or "NOW SUPPORTED" in c["verdict"]]
    for f in flagged:
        print("  check flagged -> " + f)
    for a in alerts:
        print("  *** " + a)
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(allow_abbrev=False, description=(__doc__ or "").splitlines()[0])
    ap.add_argument("--probe", action="store_true",
                    help="probe the UNO binaries + source and refresh tres/core/uno_option_probe.json")
    ap.add_argument("--uno-src", default=str(DEFAULT_UNO_SRC), help="UNO source tree (for --probe)")
    ap.add_argument("--bin", action="append", metavar="VERSION=PATH",
                    help="override a binary, e.g. --bin 2.9.3=/path/to/uno_ampl (repeatable)")
    ap.add_argument("--workers", type=int, default=8, help="concurrent UNO runs during --probe")
    args = ap.parse_args(argv)
    if args.probe:
        rc = run_probe(args)
        if rc:
            return rc
    return build(args)


if __name__ == "__main__":
    raise SystemExit(main())
