#!/usr/bin/env python3
"""A stand-in for uno_ampl, for the pool's checks: fast, deterministic, no UNO needed.

  fake_uno_ampl.py                      prints "Uno 2.9.3" (what uno_version reads)
  fake_uno_ampl.py --strategies         prints a short list
  fake_uno_ampl.py MODEL.nl key=value ...   "solves" MODEL

The number of iterations comes from a hash of the model's name and the options (3 to 12). Each
iteration line is printed and flushed like UNO 2.9.3's, after FAKE_UNO_SLEEP seconds (default
0), so live views can be tested;
FAKE_UNO_STALL adds a long pause after the second line. FAKE_UNO_TIMES="name=seconds,*=seconds" sets
how long each model takes instead, and FAKE_UNO_STARTS=FILE gets a line "time name|options" as each
solve starts (from every runner that has it). It stops with "Time limit" when time_limit= runs out. A model
whose name contains "fail" ends with "Algorithmic error". It echoes OMP_NUM_THREADS and
OMP_CANCELLATION, so checks can see the environment a solve got. Stdlib only.
"""
import hashlib
import os
import sys
import time


def main(argv) -> int:
    if len(argv) == 1:
        print("Uno 2.9.3")
        return 0
    if argv[1] == "--strategies":
        print("Available strategies:\n  fake: yes")
        return 0
    model = argv[1]
    if not os.path.isfile(model):
        print(f"uno_ampl failed with the following error: cannot open {model}")
        return 1
    opts = dict(a.split("=", 1) for a in argv[2:] if "=" in a)
    name = os.path.basename(model).rsplit(".", 1)[0]
    key = name + "|" + "|".join(f"{k}={v}" for k, v in sorted(opts.items()) if k != "time_limit")
    iters = 3 + int(hashlib.sha1(key.encode()).hexdigest(), 16) % 10
    sleep = float(os.environ.get("FAKE_UNO_SLEEP", "0"))
    times = dict(x.split("=") for x in os.environ.get("FAKE_UNO_TIMES", "").split(",") if x)
    if name in times or "*" in times:
        sleep = float(times.get(name, times.get("*"))) / iters
    if os.environ.get("FAKE_UNO_STARTS"):
        with open(os.environ["FAKE_UNO_STARTS"], "a") as fh:
            fh.write(f"{time.time():.3f} {key}\n")
    limit = float(opts.get("time_limit", "1e30"))
    print("User options:")
    for k, v in opts.items():
        print(f"{k} = {v}")
    print(f"env OMP_NUM_THREADS={os.environ.get('OMP_NUM_THREADS', '')} "
          f"OMP_CANCELLATION={os.environ.get('OMP_CANCELLATION', '')}")
    print(f"\nModel {model} has 4 variables, 2 constraints")
    print(" Iter    Phase  Objective")
    sys.stdout.flush()
    t0 = time.perf_counter()
    status, sol = "Success", "Feasible KKT point"
    done = 0
    for i in range(iters):
        if time.perf_counter() - t0 >= limit:
            status, sol = "Time limit", "Infeasible stationary point"
            break
        time.sleep(sleep)
        print(f" {i:<7} OPT    {1.0 / (i + 1):.4e}")
        sys.stdout.flush()
        done = i + 1
        if i == 1 and os.environ.get("FAKE_UNO_STALL"):   # a long iteration after two lines
            time.sleep(float(os.environ["FAKE_UNO_STALL"]))
    if "fail" in name and status == "Success":
        status, sol = "Algorithmic error", "Suboptimal point"
    elapsed = time.perf_counter() - t0
    print(f"\nUno 2.9.3 (fake method)")
    print(f"Optimization status:\t\t\t{status}")
    print(f"Solution status:\t\t\t{sol}")
    print(f"Objective value:\t\t\t{1.0 / max(done, 1):.6e}")
    print(f"Iterations:\t\t\t\t{done}")
    print(f"Objective evaluations:\t\t\t{done + 1}")
    print(f"Solve time:\t\t\t\t{elapsed:.6f}s")
    sys.stdout.flush()
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
