"""Checks of launching UNO (tres/core/uno_runner.py, tres/core/launch.py): python -m tres.ui.tests.run --only launch"""
from __future__ import annotations

import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

from tres.core import local_uno, uno_runner
from tres.core.launch import ENDED, Gate
from tres.core.pool import LogArchive, Pool, read_events, read_statuses
from tres.core.tests.check_pool import REPO, cli, make_problems, rows, start_runner, wait_for
from tres.core.uno_runner import run_uno
from tres.core.utils import select_uno_bin
from tres.ui.tests.common import Checks, main_for


def run(ctx) -> Checks:
    c = Checks("launch")
    with tempfile.TemporaryDirectory(prefix="tres-launch-", ignore_cleanup_errors=True) as tmp:
        tmp = Path(tmp)
        one_solve(c, tmp)
        launchers(c, tmp)
        gate(c, tmp)
        dying(c, tmp)
        cost(c, tmp)
        near(c, tmp)
        tracked(c, tmp)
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

    seen: list = []
    r = run_uno(nl, uno_bin=script(tmp / "t", 'printf "a\\nb"\nsleep 0.1\nprintf "\\303"\nsleep 0.1\nprintf "\\251c\\n"\n' + ended), on_text=seen.append, capture_stdout=True)
    c("... or in the pieces it comes in", "".join(seen) == r.stdout and seen[0] == "a\nb" and "éc\n" in "".join(seen) and len(seen) >= 2, seen)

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


LOCKED = """#!/usr/bin/env python3
# A stand-in that queues, as it starts, for something all of them need for 3 ms: the more start at once, the longer.
import fcntl, os, sys, time
if len(sys.argv) == 1:
    print("Uno 2.9.3")
    sys.exit()
fd = os.open(os.environ["QUEUE"], os.O_RDWR | os.O_CREAT)
while True:
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        break
    except BlockingIOError:
        time.sleep(0.001)
time.sleep(0.003)
os.close(fd)
print("Optimization status: Success\\nSolution status: Feasible KKT point", flush=True)
"""


