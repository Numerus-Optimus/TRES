"""What TRES's runners share about one solve: config validation, and turning a UnoResult into
a result row. Used by `tres.core.run_batch` and the solve pool (`tres.core.pool`). Stdlib only.
"""
from __future__ import annotations

from .classify import classify
from .search_space import ingredients, validate_config

# The result fields of one solve, after its identifying columns (config_id, problem).
RESULT_FIELDS = ["category", "rewritten", "detail", "optimization_status", "solution_status",
                 "objective", "iterations", "objective_evals", "wall_time", "solve_time",
                 "proc_cpu_time", "cpu_time", "timed_out", "error"]


def result_fields(res) -> dict:
    """The RESULT_FIELDS of one UnoResult (classified as TRES classifies every solve)."""
    cls = classify(res)
    return {
        "category": cls["category"], "rewritten": ";".join(cls["rewritten"]),
        "detail": cls["detail"], "optimization_status": res.optimization_status,
        "solution_status": res.solution_status, "objective": res.objective,
        "iterations": res.iterations, "objective_evals": res.objective_evals,
        "wall_time": res.wall_time, "solve_time": res.solve_time,
        "proc_cpu_time": res.proc_cpu_time, "cpu_time": res.cpu_time,
        "timed_out": res.timed_out, "error": (res.error or "")[:300],
    }


def config_errors(entries, fixed_options: dict, version: str | None) -> list[str]:
    """Validation messages for fixed options and every config entry ({label, options})."""
    errors = []
    for k in ("preset",) + ingredients():
        if k in fixed_options:
            errors.append(f"--option {k}=...: ingredients and preset belong in the configs")
    errors += [f"--option: {e}" for e in validate_config(fixed_options, version)]
    for e in entries:
        errors += [f"config {e['label']}: {msg}" for msg in validate_config(e["options"], version)]
    return errors


def split_preset(options: dict) -> tuple[str | None, dict]:
    """(preset, the other options) of a config, as run_uno takes them."""
    return options.get("preset"), {k: v for k, v in options.items() if k != "preset"}


def fmt(v):
    """A value as written to a CSV cell (None -> '', bool -> 0/1)."""
    if v is None:
        return ""
    if isinstance(v, bool):
        return int(v)
    return v


def num(text):
    """A CSV cell back to a float ('' -> None)."""
    return float(text) if text not in (None, "") else None
