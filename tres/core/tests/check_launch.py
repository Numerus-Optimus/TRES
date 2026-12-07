"""Checks of launching UNO (tres/core/uno_runner.py, tres/core/launch.py): python -m tres.ui.tests.run --only launch"""
from __future__ import annotations

import os
import subprocess
import tempfile
import threading
import time
from pathlib import Path

from tres.core import uno_runner
from tres.core.uno_runner import run_uno
from tres.ui.tests.common import Checks, main_for


def run(ctx) -> Checks:
    c = Checks("launch")
    with tempfile.TemporaryDirectory(prefix="tres-launch-") as tmp:
        tmp = Path(tmp)
        one_solve(c, tmp)
    return c


def script(path: Path, body: str) -> str:
    """A stand-in for uno_ampl (sh: quick to start)."""
    path.write_text("#!/bin/sh\n" + body)
    path.chmod(0o755)
    return str(path)


def gone(pid: int, timeout: float = 5.0) -> bool:
    end = time.time() + timeout
    while time.time() < end:
        try:
            if Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0] == "Z":
                return True
        except OSError:
            return True
        time.sleep(0.02)
    return False


def one_solve(c, tmp: Path) -> None:
    nl = tmp / "p.nl"
    nl.write_text("x")
    ended = 'echo "Optimization status: Success"\necho "Solution status: Feasible KKT point"\n'

    def solve(body, name="u", **kw):
        got: list = []
        t0 = time.perf_counter()
        r = run_uno(nl, uno_bin=script(tmp / name, body), on_line=lambda x: got.append((time.perf_counter() - t0, x)), capture_stdout=True, **kw)
        return r, got, time.perf_counter() - t0

    r, got, _ = solve('echo "one"\nsleep 0.3\nprintf "two\\r\\nthr"\nsleep 0.1\nprintf "ee \\303\\251 \\377\\n"\n' + ended + 'printf "no newline"')
    lines = [x for _, x in got]
    c("a solve's output arrives line by line as it is printed, and whole", lines == ["one\n", "two\n", "three é �\n", "Optimization status: Success\n", "Solution status: Feasible KKT point\n", "no newline"]
      and "".join(lines) == r.stdout and got[0][0] < 0.25 < got[1][0] and r.outcome == "solved", (lines, r.outcome))
    r, _, t = solve("i=0\nwhile [ $i -lt 4000 ]; do echo 'an error message of some sixty characters, again and again'; i=$((i+1)); done >&2\nexit 1\n", "e")
    c("much on stderr blocks nothing; a solve that fails says what was there", r.outcome == "failed" and r.returncode == 1 and r.error.startswith("an error message") and t < 5, (r.outcome, t))

    r, got, t = solve(f'echo "first"\necho $$ > {tmp}/pid\nsleep 60 &\necho $! >> {tmp}/pid\nwait\n', "h", timeout=0.5)
    pids = [int(x) for x in (tmp / "pid").read_text().split()]
    c("a solve that does not end is killed by the watchdog, with what it started; its output so far is kept",
      r.outcome == "timeout" and r.timed_out and r.returncode is None and r.stdout == "first\n" and 0.45 < t < 3 and all(gone(p) for p in pids), (r.outcome, r.stdout, t))
    r, _, t = solve("exec >&- 2>&-\nsleep 60\n", "s", timeout=0.5)
    c("... also one that closed its output", r.timed_out and 0.45 < t < 3, (r.outcome, t))
    r, _, t = solve(ended + "kill -9 $$\n", "k", time_limit=20)
    c("... one killed by someone else is not taken for that", not r.timed_out and r.returncode == -9 and t < 5, (r.timed_out, r.returncode))

    seen = []
    r = run_uno(nl, uno_bin=script(tmp / "v", 'echo "$OMP_NUM_THREADS-$MORE"\n' + ended), env={"OMP_NUM_THREADS": 3, "MORE": "x"}, on_start=seen.append, capture_stdout=True)
    c("its environment and its process id", r.stdout.startswith("3-x\n") and len(seen) == 1 and seen[0] > 1, (r.stdout[:20], seen))

    before = threading.active_count(), len(os.listdir("/proc/self/fd"))
    quick, n = script(tmp / "q", ended), 60
    uno_runner._found.cache_clear()
    cpu = time.process_time()
    for _ in range(n):
        run_uno(nl, uno_bin=quick, time_limit=20)
    ms = 1000 * (time.process_time() - cpu) / n
    c("a solve costs under 0.6 ms of Python, and leaves no thread, file or process behind", ms < 0.6 and (threading.active_count(), len(os.listdir("/proc/self/fd"))) == before
      and not subprocess.run(["pgrep", "-P", str(os.getpid()), "-f", quick], capture_output=True, text=True).stdout, (round(ms, 3), before))
    c("... UNO is looked for once", uno_runner._found.cache_info().misses == 1, uno_runner._found.cache_info())
    os.unlink(quick)
    try:
        run_uno(nl, uno_bin=quick)
        why = "nothing"
    except OSError as e:
        why = type(e).__name__
    script(Path(quick), 'echo back\n' + ended)
    c("... one that has gone is an error, not another UNO; back, it runs", why == "FileNotFoundError" and run_uno(nl, uno_bin=quick, capture_stdout=True).stdout.startswith("back"), why)


if __name__ == "__main__":
    main_for(run)
