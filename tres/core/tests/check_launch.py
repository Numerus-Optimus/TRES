"""Checks of launching UNO (tres/core/uno_runner.py, tres/core/launch.py): python -m tres.ui.tests.run --only launch"""
from __future__ import annotations

import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

from tres.core import uno_runner
from tres.core.launch import ENDED
from tres.core.pool import LogArchive, Pool, read_events, read_statuses
from tres.core.tests.check_pool import REPO, cli, make_problems, rows, start_runner, wait_for
from tres.core.uno_runner import run_uno
from tres.ui.tests.common import Checks, main_for


def run(ctx) -> Checks:
    c = Checks("launch")
    with tempfile.TemporaryDirectory(prefix="tres-launch-", ignore_cleanup_errors=True) as tmp:
        tmp = Path(tmp)
        one_solve(c, tmp)
        launchers(c, tmp)
        dying(c, tmp)
        cost(c, tmp)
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


# --------------------------------------------------------------------------- #
# A stand-in that starts as few processes of its own as it can: each is slow on a machine whose programs are on a
# shared disk, or that preloads something into every process (Improv is both).
UNO = """if [ $# -eq 0 ]; then echo "Uno 2.9.3"; exit; fi
n=${1##*/}
n=${n%.nl}
case $n in slow*) t=${SLOW:-30};; *) t=${QUICK:-0.02};; esac
echo "hello from $n $$"
[ "$t" = 0 ] || sleep $t
while read -r k v; do [ "$k" = "Cpus_allowed_list:" ] && echo "$k $v"; done < /proc/$$/status
echo "Optimization status: Success"
echo "Solution status: Feasible KKT point"
"""


def a_pool(tmp: Path, name: str, problems: list, n: int) -> Pool:
    pool = Pool.init(tmp / name, uno_bin=script(tmp / f"uno-{name}", UNO), seed=1)
    pool.add_request(make_problems(tmp / f"pr-{name}", problems), [(None, {"preset": "ipopt", "max_iterations": 1000 + i}) for i in range(n)], tags=["t"])
    return pool


def started(pool, *args, env=None):
    """A runner's process; and, once they run solves, its launchers' ids."""
    p = start_runner(pool.root, *args, env=env)
    kids = lambda: [int(x) for x in subprocess.run(["pgrep", "-P", str(p.pid)], capture_output=True, text=True).stdout.split()]
    wait_for(lambda: any(s.get("running") for s in read_statuses(pool)), 20, 0.02)
    return p, kids()


def solving(pool) -> list:
    """The processes of a pool's UNO."""
    return [int(x) for x in subprocess.run(["pgrep", "-f", str(pool.root.parent / f"uno-{pool.root.name}")], capture_output=True, text=True).stdout.split()]


def launchers(c, tmp: Path) -> None:
    pool = a_pool(tmp, "many", ["a", "b", "c"], 200)
    r = cli("run", pool.root, "--cores", 40, "--quiet", "--pin", "none")
    rs, ev = rows(pool), read_events(pool)
    c("a runner with 40 cores has 5 launchers: every solve once, with its output", r.returncode == 0 and len(rs) == len({x["attempt"] for x in rs}) == 600
      and [e["launchers"] for e in ev if e["event"] == "started"] == [5] and {x["category"] for x in rs} == {"solved"}, (r.returncode, r.stderr[-300:], len(rs), ev[:2]))
    logs = [LogArchive.find(pool, x["attempt"]) for x in rs[::60]]
    c("... its log kept, packed", all(len(g) == 1 and g[0][1] == "finished" and f"hello from {x['problem']} " in g[0][2] and g[0][2].startswith("$ ") for g, x in zip(logs, rs[::60])), logs[:1])
    took = {x["attempt"]: float(x["wall_time"]) for x in rs}
    live = [took[f.read_text().split()[2]] for f in pool.path("live.d").rglob("*.log")]
    c("... a solve that ends at once has no live output on the disk", min(live, default=1) > 0.3, live)
    old = threading.active_count()
    c("... nothing is left running", not solving(pool) and threading.active_count() == old, solving(pool))

    cores = os.sched_getaffinity(0)
    if len(cores) >= 4:
        pool = a_pool(tmp, "pin", ["p"], 24)
        cli("run", pool.root, "--cores", 2, "--quiet", env={"QUICK": "0.1"})
        on = {next(ln.split(":")[1].strip() for ln in LogArchive.find(pool, x["attempt"])[0][2].splitlines() if ln.startswith("Cpus_allowed_list")) for x in rows(pool)}
        c("each solve runs on a core of its own", len(on) == 2 and all(x.isdigit() for x in on), on)

    pool = a_pool(tmp, "live", ["slow1", "q"], 1)
    p, _ = started(pool, "--cores", 1, "--pin", "none", env={"SLOW": "4", "QUICK": "0"})
    live = lambda: next((f.read_text() for f in pool.path("live.d").rglob("*.log") if "slow1" in f.read_text()), "")
    ok = wait_for(lambda: "hello from slow1" in live(), 4)
    c("the live output of a solve that takes longer is there while it runs", ok and live().startswith("# attempt ") and "# ---" not in live(), live())
    p.wait(30)
    c("... and says how it ended", "# --- solved" in live(), live()[-80:])


