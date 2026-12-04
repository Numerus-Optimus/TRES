"""Classify a uno_runner result: solved / unsolved / invalid / crashed / timeout,
plus detection of silently-rewritten configurations and the time charged per solve.

UNO prints the *actually composed* method as a banner, e.g.
  "TR Fletcher-filter restoration inequality-constrained SQP method
   with exact Hessian and no inertia correction"
Comparing that banner against the requested ingredients catches the dangerous
case where a run succeeds but tested a different configuration. Invalid,
silently-rewritten and genuinely-failed runs are three different cases.

"Solved" is strict and project-wide: ``Optimization status: Success`` AND
``Solution status: Feasible KKT point``.

Stdlib only.
"""
from __future__ import annotations

TIME_SOURCES = ("cpu", "solve", "wall")

SOLVED = "solved"
UNSOLVED = "unsolved"          # ran fine, terminated at a non-KKT exit
TIMEOUT = "timeout"
INVALID = "invalid"            # UNO rejected the option combination
CRASH = "crash"                # process died without a parseable result


def _banner_ingredients(banner: str) -> dict:
    """Parse UNO's composed-method banner back into ingredient values."""
    b = banner or ""
    out = {}
    if b.startswith("TR "):
        out["globalization_mechanism"] = "TR"
    elif b.startswith("LS "):
        out["globalization_mechanism"] = "LS"

    if "Fletcher-filter" in b:
        out["globalization_strategy"] = "fletcher_filter_method"
    elif "Waechter-filter" in b:
        out["globalization_strategy"] = "waechter_filter_method"
    elif "funnel" in b.lower():
        out["globalization_strategy"] = "funnel_method"
    elif "merit" in b.lower():
        out["globalization_strategy"] = "merit_function"

    if "interior-point" in b:
        out["inequality_handling_method"] = "interior_point"
    elif "inequality-constrained" in b:
        out["inequality_handling_method"] = "inequality_constrained"

    if "exact Hessian" in b:
        out["hessian_model"] = "exact"
    elif "L-BFGS" in b or "LBFGS" in b:
        out["hessian_model"] = "LBFGS"
    elif "SR1" in b:
        out["hessian_model"] = "LSR1"
    elif "identity Hessian" in b:
        out["hessian_model"] = "identity"
    elif "zero Hessian" in b:
        out["hessian_model"] = "zero"

    if "no inertia correction" in b:
        out["inertia_correction_strategy"] = "none"
    elif "primal-dual inertia" in b:
        out["inertia_correction_strategy"] = "primal_dual"
    elif "primal inertia" in b:
        out["inertia_correction_strategy"] = "primal"

    if "restoration" in b:
        out["constraint_relaxation_strategy"] = "feasibility_restoration"
    return out


def rewritten_ingredients(requested: dict, banner: str) -> list[str]:
    """Ingredient names whose banner value differs from what was requested."""
    actual = _banner_ingredients(banner or "")
    return sorted(
        k for k, v in requested.items()
        if k in actual and str(actual[k]) != str(v)
    )


def classify(result: "UnoResult") -> dict:
    """Return {category, rewritten, detail} for one uno_runner result."""
    banner = result.banner or ""
    opt_status = result.optimization_status or ""
    sol_status = result.solution_status or ""

    if banner == "strategy combination not initialized":
        category = INVALID
    elif result.timed_out:
        category = TIMEOUT
    elif opt_status == "" and sol_status == "":
        category = CRASH
    elif "time limit" in opt_status.lower():
        category = TIMEOUT
    elif opt_status == "Success" and sol_status == "Feasible KKT point":
        category = SOLVED
    else:
        category = UNSOLVED

    rewritten = []
    if category in (SOLVED, UNSOLVED, TIMEOUT) and banner:
        rewritten = rewritten_ingredients(result.options, banner)

    return {
        "category": category,
        "rewritten": rewritten,
        "detail": (f"strategy combination not initialized: {result.error}" if category == INVALID
                   and result.error else "strategy combination not initialized"
                   if category == INVALID else
                   sol_status or opt_status or ("timeout" if category == TIMEOUT else "no output")),
    }


def is_solved(optimization_status: str | None, solution_status: str | None) -> bool:
    """True iff UNO reached an optimal solution (Success + Feasible KKT point)."""
    return optimization_status == "Success" and solution_status == "Feasible KKT point"


def charged_time(*, source: str, time_limit: float, timed_out: bool,
                 optimization_status: str | None, cpu_seconds: float | None,
                 solve_time: float | None, wall_time: float | None) -> float:
    """Seconds charged to one solve, from one of three sources.

    source="cpu"   : CPU seconds (``UnoResult.cpu_seconds``: UNO's own ``CPU time:`` on
                     <= 2.8, else the OS-measured user+sys CPU of the uno_ampl process).
    source="solve" : UNO's own ``Solve time:`` (2.9+ only; wall clock of the solve itself,
                     excluding model read and process start-up).
    For both: a timeout (watchdog, or UNO's own time-limit exit) charges the full
    time_limit; a crash / unparseable run (or "solve" on a UNO that doesn't print it)
    charges its wall time, capped at time_limit.
    source="wall"  : the tic-toc wall clock around the uno_ampl subprocess, uncapped
                     (time_limit only if missing).
    """
    if source not in TIME_SOURCES:
        raise ValueError(f"time source must be one of {TIME_SOURCES}, got {source!r}")
    if source == "wall":
        return float(wall_time if wall_time is not None else time_limit)
    if timed_out or "time limit" in (optimization_status or "").lower():
        return float(time_limit)
    t = solve_time if source == "solve" else cpu_seconds
    if t is None:
        return float(min(wall_time if wall_time is not None else time_limit, time_limit))
    return float(t)