def gate(c, tmp: Path) -> None:
    """How many solves may be starting at a time (tres.core.launch.Gate)."""
    def tokens(g):
        """How many may start, with none starting now."""
        os.set_blocking(g.r, False)
        n = len(os.read(g.r, 1000))
        for _ in range(n):
            g.leave()
        n = len(os.read(g.r, 1000))
        os.write(g.w, b"." * n)
        return n

    def after(steps, waits, queued=0.01, cores=127):
        """The widths, where a start waits `waits(how many start at a time)` times."""
        g, out, no = Gate(cores), [], 0
        for _ in range(steps):
            for _ in range(50):
                no += 1
                g.last = no
                g.note(no, waits(g.width), queued)
            g.at -= 2
            g.step()
            out.append(g.width)
        n = tokens(g), g.width
        g.set(3)
        low = tokens(g)
        g.set(5)
        g.set(2)
        g.set(6)
        n = (*n, low, tokens(g))
        g.close()
        return out, n
    free, n1 = after(8, lambda w: 1)
    queue_, n2 = after(60, lambda w: 1 if w <= 10 else 30 * (w - 10))
    idle, _ = after(8, lambda w: 1, queued=0.0)
    few, _ = after(8, lambda w: 900, cores=2)
    c("where programs start unhindered, all cores may be starting one within a few steps", free[:5] == [16, 32, 64, 127, 127] and n1 == (127, 127, 3, 6), (free, n1))
    c("... where they queue, about as many as start without; what was too many is not soon tried again", set(queue_[8:]) <= set(range(7, 13)) and max(queue_) == 16 and n2[0] == n2[1] and n2[2:] == (3, 6)
      and queue_[-20:] == [queue_[-1]] * 20, (queue_[:12], queue_[-24:], n2))
    c("... no more than are wanted; never none", idle == [8] * 8 and few == [2] * 8, (idle, few))

    uno = tmp / "locked"
    uno.write_text(LOCKED)
    uno.chmod(0o755)
    pool = Pool.init(tmp / "gated", uno_bin=str(uno), seed=1)
    pool.add_request(make_problems(tmp / "pr-gated", ["q"]), [(None, {"preset": "ipopt", "max_iterations": 1000 + i}) for i in range(1500)], tags=["t"])
    cli("run", pool.root, "--cores", 64, "--quiet", "--pin", "none", env={"QUEUE": str(tmp / "queue")})
    rs, ev = rows(pool), [e for e in read_events(pool) if e["event"] == "exited"]
    wall = sorted(float(x["wall_time"]) for x in rs)
    c("a runner with 64 cores whose solves queue as they start: few start at a time, so that they take about as long as alone", len(rs) == 1500 and len(ev) == 1
      and 4 <= ev[0]["starting_at_a_time"] <= 24 and wall[len(wall) // 2] < 0.15, (len(rs), ev, wall[len(wall) // 2] if wall else None))
    begun: list = []
    quiet = script(tmp / "quiet", 'sleep 0.3\necho "Optimization status: Success"\n')
    t0 = time.perf_counter()
    run_uno(pool.path("pool.json"), uno_bin=quiet, on_begun=lambda: begun.append(time.perf_counter() - t0))
    run_uno(pool.path("pool.json"), uno_bin=script(tmp / "brief", "exit 3\n"), on_begun=lambda: begun.append(-1))
    c("a solve that sleeps before it prints keeps its place as a starting one until then", len(begun) == 2 and 0.28 < begun[0] < 1 and begun[1] == -1, begun)
    begun, slow = [], []
    busy = script(tmp / "busy", 'i=0\nwhile [ $i -lt 1500000 ]; do i=$((i+1)); done\necho "Optimization status: Success"\n')
    t0 = time.perf_counter()
    r = run_uno(pool.path("pool.json"), uno_bin=busy, on_begun=lambda: begun.append(time.perf_counter() - t0), on_slow=lambda n: slow.append((time.perf_counter() - t0, n)))
    c("... one that computes has started; how often it waited is told after half a second", len(begun) == 1 and 0.02 < begun[0] < 0.4 < r.wall_time and (r.wall_time < 0.5 or len(slow) == 1 and 0.45 < slow[0][0] < 0.8 and slow[0][1] == r.waits < 30), (begun, slow, r.wall_time, r.waits))


def dying(c, tmp: Path) -> None:
    pool = a_pool(tmp, "lost", ["a", "b"], 60)
    p, kids = started(pool, "--cores", 24, "--pin", "none", env={"QUICK": "0.3"})
    had = len(kids)
    os.kill(kids[0], signal.SIGKILL)
    p.wait(60)
    rs, errs = rows(pool), [e for e in read_events(pool) if e["event"] == "solve-error"]
    c("a launcher that dies is replaced: what it ran is run again, every solve counts once", had == 3 and p.returncode == 0 and len(rs) == len({x["attempt"] for x in rs}) == 120
      and 1 <= len(errs) <= 8 and all(e["error"] == ENDED for e in errs), (had, p.returncode, len(rs), errs[:2]))

    pool = a_pool(tmp, "stray", ["slow1", "slow2"], 8)
    p, kids = started(pool, "--cores", 8, "--pin", "none")
    wait_for(lambda: len(solving(pool)) >= 8, 10)
    was = solving(pool)
    os.kill(kids[0], signal.SIGKILL)
    c("... its solves are killed, so that they do not run beside their replacements", len(was) >= 8 and all(gone(x, 3) for x in was) and wait_for(lambda: len(solving(pool)) >= 8, 10), (len(was), len(solving(pool))))
    p.send_signal(signal.SIGTERM)
    p.wait(30)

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

    pool, late = a_pool(tmp, "twice", ["a", "b"], 4000), 0
    for _ in range(6):
        p, _ = started(pool, "--cores", 4, "--pin", "none")
        for i in range(8):                                   # (as `timeout` does: several signals at once)
            os.kill(p.pid, signal.SIGTERM)
            t = time.perf_counter()
            while time.perf_counter() - t < 3e-6 * i:
                pass
        try:
            p.wait(10)
        except subprocess.TimeoutExpired:
            late += 1
            p.kill()
            p.wait()
    c("SIGTERM several times at once: the runner leaves all the same", not late, f"{late} of 6 hung")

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
    c("... and no solve of theirs is left", all(gone(x, 3) for x in solving(pool)), solving(pool))


def near(c, tmp: Path) -> None:
    """A runner that runs a copy of UNO (tres/core/local_uno.py)."""
    saved = {k: os.environ.get(k) for k in ("TRES_LOCAL_UNO", "TRES_LOCAL_DIR", "TMPDIR", "PBS_JOBID")}
    disk, here = local_uno.filesystem, tmp / "here"
    here.mkdir()
    try:
        local_uno.filesystem = lambda p: "gpfs" if str(p).startswith("/lcrc") else "nfs4" if str(p) == "/var/tmp" else "fuse.sshfs" if str(p).startswith("/mnt") else "xfs"
        os.environ.pop("TRES_LOCAL_DIR", None)
        os.environ.update(TMPDIR=str(here), PBS_JOBID="1")
        pl = local_uno.places()
        os.environ.pop("PBS_JOBID")
        c("a copy is made from disks that machines share, to one of the machine's own (in a job: the job's folder)", [local_uno.shared(x) for x in ("/lcrc/x", "/mnt/x", "/home/x")] == [True, True, False]
          and pl[0] == here and Path("/var/tmp") not in pl and local_uno.places()[:1] == [Path("/tmp")], pl)
        c("... nothing is copied from one's own disk", local_uno.LocalUno().bring("/bin/sh", "x") == (None, None))
        local_uno.filesystem = disk
        os.environ.update(TRES_LOCAL_UNO="1", TRES_LOCAL_DIR=str(here))

        pool = a_pool(tmp, "odd", ["q"], 3)                  # (a script: what it loads cannot be told)
        cli("run", pool.root, "--cores", 1, "--quiet")
        ev = [e for e in read_events(pool) if e["event"].startswith("uno-")]
        c("an UNO that cannot be shown to be the same from a copy is run from where it is", len(rows(pool)) == 3 and [e["event"] for e in ev] == ["uno-copy-failed"] and "cannot be compared" in ev[0]["error"] and not list(here.iterdir()), ev)
        try:
            uno = select_uno_bin()
            nl = next(f for f in (REPO / "problems" / "HS_model").glob("hs07*.nl"))
        except (FileNotFoundError, StopIteration):
            return
        root = tmp / "opt"
        for d in ("bin", "lib"):
            shutil.copytree(Path(uno).resolve().parent.parent / d, root / d, ignore=shutil.ignore_patterns("*.a", "cmake")) if (Path(uno).resolve().parent.parent / d).is_dir() else None
        mine = str(root / "bin" / "uno_ampl")
        build = uno_runner.uno_build_id(mine)
        x = local_uno.LocalUno()
        got, said = x.bring(mine, build)
        two, _ = x.bring(mine, build)
        d = x.dir
        ok = got and two and got != two and d.stat().st_mode & 0o777 == 0o700 and run_uno(nl, uno_bin=got, time_limit=20).outcome == "solved"
        x.remove()
        c("a copy of the real UNO, in a folder only its user can read: the same program and libraries, and it solves", bool(ok) and said["mb"] > 1 and not d.exists(), (got, said))

        real, libs = local_uno._copy, [f for f in (root / "lib").iterdir() if ".so" in f.name]

        def spoilt(how):
            def copy(src, to):
                files = real(src, to)
                how(to, files)
                return files
            return copy
        why = []
        for how in ([lambda to, files: (to / "lib" / libs[0].name).write_bytes(b"x")] if libs else []) + [lambda to, files: (to / "bin" / "uno_ampl").chmod(0o600)] \
                + ([lambda to, files: ((to / "lib" / libs[0].name).unlink(), files.remove((libs[0], to / "lib" / libs[0].name)))] if libs else []):
            local_uno._copy = spoilt(how)
            x = local_uno.LocalUno()
            why.append((x.bring(mine, build), x.dir, list(here.iterdir())))
        local_uno._copy = real
        c("... one that is incomplete, cannot be run, or lacks a library is not used, nor left there", len(why) == (3 if libs else 1) and all(w[0][0] is None and w[0][1]["error"] and w[1] is None and not w[2] for w in why), why)

        def pool_of(name, n):
            p = Pool.init(tmp / name, uno_bin=mine, seed=1)
            p.add_request([nl], [(None, {"preset": "ipopt", "max_iterations": 1000 + i}) for i in range(n)], tags=["t"])
            return p
        pool = pool_of("near", 40)
        r = cli("run", pool.root, "--cores", 4, "--quiet", "--pin", "none")
        rs, ev = rows(pool), [e for e in read_events(pool) if e["event"].startswith("uno-")]
        log = LogArchive.find(pool, rs[0]["attempt"])[0][2] if rs else ""
        c("a runner runs the copy, says so, and deletes it as it leaves; rows and logs name the UNO it was made from", r.returncode == 0 and len(rs) == 40 and {x["category"] for x in rs} == {"solved"}
          and {x["uno_build"] for x in rs} == {build} and [e["event"] for e in ev] == ["uno-copied"] and log.startswith(f"$ {mine} ") and not list(here.iterdir()), (r.returncode, len(rs), ev, log[:80], list(here.iterdir())))

        pool = pool_of("near2", 3000)
        p, _ = started(pool, "--cores", 4, "--pin", "none")
        had = list(here.iterdir())
        shutil.rmtree(had[0])                                # (a cleaner of /tmp)
        n = len(rows(pool))
        wait_for(lambda: len(rows(pool)) > n + 300, 20)
        ok = len(rows(pool)) > n + 300 and {x["category"] for x in rows(pool)} == {"solved"}
        p.send_signal(signal.SIGTERM)
        p.wait(30)
        c("... if the copy disappears, the original is run", len(had) == 1 and ok, (had, n, len(rows(pool))))
        p, _ = started(pool, "--cores", 4, "--pin", "none")
        had = list(here.iterdir())
        p.send_signal(signal.SIGKILL)
        p.wait()
        c("... a runner that is killed leaves none either", len(had) == 1 and wait_for(lambda: not list(here.iterdir()), 5), (had, list(here.iterdir())))
        n = len(rows(pool))
        p = start_runner(pool.root, "--cores", 4, "--pin", "none")
        wait_for(lambda: len(rows(pool)) > n, 20, 0.05)
        had, kids = list(here.iterdir()), [int(x) for x in subprocess.run(["pgrep", "-P", str(p.pid)], capture_output=True, text=True).stdout.split()]
        for k in [*kids, p.pid]:
            os.kill(k, signal.SIGSTOP)
        for k in [*kids, p.pid]:
            os.kill(k, signal.SIGKILL)
        p.wait()
        other = here / f"tres-uno-{os.getpid()}-{local_uno._born(os.getpid())}-alive"
        other.mkdir()
        n = len(had), len(list(here.iterdir()))
        cli("run", pool.root, "--cores", 2, "--quiet", "--pin", "none", "--max-solves", 20)
        c("... what was left when all its processes were killed at once, the next runner deletes; not that of one at work", n == (1, 2) and list(here.iterdir()) == [other], (n, list(here.iterdir())))
    finally:
        local_uno.filesystem = disk
        for k, v in saved.items():
            os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v)


SEEN = """if [ $# -eq 0 ]; then echo "Uno 2.9.3"; exit; fi
[ "${QUICK:-0}" = 0 ] || sleep $QUICK
x=
while read -r a b c d e f; do case $f in *libxalt*|*libother*) case " $x " in *" $f "*) ;; *) x="$x $f";; esac;; esac; done < /proc/$$/maps
echo "loaded$x"
echo "Optimization status: Success"
echo "Solution status: Feasible KKT point"
"""


def tracked(c, tmp: Path) -> None:
    """XALT's library from a copy (tres.core.local_uno.LocalUno.bring_xalt): here another library under its name."""
    lib = next((f for n, f in sorted(local_uno.libraries(sys.executable).items()) if f and n.startswith(("libm.", "libz.", "libutil.", "libdl."))), None)
    if lib is None:
        return
    keys = ("TRES_LOCAL_XALT", "TRES_LOCAL_UNO", "TRES_LOCAL_DIR", "LD_PRELOAD", "QUICK")
    saved, disk, here, site = {k: os.environ.get(k) for k in keys}, local_uno.filesystem, tmp / "xhere", tmp / "site"
    for d in (here, site):
        d.mkdir()
    theirs, other = site / "libxalt_init.so", site / "libother.so"
    for f in (theirs, other):
        shutil.copy(lib, f)
    given = saved["LD_PRELOAD"]                              # (on Improv the real one: it stays)
    was = ":".join([*([given] if given else []), f"{theirs} {other}"])
    os.environ.update(LD_PRELOAD=was, TRES_LOCAL_DIR=str(here))
    os.environ.pop("TRES_LOCAL_XALT", None)

    def brought(**env):
        os.environ.update(env)
        x = local_uno.LocalUno()
        try:
            return x.bring_xalt(), x.dir and x.dir.is_dir(), [f.read_bytes() == theirs.read_bytes() for f in here.rglob("libxalt_init.so")]
        finally:
            x.remove()
            for k in env:
                os.environ.pop(k)

    def seen(pool):
        """What each solve loaded."""
        return {x["attempt"]: next((ln.split()[1:] for ln in LogArchive.find(pool, x["attempt"])[0][2].splitlines() if ln.startswith("loaded")), None) for x in rows(pool)}

    def pool_of(name, n, **kw):
        p = Pool.init(tmp / name, uno_bin=script(tmp / f"uno-{name}", SEEN), seed=1)
        p.add_request(make_problems(tmp / f"pr-{name}", ["q"]), [(None, {"preset": "ipopt", "max_iterations": 1000 + i}) for i in range(n)], tags=["t"], **kw)
        return p
    try:
        local_uno.filesystem = lambda p: "gpfs" if str(p).startswith(str(site)) else "xfs"
        (x, said), there, same = brought()
        parts = re.split("[: ]", x.preload) if x else []
        c("XALT's library on a shared disk: solves load a copy of it, byte for byte; whatever else is preloaded stays, in its order", x is not None and there and len(parts) == len(re.split("[: ]", was)) and len(x.files) == 1
          and parts[-2] == x.files[0] and parts[-2].startswith(str(here)) and os.path.basename(parts[-2]) == "libxalt_init.so" and parts[-1] == str(other) and x.was == was and same == [True] and said["files"] == x.files, (x, said))
        c("... its own disk, switched off, another library, none: as ever", brought(TRES_LOCAL_XALT="0")[0] == (None, None))
        local_uno.filesystem = lambda p: "xfs"
        ok = brought()[0] == (None, None)
        os.environ["LD_PRELOAD"] = str(other)
        local_uno.filesystem = lambda p: "gpfs" if str(p).startswith(str(site)) else "xfs"
        ok = ok and brought()[0] == (None, None)
        os.environ.pop("LD_PRELOAD")
        ok = ok and brought()[0] == (None, None)
        os.environ["LD_PRELOAD"] = f"{site}/libxalt_gone.so libxalt_init.so"
        ok = ok and brought()[0] == (None, None)
        os.environ["LD_PRELOAD"] = was
        c("... (also where it lies on a disk of the machine's own, or is not a file)", ok)
        copy2, loads = shutil.copy2, local_uno.loads
        shutil.copy2 = lambda a, b: Path(b).write_bytes(Path(a).read_bytes()[:-9])
        cut = brought()
        shutil.copy2 = copy2
        local_uno.loads = lambda x: loads(x._replace(files=[f"{x.files[0]}.not"]))
        bad = brought()
        local_uno.loads = loads
        theirs.write_text("not a library")
        junk = brought()
        shutil.copy(lib, theirs)
        c("... a copy that is not whole, or cannot be loaded, is not used, nor left there", all(z[0][0] is None and z[0][1]["error"] and not z[1] for z in (cut, bad, junk)) and not list(here.iterdir()), (cut, bad, junk))
        local_uno.filesystem = disk

        os.environ["TRES_LOCAL_XALT"] = "1"
        pool = pool_of("xalt", 60)
        pool.add_request(make_problems(tmp / "pr-xalt2", ["r"]), [(None, {"preset": "ipopt"})], tags=["two"], threads=2)
        r = cli("run", pool.root, "--cores", 12, "--quiet", "--pin", "none")
        got, ev = seen(pool), [e for e in read_events(pool) if e["event"].startswith("xalt")]
        mine = {f for x in got.values() for f in x or () if f.startswith(str(here)) and f.endswith("/libxalt_init.so")}
        c("a runner's solves all load the copy, those with several threads too; it says so, and deletes it as it leaves", r.returncode == 0 and len(got) == 61 and len(mine) >= 1 and [e["event"] for e in ev] == ["xalt-copied"]
          and all(x and str(theirs) not in x and str(other) in x and mine & set(x) for x in got.values()) and not list(here.iterdir()), (r.returncode, len(got), list(got.values())[:2], ev))

        pool = pool_of("xgone", 4000)
        p, kids = started(pool, "--cores", 4, "--pin", "none", env={"QUICK": "0.02"})
        env = [Path(f"/proc/{k}/environ").read_bytes().decode().split("\0") for k in (p.pid, *kids)]
        c("... the runner's own processes do not", all(f"LD_PRELOAD={was}" in e for e in env), [[x for x in e if x.startswith("LD_PRELOAD")] for e in env])
        wait_for(lambda: len(rows(pool)) > 60, 20)
        shutil.rmtree(next(here.iterdir()))
        time.sleep(0.3)
        n = len(rows(pool))
        wait_for(lambda: len(rows(pool)) > n + 80, 20)
        p.send_signal(signal.SIGTERM)
        p.wait(30)
        ids = [x["attempt"] for x in rows(pool)]
        got = seen(pool)
        before, after = [got[a] for a in ids[:40]], [got[a] for a in ids[n + 8:]]
        c("if the copy disappears, the solves after that load the original: none goes without", len(after) > 40 and all(x and str(theirs) not in x and any("xhere" in f for f in x) for x in before) and all(x and str(theirs) in x for x in after),
          (len(after), before[:1], [x for x in after if not x or str(theirs) not in x][:2]))
        os.environ["TRES_LOCAL_XALT"] = "0"
        pool = pool_of("xoff", 8)
        cli("run", pool.root, "--cores", 2, "--quiet", "--pin", "none")
        got = seen(pool)
        c("TRES_LOCAL_XALT=0 leaves everything as it is", len(got) == 8 and all(x and str(theirs) in x for x in got.values()) and not [e for e in read_events(pool) if e["event"].startswith("xalt")], list(got.values())[:1])
    finally:
        local_uno.filesystem = disk
        for k, v in saved.items():
            os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v)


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