def dying(c, tmp: Path) -> None:
    pool = a_pool(tmp, "lost", ["a", "b"], 60)
    p, kids = started(pool, "--cores", 24, "--pin", "none", env={"QUICK": "0.3"})
    had = len(kids)
    os.kill(kids[0], signal.SIGKILL)
    p.wait(60)
    rs, errs = rows(pool), [e for e in read_events(pool) if e["event"] == "solve-error"]
    c("a launcher that dies is replaced: what it ran is run again, every solve counts once", had == 3 and p.returncode == 0 and len(rs) == len({x["attempt"] for x in rs}) == 120
      and 1 <= len(errs) <= 8 and all(e["error"] == ENDED for e in errs), (had, p.returncode, len(rs), errs[:2]))

    pool = a_pool(tmp, "dead", ["slow1", "slow2"], 20)
    p, kids = started(pool, "--cores", 16, "--pin", "none")
    wait_for(lambda: len(solving(pool)) >= 16, 10)
    was = solving(pool)
    p.send_signal(signal.SIGKILL)
    p.wait()
    c("a runner that is killed (kill -9) takes its launchers and the solves with it", len(kids) == 2 and len(was) >= 16 and all(gone(x) for x in kids + was), (kids, len(was), solving(pool)))

    pool = a_pool(tmp, "term", ["slow1", "slow2"], 20)
    p, kids = started(pool, "--cores", 16, "--pin", "none")
    wait_for(lambda: len(solving(pool)) >= 16, 10)
    was, t = solving(pool), time.time()
    for x in [p.pid, *kids, *was[:4]]:                       # (as PBS does at the walltime: everything of the job)
        os.kill(x, signal.SIGTERM)
    p.wait(30)
    t = time.time() - t
    idx = "".join(f.read_text() for f in pool.path("logs.d").glob("*.idx"))
    c("SIGTERM to all of a job's processes: it leaves soon, records nothing, keeps what was printed", t < 8 and not rows(pool) and idx.count("\tinterrupted") >= 12 and all(gone(x) for x in kids + was)
      and [e.get("reason") for e in read_events(pool) if e["event"] == "exited"] == ["sigterm"], (round(t, 1), len(rows(pool)), idx.count("interrupted")))

    pool = a_pool(tmp, "cursed", ["slow1", "slow2"], 20)
    p, kids = started(pool, "--cores", 8, "--pin", "none")
    for _ in range(40):
        for x in [int(x) for x in subprocess.run(["pgrep", "-P", str(p.pid)], capture_output=True, text=True).stdout.split()]:
            os.kill(x, signal.SIGKILL)
        if p.poll() is not None:
            break
        time.sleep(0.2)
    err = [e.get("error", "") for e in read_events(pool) if e["event"] == "error"]
    left = [e.get("reason") for e in read_events(pool) if e["event"] == "exited"]
    c("launchers that keep dying: the runner leaves, saying so", p.poll() == 2 and any("keep ending" in x for x in err) and left == ["error"], (p.poll(), err, left))
    for x in solving(pool):
        os.kill(x, signal.SIGKILL)


def cost(c, tmp: Path) -> None:
    """What the runner itself does for a solve: choose it, hand it out, record it."""
    pool = a_pool(tmp, "cost", ["a"], 12_000)                # (more than 5,000: its configurations are in a file)
    code = """
import os, sys, time
from tres.core import dispatch
from tres.core.pool import Pool, row_text
class Fake:
    n, broken = 1, False
    def __init__(self, *a): self.jobs = []
    def submit(self, job): self.jobs.append(job)
    def collect(self, timeout):
        out, self.jobs = [(j["no"], "solved", row_text({**j["ids"], "category": "solved"}), b"x" * 800, None) for j in self.jobs], []
        return out
    def close(self): pass
dispatch.Launchers = Fake
r = dispatch.Runner(Pool(sys.argv[1]), cores=127, pin=False, verbose=False)
t = time.process_time()
code = r.run()
print(code, r.started, 1000 * (time.process_time() - t) / r.started)
"""
    r = subprocess.run([sys.executable, "-c", code, str(pool.root)], cwd=REPO, capture_output=True, text=True, timeout=120)
    out = (r.stdout or "0 0 99").split()
    c("choosing, handing out and recording a solve takes under 0.4 ms (12,000 of them, 127 cores)", out[:2] == ["0", "12000"] and float(out[2]) < 0.4 and len(rows(pool)) == 12_000, (out, r.stderr[-300:]))


if __name__ == "__main__":
    main_for(run)
