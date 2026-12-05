#!/usr/bin/env python3
"""Run UNO configurations over a problem set and rank them.

Two modes, one output format:

  python -m tres.core.run_batch --problems problems/sets/hs_model_all.json --all
      Brute force: every combination of the six-ingredient search space
      (``tres/core/uno_search_space.json``, 240 combos).

  python -m tres.core.run_batch --problems problems/sets/cute_all.json --configs my_configs.json
      A given set of configs. The JSON is a list of option dicts, an object mapping
      label -> option dict, or ``{"configs": [...]}``; a list item may also be
      ``{"label": ..., "options": {...}}``. A config may set ``preset`` plus overrides
      (options after preset= override it, as in UNO). Duplicates are collapsed.

Every config is validated before any solve (ingredient values per the search space;
other option names / values per the option catalogue for the binary's UNO version).

**Deferred combinations** -- catalogue relations of kind ``deferred`` (today
interior_point + TR, which UNO 2.9.3 does not implement yet) -- are not run; they
are listed as ``deferred`` in the summary. ``--include-deferred`` runs them anyway
(on 2.9.3 they come back ``invalid`` in milliseconds).

Outputs, in ``results/<name>/`` (or ``--out DIR``):

  run.json      what was run: UNO binary/version/build, problem set, limits, fixed
                options, every config (id -> options), deferred list, git commit
  solves.csv    one row per (config, problem) solve, appended as solves finish
  summary.csv   one row per config: reliability, cumulative cpu/solve/wall time,
                status counts, silent rewrites; ranked
  ranking.md    the ranking as a readable table
  logs/         raw UNO output per solve, only with --keep-logs

**Resume:** pointing ``--out`` at an existing run directory continues it: solves
already in solves.csv are skipped. The UNO build, time limit, problem list and fixed
options must match the original run. New configs may be added on resume.
``--report-only --out DIR`` rebuilds summary.csv / ranking.md from solves.csv.

"Solved" = ``Optimization status: Success`` + ``Solution status: Feasible KKT point``.
Ranking: complete configs first, then reliability (descending), then cumulative time
(``--time-source``: cpu (default), solve or wall; all three are recorded either way).
With ``--workers`` > 1 solves overlap, so solve/wall times include contention; use
``--workers 1`` when wall-clock comparisons matter.

UNO is only run as a subprocess (``tres.core.run_uno``), never modified. Stdlib only.
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from pathlib import Path

from .classify import TIME_SOURCES, charged_time, classify
from .problem_sets import load_problem_set, problem_set_name
from .search_space import (all_configs, deferred_relation, effective_ingredients,
                           ingredients, load_catalog, match_preset, short_label,
                           validate_config)
from .uno_runner import DEFAULT_TIME_LIMIT, run_uno, uno_build_id, uno_version
from .utils import REPO_ROOT, project_path, select_uno_bin

RESULTS_DIR = REPO_ROOT / "results"
SOLVE_FIELDS = ["config_id", "problem", "category", "rewritten", "detail",
                "optimization_status", "solution_status", "objective", "iterations",
                "objective_evals", "wall_time", "solve_time", "proc_cpu_time", "cpu_time",
                "timed_out", "error"]
CATEGORIES = ("solved", "unsolved", "timeout", "invalid", "crash")
FAIL_CATEGORIES = CATEGORIES[1:]   # count columns next to n_solved
DEFAULT_WORKERS = 8


# --------------------------------------------------------------------------- #
# Configs
# --------------------------------------------------------------------------- #
def config_id(options: dict) -> str:
    """Stable 12-hex id of a config (sha1 of its canonical JSON)."""
    payload = json.dumps(options, sort_keys=True, default=str)
    return hashlib.sha1(payload.encode()).hexdigest()[:12]


def load_configs(path) -> list[tuple[str | None, dict]]:
    """Read a configs JSON into ``[(label or None, options), ...]``."""
    data = json.loads(Path(path).read_text())
    if isinstance(data, dict) and isinstance(data.get("configs"), list):
        data = data["configs"]
    items: list[tuple[str | None, dict]] = []
    if isinstance(data, list):
        for i, item in enumerate(data):
            if not isinstance(item, dict):
                raise ValueError(f"{path}: config #{i} is not an object")
            if isinstance(item.get("options"), dict):
                items.append((item.get("label"), dict(item["options"])))
            else:
                items.append((None, dict(item)))
    elif isinstance(data, dict):
        for label, opts in data.items():
            if not isinstance(opts, dict):
                raise ValueError(f"{path}: config {label!r} is not an object")
            items.append((str(label), dict(opts)))
    else:
        raise ValueError(f"{path}: expected a list or an object of configs")
    if not items:
        raise ValueError(f"{path}: no configs")
    return items


def _entries(configs, include_deferred: bool) -> list[dict]:
    """Dedupe configs and attach id / label / preset match / deferred relation."""
    out, seen = [], set()
    for label, opts in configs:
        cid = config_id(opts)
        if cid in seen:
            continue
        seen.add(cid)
        rel = deferred_relation(opts)
        preset = match_preset(opts)
        auto = short_label(opts) or (opts.get("preset") if set(opts) == {"preset"} else None)
        out.append({"id": cid, "label": label or auto or cid,
                    "options": opts, "preset_match": preset, "deferred": rel,
                    "skip": bool(rel) and not include_deferred})
    return out


# --------------------------------------------------------------------------- #
# Run bookkeeping
# --------------------------------------------------------------------------- #
def _rel(p: Path) -> str:
    try:
        return str(Path(p).resolve().relative_to(REPO_ROOT))
    except ValueError:
        return str(Path(p).resolve())


def _git_state() -> dict:
    try:
        commit = subprocess.run(["git", "-C", str(REPO_ROOT), "rev-parse", "HEAD"],
                                capture_output=True, text=True, timeout=10).stdout.strip()
        dirty = bool(subprocess.run(["git", "-C", str(REPO_ROOT), "status", "--porcelain",
                                     "--untracked-files=no"],
                                    capture_output=True, text=True, timeout=10).stdout.strip())
        return {"commit": commit or None, "dirty": dirty}
    except (OSError, subprocess.SubprocessError):
        return {"commit": None, "dirty": None}


def _read_solves(path: Path) -> list[dict]:
    if not path.is_file():
        return []
    with open(path, newline="") as fh:
        return list(csv.DictReader(fh))


def _fmt(v):
    if v is None:
        return ""
    if isinstance(v, bool):
        return int(v)
    return v


def _num(text):
    return float(text) if text not in (None, "") else None


# --------------------------------------------------------------------------- #
# Core
# --------------------------------------------------------------------------- #
def run_configs(configs, problem_set, out_dir, *, time_limit: float = DEFAULT_TIME_LIMIT,
                workers: int = DEFAULT_WORKERS, uno_bin=None, fixed_options=None,
                include_deferred: bool = False, keep_logs: bool = False,
                time_source: str = "cpu", mode: str = "configs", source: str | None = None,
                verbose: bool = True) -> list[dict]:
    """Run ``configs`` (``[(label, options), ...]``) over ``problem_set`` into
    ``out_dir``; resume if ``out_dir`` holds an earlier run. Returns the summary rows
    (ranked). Raises ValueError on invalid configs or an incompatible resume."""
    if time_source not in TIME_SOURCES:
        raise ValueError(f"time_source must be one of {TIME_SOURCES}")
    fixed_options = {k: v for k, v in dict(fixed_options or {}).items()}
    problems = load_problem_set(problem_set)
    stems = [p.stem for p in problems]
    if len(set(stems)) != len(stems):
        dup = sorted({s for s in stems if stems.count(s) > 1})
        raise ValueError(f"problem names must be unique within a set; duplicated: {dup[:10]}")
    binary = select_uno_bin(uno_bin)
    version = uno_version(binary)
    build = uno_build_id(binary)

    # ---- validate everything before any solve ----
    errors = []
    for k in ("preset",) + ingredients():
        if k in fixed_options:
            errors.append(f"--option {k}=...: ingredients and preset belong in the configs")
    errors += [f"--option: {e}" for e in validate_config(fixed_options, version)]
    entries = _entries(configs, include_deferred)
    for e in entries:
        errors += [f"config {e['label']}: {msg}" for msg in validate_config(e["options"], version)]
    if errors:
        raise ValueError("invalid configuration(s):\n  " + "\n  ".join(errors))

    out_dir = Path(out_dir)
    run_json = out_dir / "run.json"
    solves_csv = out_dir / "solves.csv"
    problem_list = [_rel(p) for p in problems]

    # ---- resume: check compatibility, merge configs ----
    meta = None
    if run_json.is_file():
        meta = json.loads(run_json.read_text())
        mismatch = []
        if meta["uno"]["build"] != build:
            mismatch.append(f"UNO build {meta['uno']['build']} -> {build}")
        if float(meta["time_limit"]) != float(time_limit):
            mismatch.append(f"time_limit {meta['time_limit']} -> {time_limit}")
        if meta["problem_set"]["problems"] != problem_list:
            mismatch.append("problem list differs")
        if meta["fixed_options"] != {k: str(v) for k, v in fixed_options.items()}:
            mismatch.append(f"fixed options {meta['fixed_options']} -> {fixed_options}")
        if mismatch:
            raise ValueError(f"cannot resume {out_dir}: " + "; ".join(mismatch)
                             + ". Use a new --out/--name.")
        known = {c["id"] for c in meta["configs"]}
        old = [{**c, "skip": bool(c.get("deferred")) and not include_deferred}
               for c in meta["configs"]]
        entries = old + [e for e in entries if e["id"] not in known]
    elif out_dir.exists() and any(out_dir.iterdir()):
        raise ValueError(f"{out_dir} exists and is not a run directory (no run.json)")

    out_dir.mkdir(parents=True, exist_ok=True)
    now = datetime.now().isoformat(timespec="seconds")
    meta = {
        "tres_run_version": 1,
        "mode": (meta or {}).get("mode", mode),
        "source": (meta or {}).get("source", source),
        "created": (meta or {}).get("created", now),
        "updated": now,
        "status": "running",
        "git": _git_state(),
        "uno": {"binary": project_path(binary), "version": version, "build": build},
        "problem_set": {"spec": source_of(problem_set), "name": problem_set_name(problem_set),
                        "n_problems": len(problems), "problems": problem_list},
        "time_limit": time_limit,
        "workers": workers,
        "time_source": time_source,
        "fixed_options": {k: str(v) for k, v in fixed_options.items()},
        "include_deferred": include_deferred,
        "configs": [{k: e[k] for k in ("id", "label", "options", "preset_match", "deferred")}
                    for e in entries],
    }
    run_json.write_text(json.dumps(meta, indent=1) + "\n")

    # ---- jobs ----
    done = {(r["config_id"], r["problem"]) for r in _read_solves(solves_csv)}
    todo = [e for e in entries if not e["skip"]]
    jobs = [(e, nl) for e in todo for nl in problems if (e["id"], nl.stem) not in done]
    remaining = {e["id"]: sum(1 for nl in problems if (e["id"], nl.stem) not in done)
                 for e in todo}
    n_skip = sum(e["skip"] for e in entries)
    if verbose:
        print(f"UNO {version} ({binary})")
        print(f"problem set {meta['problem_set']['name']}: {len(problems)} problems; "
              f"{len(entries)} configs ({len(todo)} to run, {n_skip} deferred and skipped); "
              f"{len(done)} solves already done, {len(jobs)} to go; out: {_rel(out_dir)}",
              flush=True)

    def solve(job):
        e, nl = job
        opts = {k: v for k, v in e["options"].items() if k != "preset"}
        opts.update(fixed_options)
        log = out_dir / "logs" / e["id"] / f"{nl.stem}.log" if keep_logs else None
        res = run_uno(nl, options=opts, preset=e["options"].get("preset"), uno_bin=binary,
                      time_limit=time_limit, log_path=log)
        cls = classify(res)
        return e, {
            "config_id": e["id"], "problem": nl.stem, "category": cls["category"],
            "rewritten": ";".join(cls["rewritten"]), "detail": cls["detail"],
            "optimization_status": res.optimization_status,
            "solution_status": res.solution_status, "objective": res.objective,
            "iterations": res.iterations, "objective_evals": res.objective_evals,
            "wall_time": res.wall_time, "solve_time": res.solve_time,
            "proc_cpu_time": res.proc_cpu_time, "cpu_time": res.cpu_time,
            "timed_out": res.timed_out, "error": (res.error or "")[:300],
        }

    new_file = not solves_csv.is_file()
    interrupted = False
    t0 = time.perf_counter()
    n_cfg_done = sum(1 for v in remaining.values() if v == 0)
    with open(solves_csv, "a", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=SOLVE_FIELDS)
        if new_file:
            writer.writeheader()
            fh.flush()
        pool = ThreadPoolExecutor(max_workers=max(1, workers))
        futures = [pool.submit(solve, j) for j in jobs]
        written = set()
        try:
            for i, fut in enumerate(as_completed(futures), 1):
                e, row = fut.result()
                writer.writerow({k: _fmt(row[k]) for k in SOLVE_FIELDS})
                fh.flush()
                written.add(fut)
                remaining[e["id"]] -= 1
                if remaining[e["id"]] == 0:
                    n_cfg_done += 1
                    if verbose:
                        print(f"  [{n_cfg_done:>4}/{len(todo)}] {e['id']}  {e['label'][:28]:28s} "
                              f"done  ({i}/{len(jobs)} solves, {time.perf_counter() - t0:7.1f}s)",
                              flush=True)
        except KeyboardInterrupt:
            interrupted = True
            print("\ninterrupted: cancelling queued solves, waiting for running ones ...",
                  file=sys.stderr, flush=True)
            pool.shutdown(wait=True, cancel_futures=True)
            for fut in futures:
                if fut not in written and fut.done() and not fut.cancelled() \
                        and fut.exception() is None:
                    _, row = fut.result()
                    writer.writerow({k: _fmt(row[k]) for k in SOLVE_FIELDS})
            fh.flush()
        finally:
            pool.shutdown(wait=True)

    meta["status"] = "interrupted" if interrupted else "complete"
    meta["updated"] = datetime.now().isoformat(timespec="seconds")
    run_json.write_text(json.dumps(meta, indent=1) + "\n")
    rows = write_report(out_dir, time_source=time_source)
    if verbose:
        print(f"{meta['status']}: wrote {_rel(solves_csv)}, summary.csv, ranking.md")
    return rows


def source_of(problem_set) -> str:
    if isinstance(problem_set, (list, tuple)):
        return f"<list of {len(problem_set)} paths>"
    return _rel(Path(problem_set))


# --------------------------------------------------------------------------- #
# Summary + ranking
# --------------------------------------------------------------------------- #
def summarize(meta: dict, solves: list[dict], time_source: str = "cpu") -> list[dict]:
    """Per-config summary rows, ranked."""
    n_problems = meta["problem_set"]["n_problems"]
    tl = float(meta["time_limit"])
    by_cfg: dict[str, list[dict]] = {}
    for r in solves:
        by_cfg.setdefault(r["config_id"], []).append(r)
    rows = []
    for c in meta["configs"]:
        rs = by_cfg.get(c["id"], [])
        counts = {k: 0 for k in CATEGORIES}
        times = {s: 0.0 for s in TIME_SOURCES}
        n_solved = n_rewritten = 0
        for r in rs:
            counts[r["category"]] = counts.get(r["category"], 0) + 1
            n_solved += r["category"] == "solved"   # classify(): Success + Feasible KKT point
            n_rewritten += bool(r["rewritten"])
            cpu = _num(r["cpu_time"])
            cpu_seconds = cpu if cpu is not None else _num(r["proc_cpu_time"])
            for s in TIME_SOURCES:
                times[s] += charged_time(
                    source=s, time_limit=tl, timed_out=r["timed_out"] in ("1", "True"),
                    optimization_status=r["optimization_status"], cpu_seconds=cpu_seconds,
                    solve_time=_num(r["solve_time"]), wall_time=_num(r["wall_time"]))
        n_done = len(rs)
        deferred = c.get("deferred") if not rs else None
        eff = effective_ingredients(c["options"])   # a preset's ingredients filled in
        rows.append({
            "config_id": c["id"], "label": c["label"], "preset_match": c["preset_match"],
            **{k: eff.get(k, "") for k in ingredients()},
            "other_options": json.dumps({k: v for k, v in c["options"].items()
                                         if k not in ingredients()}, sort_keys=True)
            if any(k not in ingredients() for k in c["options"]) else "",
            "n_problems": n_problems, "n_done": n_done, "complete": n_done == n_problems,
            "n_solved": n_solved,
            "reliability": n_solved / n_done if n_done else None,
            **{f"cum_{s}_time": times[s] if n_done else None for s in TIME_SOURCES},
            **{f"n_{k}": counts[k] for k in FAIL_CATEGORIES},
            "n_rewritten": n_rewritten,
            "deferred": deferred or "",
        })
    key = f"cum_{time_source}_time"
    ranked = sorted([r for r in rows if r["n_done"]],
                    key=lambda r: (not r["complete"], -r["reliability"], r[key]))
    for i, r in enumerate(ranked, 1):
        r["rank"] = i
    unranked = [r for r in rows if not r["n_done"]]
    for r in unranked:
        r["rank"] = ""
    return ranked + unranked


def write_report(out_dir, time_source: str | None = None) -> list[dict]:
    """(Re)write summary.csv and ranking.md from run.json + solves.csv."""
    out_dir = Path(out_dir)
    meta = json.loads((out_dir / "run.json").read_text())
    time_source = str(time_source or meta.get("time_source") or "cpu")
    rows = summarize(meta, _read_solves(out_dir / "solves.csv"), time_source)
    fields = (["rank", "config_id", "label", "preset_match"] + list(ingredients())
              + ["other_options", "n_problems", "n_done", "complete", "n_solved", "reliability"]
              + [f"cum_{s}_time" for s in TIME_SOURCES] + [f"n_{k}" for k in FAIL_CATEGORIES]
              + ["n_rewritten", "deferred"])
    with open(out_dir / "summary.csv", "w", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=fields)
        w.writeheader()
        for r in rows:
            w.writerow({k: ("" if r[k] is None else (f"{r[k]:.6f}" if isinstance(r[k], float)
                                                     else r[k])) for k in fields})
    (out_dir / "ranking.md").write_text(_ranking_md(meta, rows, time_source, out_dir.name))
    return rows


_ABBR = {"constraint_relaxation_strategy": "CRS", "inequality_handling_method": "IHM",
         "hessian_model": "HM", "inertia_correction_strategy": "ICS",
         "globalization_mechanism": "GM", "globalization_strategy": "GS"}


def _ranking_md(meta: dict, rows: list[dict], time_source: str, run_name: str) -> str:
    ps, uno = meta["problem_set"], meta["uno"]
    ran = [r for r in rows if r["n_done"]]
    deferred = [r for r in rows if r["deferred"]]
    not_run = [r for r in rows if not r["n_done"] and not r["deferred"]]
    n_complete = sum(r["complete"] for r in ran)
    mode = ("brute force over every combination of tres/core/uno_search_space.json"
            if meta["mode"] == "all" else f"given configs ({meta.get('source') or 'library call'})")
    fixed = ", ".join(f"`{k}={v}`" for k, v in meta["fixed_options"].items()) or "none"
    L = [f"# Ranking: {run_name}", "",
         f"- **UNO {uno['version']}** (`{uno['binary']}`, build `{uno['build']}`)",
         f"- **Problem set** `{ps['name']}`: {ps['n_problems']} problems (`{ps['spec']}`)",
         f"- **Mode**: {mode}",
         f"- **Per-problem time limit** {meta['time_limit']} s; workers {meta['workers']}; "
         f"fixed options: {fixed}",
         f"- **Status**: {meta['status']} (updated {meta['updated']}); {len(ran)} configs run "
         f"({n_complete} complete), {len(deferred)} deferred (not run on this UNO)"
         + (f", {len(not_run)} not started" if not_run else ""),
         "",
         "Ranked by **reliability** (fraction of attempted problems solved: `Success` + "
         f"`Feasible KKT point`), then **cumulative {time_source} time** (s; a timeout counts "
         "the full time limit). Incomplete configs rank after complete ones. "
         + ("Solves ran in parallel, so `solve`/`wall` times include contention. "
            if int(meta["workers"]) > 1 else "")
         + "Abbreviations: " + ", ".join(f"{a} = `{k}`" for k, a in _ABBR.items()) + ".", ""]
    cols = ["Rank", "Label", "Preset"] + [_ABBR[k] for k in ingredients()] + \
           ["Other options", "Solved", "Reliability", f"Cum {time_source} time (s)",
            "Unsolved / timeout / invalid / crash", "Rewritten"]
    L += ["| " + " | ".join(cols) + " |", "|" + "---|" * len(cols)]
    for r in ran:
        solved = f"{r['n_solved']}/{r['n_done']}" + ("" if r["complete"] else
                                                      f" (of {r['n_problems']}, incomplete)")
        L.append("| " + " | ".join(str(x) for x in [
            r["rank"], f"`{r['label']}`", r["preset_match"],
            *[f"`{r[k]}`" if r[k] else "—" for k in ingredients()],
            f"`{r['other_options']}`" if r["other_options"] else "",
            solved, f"{r['reliability']:.4f}", f"{r[f'cum_{time_source}_time']:.3f}",
            f"{r['n_unsolved']} / {r['n_timeout']} / {r['n_invalid']} / {r['n_crash']}",
            r["n_rewritten"]]) + " |")
    if deferred:
        rels = {c["deferred"] for c in meta["configs"] if c.get("deferred")}
        notes = {r["id"]: r for r in load_catalog().get("relations", []) if r["id"] in rels}
        L += ["", f"## Deferred: {len(deferred)} configs not run on UNO {uno['version']}", ""]
        for rid in sorted(rels):
            r = notes.get(rid, {})
            L.append(f"- **{rid}**: {r.get('reason') or r.get('note') or ''} Unsupported in UNO "
                     f"{', '.join(r.get('unsupported_in', []))}; planned in a "
                     f"{r.get('planned_in', 'later UNO version')}. Re-run with "
                     "`--include-deferred` on a UNO that supports it.")
        L += ["", "| Label | " + " | ".join(_ABBR[k] for k in ingredients()) + " | Relation |",
              "|" + "---|" * (len(ingredients()) + 2)]
        for r in deferred:
            L.append(f"| `{r['label']}` | " + " | ".join(f"`{r[k]}`" if r[k] else "—"
                                                       for k in ingredients())
                     + f" | {r['deferred']} |")
    return "\n".join(L) + "\n"


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #
def _parse_kv(items) -> dict:
    out = {}
    for item in items or []:
        if "=" not in item:
            raise ValueError(f"option must be KEY=VALUE, got: {item!r}")
        k, v = item.split("=", 1)
        out[k.strip()] = v.strip()
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(
        prog="python -m tres.core.run_batch",
        description="Run UNO configs over a problem set (--configs FILE) or brute-force the "
                    "whole six-ingredient search space (--all), then rank them.")
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--all", action="store_true",
                      help="brute force: every combination of tres/core/uno_search_space.json")
    mode.add_argument("--configs", metavar="FILE.json",
                      help="a list of configs (list of option dicts, or {label: options})")
    ap.add_argument("--problems", metavar="SET.json",
                    help="problem-set JSON, e.g. problems/sets/hs_model_all.json")
    ap.add_argument("--name", help="run name -> results/<name>/ "
                                   "(default <all|configs>_<set>_<YYYYmmdd_HHMMSS>)")
    ap.add_argument("--out", help="run directory (overrides --name); an existing run resumes")
    ap.add_argument("--time-limit", type=float, default=DEFAULT_TIME_LIMIT,
                    help=f"per-problem UNO time limit in s (default {DEFAULT_TIME_LIMIT})")
    ap.add_argument("--workers", type=int, default=DEFAULT_WORKERS,
                    help=f"concurrent solves (default {DEFAULT_WORKERS})")
    ap.add_argument("--time-source", choices=TIME_SOURCES, default="cpu",
                    help="time used for ranking (all three are recorded): cpu (default), "
                         "solve (UNO 2.9+ Solve time) or wall (tic-toc)")
    ap.add_argument("--uno-bin", help="path to uno_ampl (default: $UNO_AMPL_BIN, else UNO 2.9.3)")
    ap.add_argument("--option", action="append", metavar="KEY=VALUE", default=[],
                    help="fixed UNO option for every solve (repeatable), e.g. linear_solver=MA57")
    ap.add_argument("--include-deferred", action="store_true",
                    help="also run deferred combinations (interior_point + TR on UNO 2.9.3)")
    ap.add_argument("--keep-logs", action="store_true",
                    help="save UNO's output per solve under <run>/logs/")
    ap.add_argument("--dry-run", action="store_true",
                    help="validate and list what would run; solve nothing")
    ap.add_argument("--report-only", action="store_true",
                    help="rebuild summary.csv + ranking.md of --out from its solves.csv")
    ap.add_argument("--quiet", action="store_true", help="no progress output")
    args = ap.parse_args(argv)

    try:
        if args.report_only:
            if not args.out:
                ap.error("--report-only needs --out RUN_DIR")
            rows = write_report(args.out, time_source=args.time_source)
            print(f"rewrote summary.csv + ranking.md for {len(rows)} configs in {args.out}")
            return 0
        if not args.problems or not (args.all or args.configs):
            ap.error("give --problems SET.json and one of --all / --configs FILE.json")

        if args.all:
            configs = [(None, c) for c in all_configs(include_deferred=True)]
            mode_name, source = "all", "tres/core/uno_search_space.json"
        else:
            configs = load_configs(args.configs)
            mode_name, source = "configs", _rel(Path(args.configs))
        fixed = _parse_kv(args.option)

        if args.dry_run:
            binary = select_uno_bin(args.uno_bin)
            version = uno_version(binary)
            problems = load_problem_set(args.problems)
            entries = _entries(configs, args.include_deferred)
            errors = [f"config {e['label']}: {m}" for e in entries
                      for m in validate_config(e["options"], version)]
            errors += [f"--option: {m}" for m in validate_config(fixed, version)]
            n_run = sum(not e["skip"] for e in entries)
            print(f"UNO {version} ({binary})")
            print(f"{len(configs)} configs given, {len(entries)} distinct: {n_run} to run, "
                  f"{len(entries) - n_run} deferred and skipped")
            print(f"{len(problems)} problems -> {n_run * len(problems)} solves")
            for e in entries[:20]:
                tag = f"  [deferred: {e['deferred']}{', skipped' if e['skip'] else ''}]" \
                    if e["deferred"] else ""
                extra = {k: v for k, v in e["options"].items()
                         if k not in ingredients() or not short_label(e["options"])}
                shown = " ".join(f"{k}={v}" for k, v in extra.items())
                print(f"  {e['id']}  {e['label'][:32]:32s} {shown}{tag}".rstrip())
            if len(entries) > 20:
                print(f"  ... {len(entries) - 20} more")
            if errors:
                print("invalid configuration(s):\n  " + "\n  ".join(errors), file=sys.stderr)
                return 2
            return 0

        if args.out:
            out_dir = Path(args.out)
        else:
            stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            out_dir = RESULTS_DIR / (args.name or f"{mode_name}_{problem_set_name(args.problems)}_{stamp}")
        run_configs(configs, args.problems, out_dir, time_limit=args.time_limit,
                    workers=args.workers, uno_bin=args.uno_bin, fixed_options=fixed,
                    include_deferred=args.include_deferred, keep_logs=args.keep_logs,
                    time_source=args.time_source, mode=mode_name, source=source,
                    verbose=not args.quiet)
    except (ValueError, FileNotFoundError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
