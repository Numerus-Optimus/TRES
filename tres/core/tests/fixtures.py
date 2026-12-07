"""A small pool for Mission Control's checks: some solves done, some pending, a report, a solve
"running" with live output, and events, all made with the fake UNO (no UNO needed)."""
from __future__ import annotations

import json
import time
from pathlib import Path

from tres.core.pool import Pool, append_event, iso, write_atomic
from tres.core.report import build_report
from tres.core.tests.check_pool import CFGS, cli, fake_bin, make_problems

LIVE_RUNNER = "fixnode.777"
LIVE_FILE = f"{LIVE_RUNNER}/slot-000"


def make_fixture_pool(tmp) -> Pool:
    tmp = Path(tmp)
    binp = fake_bin(tmp / "bin")
    probs = make_problems(tmp / "probs", ["m1", "m2", "m3"])
    pool = Pool.init(tmp / "pool", uno_bin=binp, seed=1, name="fixture")
    pool.add_request(probs, CFGS, tags=["fx"])
    cli("run", pool.root, "--cores", 2, "--poll", 0.2, "--quiet", "--max-solves", 5)
    build_report(pool, "fx", {"tags": ["fx"]})
    work = pool.work()
    attempt = work.pending()[0]
    sid = work.attempts[attempt][0]
    s = work.solves[sid]
    live = pool.path("live.d", LIVE_RUNNER, "slot-000.log")
    live.parent.mkdir(parents=True, exist_ok=True)
    live.write_text(f"# attempt {attempt} problem m1 config ipopt threads 1 node fixnode job 777 started {iso()}\n"
                    + "".join(f" {i:<7} OPT    {1.0 / (i + 1):.4e}\n" for i in range(4)))
    write_atomic(pool.path("status.d", f"{LIVE_RUNNER}.json"), json.dumps({
        "runner": LIVE_RUNNER, "node": "fixnode", "job": "777", "pid": 1, "started": iso(),
        "time": iso(), "state": "running", "cores": 2,
        "running": [{"attempt": attempt, "problem": work.problems[s["problem"]]["name"],
                     "config": work.configs[s["config"]]["label"], "tier": "base order",
                     "started": iso(), "slots": [0]}],
        "counts": {"done": len(work.done), "pending": len(work.pending()), "parked": 0},
        "rate_per_min": 1.0, "eta_s": 60, "lease": f"{LIVE_RUNNER}.1.0"}))
    append_event(pool, "idle", node="fixnode", job="777", reason="test idle")
    time.sleep(0.01)
    return pool
