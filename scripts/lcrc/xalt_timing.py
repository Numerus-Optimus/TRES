#!/usr/bin/env python3
"""How much LCRC's XALT (preloaded into every process) adds to a UNO solve: the 20 HS reference
solves of check_uno.sh, run REPEATS times each with XALT as the site sets it up and REPEATS times
with XALT_EXECUTABLE_TRACKING=no for those solves only, interleaved, one at a time, one thread.

  xalt_timing.py UNO_BIN PROBLEMS_DIR [REPEATS]     (run inside a job, never on a login node)

Prints, per mode, the median and sum of the wall time (start to end), the process CPU time and
UNO's own solve time. Asked by the user on 2026-12-05 ("measure first, then decide"). Stdlib only.
"""
import os
import statistics
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from tres.core.uno_runner import run_uno  # noqa: E402

HS = ["hs001", "hs006", "hs010", "hs014", "hs015", "hs021", "hs035", "hs043", "hs071", "hs100"]
BASE = {"OMP_NUM_THREADS": "1", "OPENBLAS_NUM_THREADS": "1", "OMP_CANCELLATION": "TRUE"}
MODES = {"xalt as set up": {}, "XALT_EXECUTABLE_TRACKING=no": {"XALT_EXECUTABLE_TRACKING": "no"}}


def main(uno, probs, repeats=5) -> int:
    print(f"LD_PRELOAD={os.environ.get('LD_PRELOAD', '')}")
    print(f"XALT_EXECUTABLE_TRACKING={os.environ.get('XALT_EXECUTABLE_TRACKING', '')}")
    times = {m: {"wall": [], "cpu": [], "solve": []} for m in MODES}
    for _ in range(int(repeats)):
        for p in HS:
            for preset in ("ipopt", "filtersqp"):
                for mode, extra in MODES.items():
                    r = run_uno(Path(probs) / f"{p}.nl", preset=preset, uno_bin=uno, time_limit=20,
                                env={**BASE, **extra})
                    times[mode]["wall"].append(r.wall_time)
                    times[mode]["cpu"].append(r.proc_cpu_time)
                    times[mode]["solve"].append(r.solve_time or 0.0)
    for mode, t in times.items():
        print(f"{mode:32s} " + "  ".join(
            f"{k}: median {1000 * statistics.median(v):.2f} ms, sum {sum(v):.3f} s" for k, v in t.items()))
    a, b = (statistics.median(times[m]["wall"]) for m in MODES)
    print(f"wall-time difference per solve (median): {1000 * (a - b):.2f} ms ({100 * (a - b) / b:.0f}%)")
    return 0


if __name__ == "__main__":
    sys.exit(main(*sys.argv[1:]))
