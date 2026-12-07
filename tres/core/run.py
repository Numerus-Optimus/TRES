#!/usr/bin/env python3
"""Run UNO configurations over problems in one command, on a pool, and rank them.

  python -m tres.core.run --problems problems/sets/hs_model_all.json --all --name hs-test
  python -m tres.core.run --problems problems/sets/cute_all.json --configs my_configs.json --name x

It creates the pool pools/<name>/ (or --pool DIR) if needed, adds the work as a request tagged
<name>, runs it on this machine until nothing is left, then writes and prints the report for
that tag. Running the same command again resumes: solves already requested or done are not
repeated; --again solves everything again in a new dated round. Other configurations under the
same --name join the same pool.

It uses the pool's defaults: one thread per solve, solves pinned to their own cores, the
problem-by-problem order, and node, time and CPU model recorded with every solve. For work on
LCRC, use `python -m tres.core.pool` with job scripts (scripts/lcrc/). The batch runner of
before is `python -m tres.core.run_batch`. Stdlib only.
"""
from __future__ import annotations

import argparse
import csv
import itertools
import sys
import tempfile
from pathlib import Path

from .classify import TIME_SOURCES
from .pool import Pool, PoolError
from .problem_sets import load_problem_set
from .uno_runner import DEFAULT_TIME_LIMIT
from .utils import REPO_ROOT, select_uno_bin


def _problems(items) -> list:
    out = []
    for item in items:
        out += load_problem_set(item) if str(item).endswith(".json") else [Path(item)]
    return out


def run(problems, configs, *, name: str, pool=None, uno_bin=None, time_limit=DEFAULT_TIME_LIMIT,
        threads=1, repeats=1, again=False, cores=None, time_source="solve",
        fixed_options=None, include_deferred=False, verbose=True) -> list[dict]:
    """Add `configs` ([(label | None, options)]) over `problems` to a pool, run them here, and
    return the report's ranked rows (as in its summary.csv; at most 10,000)."""
    from .dispatch import Runner
    from .report import build_report
    pool_dir = Path(pool) if pool else REPO_ROOT / "pools" / name
    p = Pool(pool_dir)
    if not p.exists:
        p = Pool.init(pool_dir, uno_bin=select_uno_bin(uno_bin))
    elif uno_bin:
        p.add_uno(uno_bin)
    label = None
    if uno_bin:
        label = next((k for k, b in p.uno_bindings().items()
                      if Path(b["bin"]) == Path(uno_bin).resolve()), None)
    summary = p.add_request(_problems(problems), configs, uno_label=label, time_limit=time_limit,
                            threads=threads, repeats=repeats, tags=[name], again=again,
                            include_deferred=include_deferred, fixed_options=fixed_options,
                            by=f"tres.core.run --name {name}")
    if verbose:
        for w in summary["warnings"]:
            print(f"warning: {w}")
        print(f"pool {p.root}: request of {summary['solves']} solves, "
              f"{summary['new_attempts']} to run")
    Runner(p, cores=cores, poll=1.0, idle_exit=0.0, verbose=verbose).run()
    res = build_report(p, name, {"tags": [name]}, time_source=time_source)
    if verbose:
        print(f"report: {res['report']}/ranking.md")
    rows = []
    summary_csv = Path(res["report"]) / "summary.csv"
    if summary_csv.is_file():
        with open(summary_csv, newline="") as fh:
            rows = list(itertools.islice(csv.DictReader(fh), 10_000))
    return rows


def main(argv=None) -> int:
    from .run_batch import _parse_kv, load_configs
    from .search_space import all_configs
    ap = argparse.ArgumentParser(allow_abbrev=False, prog="python -m tres.core.run", description=__doc__.split("\n\n")[0])
    mode = ap.add_mutually_exclusive_group(required=True)
    mode.add_argument("--all", action="store_true", help="every combination of the search space")
    mode.add_argument("--configs", metavar="FILE.json", help="a list of configs")
    ap.add_argument("--problems", nargs="+", required=True, help="problem-set JSON(s) or .nl files")
    ap.add_argument("--name", required=True, help="pool pools/<name>/ and the request's tag")
    ap.add_argument("--pool", help="pool directory (default pools/<name>/)")
    ap.add_argument("--option", action="append", default=[], metavar="KEY=VALUE")
    ap.add_argument("--time-limit", type=float, default=DEFAULT_TIME_LIMIT)
    ap.add_argument("--threads", type=int, default=1, help="threads per solve (default 1)")
    ap.add_argument("--repeats", type=int, default=1)
    ap.add_argument("--again", action="store_true", help="solve everything again, in a new round")
    ap.add_argument("--cores", type=int, help="solves at once (default: one per core)")
    ap.add_argument("--time-source", choices=TIME_SOURCES, default="solve")
    ap.add_argument("--uno-bin")
    ap.add_argument("--include-deferred", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--quiet", action="store_true")
    a = ap.parse_args(argv)
    configs = ([(None, c) for c in all_configs(include_deferred=True)] if a.all
               else load_configs(a.configs))
    try:
        if a.dry_run:
            pool_dir = Path(a.pool) if a.pool else REPO_ROOT / "pools" / a.name
            p = Pool(pool_dir) if Pool(pool_dir).exists else Pool.init(
                Path(tempfile.mkdtemp(prefix="tres-dry-")) / "pool", uno_bin=select_uno_bin(a.uno_bin))
            s = p.add_request(_problems(a.problems), configs, time_limit=a.time_limit,
                              threads=a.threads, repeats=a.repeats, tags=[a.name],
                              include_deferred=a.include_deferred,
                              fixed_options=_parse_kv(a.option), check_only=True)
            print(f"would request {s['solves']} solves ({len(s['skipped_deferred'])} deferred "
                  f"configs skipped)")
            return 0
        run(a.problems, configs, name=a.name, pool=a.pool, uno_bin=a.uno_bin,
            time_limit=a.time_limit, threads=a.threads, repeats=a.repeats, again=a.again,
            cores=a.cores, time_source=a.time_source, fixed_options=_parse_kv(a.option),
            include_deferred=a.include_deferred, verbose=not a.quiet)
    except (PoolError, ValueError, FileNotFoundError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
