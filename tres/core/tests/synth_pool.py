"""A large synthetic pool for the lightness checks (plans/frontend.md, "Light enough for a login
node"): 727 problems x the 180 configurations UNO 2.9.3 runs = 130,860 attempts in two requests,
100,000 of them done, written directly as request files and result rows (no solves, no problem
files). Built once into tres/core/tests/.cache/ (gitignored) and reused while its recipe is the
same; `reset()` removes what a check added (extra result files, order versions, the board's lists,
extra requests).

    python -m tres.core.tests.synth_pool        # build it (or say it is there) and print its size
"""
from __future__ import annotations

import csv
import hashlib
import json
import os
import random
import shutil
import sys
import tempfile
from pathlib import Path

from tres.core.pool import RESULT_COLUMNS, Pool, Work, config_id, config_label, iso, write_atomic
from tres.core.search_space import all_configs, match_preset

RECIPE = {"version": 3, "problems": 727, "split": 600, "done": 100_000, "seed": 11}
# TRES_SYNTH_CACHE moves it (e.g. to node-local /tmp on a cluster's login node)
CACHE = Path(os.environ.get("TRES_SYNTH_CACHE") or Path(__file__).resolve().parent / ".cache") / "synth-pool"
CATEGORIES = [("solved", 0.80), ("unsolved", 0.08), ("timeout", 0.05), ("invalid", 0.05), ("crash", 0.02)]


def _request(rid: str, rnd: str, problems: list, configs: dict, tag: str) -> dict:
    return {"format": 1, "created": iso(), "round": rnd, "again": False, "tags": [tag], "by": "synth",
            "problems": problems, "configs": configs,
            "settings": {"uno": "2.9.3", "time_limit": 20.0, "threads": 1}, "repeats": 1, "id": rid}


def build(root: Path = CACHE) -> Pool:
    """The synthetic pool at `root`, built if missing or made with another recipe."""
    marker = root / "synth.json"
    if marker.is_file() and json.loads(marker.read_text()) == RECIPE:
        return Pool(root)
    if root.exists():
        shutil.rmtree(root)
    from tres.core.tests.check_pool import fake_bin
    bindir = root.parent / "synth-bin"
    # announced in a registry of its own, then forgotten: never in the checks' shared one (another
    # group would list it; seen on Improv, where the cache started empty) or the user's
    saved, reg = os.environ.get("TRES_POOL_REGISTRY"), tempfile.mkdtemp(prefix="tres-synth-registry-")
    os.environ["TRES_POOL_REGISTRY"] = reg
    try:
        pool = Pool.init(root, uno_bin=fake_bin(bindir), seed=RECIPE["seed"], name="synth-130k", share="private")
    finally:
        if saved is None:
            os.environ.pop("TRES_POOL_REGISTRY", None)
        else:
            os.environ["TRES_POOL_REGISTRY"] = saved
        shutil.rmtree(reg, ignore_errors=True)
    label = next(iter(pool.uno_bindings()))
    probs = [{"path": f"problems/synth/s{i:04d}.nl", "name": f"s{i:04d}",
              "sha1": hashlib.sha1(f"synth-{i}".encode()).hexdigest()} for i in range(RECIPE["problems"])]
    configs = {}
    for opts in all_configs(include_deferred=False):
        configs[config_id(opts)] = {"label": config_label(opts), "options": opts, "preset_match": match_preset(opts)}
    split = RECIPE["split"]
    for k, (part, tag) in enumerate([(probs[:split], "big"), (probs[split:], "small")]):
        req = _request(f"20261201T00000{k}000000Z-synth-1", f"20261201_00000{k}", part, configs, tag)
        req["settings"]["uno"] = label
        write_atomic(pool.path("requests.d", f"{req['id']}.json"), json.dumps(req) + "\n")
    work = Work(pool, read_results=False)
    rng = random.Random(RECIPE["seed"])
    attempts = sorted(work.attempts)
    done = rng.sample(attempts, RECIPE["done"])
    cats, weights = zip(*CATEGORIES)
    for part, (node, job) in enumerate([("synthnode1", "1001"), ("synthnode2", "1002")]):
        with open(pool.path("results.d", f"{node}.{job}.csv"), "w", newline="") as fh:
            w = csv.DictWriter(fh, fieldnames=RESULT_COLUMNS, extrasaction="ignore")
            w.writeheader()
            for i, a in enumerate(done[part::2]):
                row = pool._id_fields(work, a, node=node, job=job, started="2026-12-01T00:00:00Z",
                                      finished=f"2026-12-01T{i // 3600 % 24:02d}:{i // 60 % 60:02d}:{i % 60:02d}Z",
                                      cpu=("Synthetic CPU", "core"), commit=("synth", ""))
                cat = rng.choices(cats, weights)[0]
                t = round(rng.expovariate(1 / 0.05), 6) if cat != "timeout" else 20.0
                row.update({"category": cat, "rewritten": "False", "detail": "", "optimization_status":
                            "Success" if cat == "solved" else "Algorithmic error",
                            "solution_status": "Feasible KKT point" if cat == "solved" else "",
                            "objective": f"{rng.random():.6e}", "iterations": rng.randint(3, 80),
                            "objective_evals": rng.randint(4, 120), "wall_time": t + 0.004,
                            "solve_time": t, "proc_cpu_time": t + 0.003, "cpu_time": "",
                            "timed_out": "True" if cat == "timeout" else "False", "error": ""})
                w.writerow(row)
    write_atomic(marker, json.dumps(RECIPE) + "\n")
    return pool


def reset(pool: Pool) -> None:
    """Back to the built state: drop result files and order versions a check added."""
    for f in pool.path("results.d").glob("*.csv"):
        if not f.name.startswith("synthnode"):
            f.unlink()
    for f in pool.path("priority.d").glob("*.json"):
        f.unlink()
    for sub in ("first", "stage"):                       # the board's lists
        for f in pool.path("priority.d", sub).glob("*.csv"):
            f.unlink()
    for f in pool.path("requests.d").glob("*.json"):     # requests a check added (not the recipe's two)
        if not f.name.startswith("20261201T00000"):
            f.unlink()
    for d in ("status.d", "events.d", "log.d", "live.d", "claims"):
        for f in pool.path(d).rglob("*"):
            if f.is_file():
                f.unlink()


def append_results(pool: Pool, work: Work, attempts: list, node="benchnode", job="999") -> None:
    """Result rows for `attempts`, appended to results.d/<node>.<job>.csv (as a runner would)."""
    f = pool.path("results.d", f"{node}.{job}.csv")
    new = not f.exists()
    with open(f, "a", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=RESULT_COLUMNS, extrasaction="ignore")
        if new:
            w.writeheader()
        for a in attempts:
            row = pool._id_fields(work, a, node=node, job=job, started=iso(), finished=iso(),
                                  cpu=("Synthetic CPU", "core"), commit=("synth", ""))
            row.update({"category": "solved", "rewritten": "False", "wall_time": 0.05, "solve_time": 0.04,
                        "proc_cpu_time": 0.05, "timed_out": "False"})
            w.writerow(row)


if __name__ == "__main__":
    p = build()
    w = Work(p)
    print(f"{p.root}: {len(w.attempts)} attempts, {len(w.done)} done")
    sys.exit(0)
