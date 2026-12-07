"""The processes of a runner that run UNO.

A runner (tres.core.dispatch) chooses the solves and writes the pool's files. One process that also launched
them, read their output and packed their logs could not keep a node's cores busy with short solves (Improv,
2026-12-07: 310 a second, 3% of 127 cores busy), so a runner has a few launchers, one for every PER_LAUNCHER cores: forked as it
starts, each with a thread per core. Over a socket one gets jobs, and sends back what came of each, ready to
be written: the row of the results file, and the packed log.

Only so many solves may be *starting* at a time (Gate), while all cores may be solving.

A launcher also writes the live output of its solves (live.d/<runner>/slot-NN.log), unless they end at once.
It ends with its runner, however that ends: the socket closes, and it kills the solves it runs. A launcher that
dies is replaced; its solves stay pending. Signals are the runner's business. Stdlib only.
"""
from __future__ import annotations

import ctypes
import gzip
import os
import pickle
import queue
import select
import shutil
import signal
import socket
import statistics
import struct
import sys
import threading
import time
import traceback
from pathlib import Path

from .pool import LiveSlot, Pool, PoolError, iso, row_text
from .solving import result_fields
from .uno_runner import kill_running, run_uno

PER_LAUNCHER = 8          # cores
MOST = 32                 # launchers
POKE_S = 0.5              # how often live output that waits is written
PER_SOLVE_ENV = {"OPENBLAS_NUM_THREADS": "1", "OMP_CANCELLATION": "TRUE"}
GZIP = 6                  # how hard logs are packed: 9 took 2 ms a solve, 6 takes 0.3 and is 6% larger
DIE_MAX = 5               # launchers that die within a minute: something is wrong
ENDED = "the process that ran it ended"


def how_many(cores: int) -> int:
    return min(MOST, -(-cores // PER_LAUNCHER))


def _frame(x) -> bytes:
    data = pickle.dumps(x, 5)
    return struct.pack("<I", len(data)) + data


class _Frames:
    """What arrives on a socket, put together again."""

    def __init__(self):
        self.buf = b""

    def take(self, data: bytes) -> list:
        buf, at, out = self.buf + data, 0, []
        while len(buf) - at >= 4:
            n = struct.unpack_from("<I", buf, at)[0]
            if len(buf) - at - 4 < n:
                break
            out.append(pickle.loads(memoryview(buf)[at + 4:at + 4 + n]))
            at += 4 + n
        self.buf = buf[at:]
        return out


class Gate:
    """How many of a runner's solves may be starting (being loaded) at a time.

    Starting too many programs at once can make all of them slow: on Improv every program loads a library
    of the site's (XALT) from the shared disk, and those that do so at the same moment queue for it. Solves of 11 ms: 1,300 a
    second with 8 starting at a time, 63 with 120, each then taking 1.8 s, and 60 ms of CPU instead of 5, which
    falsifies what is measured. So it begins with a few, allows more as long as they start unhindered, and fewer when they do
    not: when most of them had to wait for something more than WAITS times (one or two is usual). What was too many is tried
    again only after AGAIN_S. A solve keeps its place until it has been loaded, however long that takes: handing it on
    after 25 ms let in ever more on Improv, and it never recovered.

    The right to start is a byte in a pipe all launchers share: to start is to read one, to have started is to write
    it back; unless there is a byte in a second pipe, to be taken instead: how the runner takes one away (it cannot
    read it from the first itself: there the next solve waits already). One lost with a launcher that died is made up for."""

    FIRST, LEAST = 8, 4
    WAITS = 30
    SAMPLE = 20           # solves to judge by
    AGAIN_S = 30.0

    def __init__(self, cores: int):
        self.cores, self.width = cores, min(cores, self.FIRST)
        self.r, self.w = os.pipe()
        self.less_r, self.less_w = os.pipe()
        os.set_blocking(self.less_r, False)
        os.write(self.w, b"." * self.width)
        self.growing = True                               # doubling, until it was too many once
        self.most, self.most_at = cores, 0.0              # how many may be tried; since when
        self.after = self.last = 0                        # judged by the solves after this one; the last one handed out
        self.seen: list = []                              # (waits, seconds before it could start) of these
        self.at = time.monotonic()

    # in a launcher
    def enter(self) -> float:
        t = time.monotonic()
        os.read(self.r, 1)
        return time.monotonic() - t

    def leave(self) -> None:
        if not self._less(1):
            os.write(self.w, b".")

    def _less(self, n: int) -> int:
        """Take up to n bytes from the second pipe; how many there were."""
        try:
            return len(os.read(self.less_r, n)) if n else 0
        except BlockingIOError:
            return 0

    # in the runner
    def note(self, no: int, waits: int | None, queued: float) -> None:
        if waits is not None and no > self.after:
            self.seen.append((waits, queued))

    def step(self) -> None:
        """Now and then: more or fewer."""
        now = time.monotonic()
        if len(self.seen) < self.SAMPLE or now - self.at < (0.25 if self.growing else 1.0):
            return
        waits, queued = (statistics.median(x) for x in zip(*self.seen))
        if waits > self.WAITS:
            least = min(self.LEAST, self.cores)
            self.most, self.most_at = max(least, self.width - 1), now
            self.set(max(least, int((0.5 if self.growing else 0.7) * self.width)))
            self.growing = False
        elif queued > 0.0005:                             # most had to wait for their turn
            if now - self.most_at > self.AGAIN_S and self.width >= self.most:
                self.most, self.most_at = min(self.cores, self.most + 1), now
            self.set(min(self.most, 2 * self.width if self.growing else self.width + 1))
        self.seen, self.at = [], now

    def set(self, width: int) -> None:
        more, self.width = width - self.width, width
        if more:
            self.after = self.last
        if more > 0:
            self.add(more)
        elif more:
            os.write(self.less_w, b"." * -more)

    def add(self, n: int) -> None:
        n -= self._less(n)                                # (some may still have to be taken away)
        if n:
            os.write(self.w, b"." * n)

    def close(self) -> None:
        for fd in (self.r, self.w, self.less_r, self.less_w) if self.w is not None else ():
            os.close(fd)
        self.w = None


# --------------------------------------------------------------------------- #
# In a launcher
# --------------------------------------------------------------------------- #
class _Launcher:
    def __init__(self, sock, pool: Pool, slots: list, node: str, job: str, gate: Gate, xalt=None):
        self.sock, self.pool, self.gate, self.xalt = sock, pool, gate, xalt
        self.live = {i: LiveSlot(pool, i, node, job) for i in slots}
        self.jobs: queue.SimpleQueue = queue.SimpleQueue()
        self.lock = threading.Lock()
        self.killed = False

    def serve(self) -> None:
        for s in (signal.SIGTERM, signal.SIGINT, signal.SIGUSR1):
            signal.signal(s, lambda *_: None)             # (a handler, not SIG_IGN: UNO would inherit that)
        os.environ.update({**PER_SOLVE_ENV, "OMP_NUM_THREADS": "1"})      # nearly every solve's: so it costs nothing
        if self.xalt is not None:
            os.environ["LD_PRELOAD"] = self.xalt.preload  # (a launcher starts nothing but solves)
        for _ in self.live:
            threading.Thread(target=self.work, daemon=True).start()
        frames = _Frames()
        while True:
            ready = select.select([self.sock], [], [], POKE_S)[0]
            for x in self.live.values():
                x.poke()
            if ready:
                try:
                    data = self.sock.recv(1 << 18)
                except OSError:
                    data = b""
                if not data:                              # the runner has gone
                    return
                for job in frames.take(data):
                    if job is None:
                        self.killed = True
                        kill_running()
                    else:
                        self.jobs.put(job)

    def work(self) -> None:
        while True:
            job = self.jobs.get()
            try:
                self.send((job["no"], *self.solve(job)))
            except OSError:                               # the runner has gone: serve() sees that too
                return

    def send(self, x) -> None:
        data = _frame(x)
        with self.lock:
            self.sock.sendall(data)

    def solve(self, job: dict):
        """-> (outcome, row, packed log, None, how often it waited, seconds before it could start), or, if it
        failed inside TRES, (None, None, None, why, None, 0)."""
        live, cpus = self.live[job["slot"]], job["cpus"]
        starting, queued, tells = True, self.gate.enter(), job["threads"] == 1
        live.start(job["head"])

        def on_start(pid):
            if cpus:
                os.sched_setaffinity(pid, cpus)

        def on_begun():
            nonlocal starting
            if starting:
                starting = False
                self.gate.leave()

        def on_slow(waits):
            nonlocal tells
            if tells:
                tells = False
                self.send((job["no"], waits, queued))     # now: it may take long
        try:
            if self.killed:
                raise RuntimeError("the runner is leaving")
            if self.xalt is not None and not all(map(os.path.exists, self.xalt.files)):
                os.environ["LD_PRELOAD"] = self.xalt.was  # the copy has gone: not without it
                self.xalt = None
            res = None
            for uno in (job["copy"], job["uno"]):
                if uno and os.path.exists(uno):           # (run_uno would look for another)
                    try:
                        res = run_uno(job["path"], options=job["options"], preset=job["preset"], uno_bin=uno, time_limit=job["time_limit"],
                                      env=None if job["threads"] == 1 else {"OMP_NUM_THREADS": job["threads"]}, on_text=live.write, on_start=on_start, on_begun=on_begun, on_slow=on_slow, capture_stdout=True)
                    except OSError:
                        if uno == job["uno"]:
                            raise
                        continue
                    if uno == job["uno"] or res.returncode != 127:
                        break
                    res = None                            # (the copy, or a library of it, was just being deleted)
            if res is None:
                raise RuntimeError(f"UNO is not there any more: {job['uno']}")
            row = {**result_fields(res), **job["ids"], "finished": iso()}
            live.finish("interrupted" if self.killed else row["category"])
            log = gzip.compress(("$ " + " ".join([job["uno"], *(res.cmd or [])[1:]]) + "\n\n" + (res.stdout or "")).encode("utf-8", "replace"), GZIP)
            return row["category"], row_text(row), log, None, res.waits if tells else None, queued
        except Exception as exc:                          # an internal error
            live.finish(f"error {exc}")
            return None, None, None, f"{exc}"[:200] or type(exc).__name__, None, 0.0
        finally:
            on_begun()


# --------------------------------------------------------------------------- #
# In the runner
# --------------------------------------------------------------------------- #
class _Process:
    def __init__(self, pid: int, sock):
        self.pid, self.sock, self.fd = pid, sock, sock.fileno()
        self.frames, self.jobs, self.out = _Frames(), set(), []


class Launchers:
    """A runner's launchers. submit() jobs, flush(), and collect() what came of them."""

    def __init__(self, pool: Pool, cores: int, node: str, job: str, n: int | None = None, folder=None, xalt=None):
        """folder: of the runner's own, to delete if it is killed; xalt: how solves load XALT (tres.core.local_uno)."""
        self.pool, self.node, self.job, self.folder, self.xalt = pool, node, job, folder, xalt
        self.n = max(1, min(cores, n or how_many(cores)))
        self.of = [i * self.n // cores for i in range(cores)]         # core slot -> its launcher
        self.procs: list = [None] * self.n
        self.died: list = []
        self.broken = False
        self.poll = select.poll()
        self.gate = Gate(cores)
        try:                                                          # what a launcher that dies was running becomes this process's
            ctypes.CDLL(None).prctl(36, 1, 0, 0, 0)                   # (PR_SET_CHILD_SUBREAPER)
        except (OSError, AttributeError):
            pass
        for k in range(self.n):
            self._start(k)

    def _start(self, k: int) -> None:
        ours, theirs = socket.socketpair()
        slots = [i for i, x in enumerate(self.of) if x == k]
        sys.stdout.flush()
        sys.stderr.flush()
        pid = os.fork()
        if pid == 0:
            try:
                ours.close()
                for p in self.procs:                                  # only the runner may hold the runner's ends
                    if p is not None:
                        p.sock.close()
                _Launcher(theirs, self.pool, slots, self.node, self.job, self.gate, self.xalt).serve()
                kill_running()                                        # the runner has gone
                if self.folder is not None:
                    shutil.rmtree(self.folder, ignore_errors=True)
            except BaseException:
                traceback.print_exc()
                sys.stderr.flush()
            finally:
                kill_running()
                os._exit(0)
        theirs.close()
        p = self.procs[k] = _Process(pid, ours)
        self.poll.register(p.fd, select.POLLIN)

    def submit(self, job: dict) -> None:
        """job: no (a number), slot (its first core slot), path, options, preset, uno (and copy: of it, to run instead),
        time_limit, threads, cpus, head (of its live output), ids (what its row says besides the outcome)."""
        p = self.procs[self.of[job["slot"]]]
        self.gate.last = job["no"]
        p.jobs.add(job["no"])
        p.out.append(_frame(job))

    def flush(self) -> None:
        for p in self.procs:
            if p is not None and p.out:
                data, p.out = b"".join(p.out), []
                try:
                    p.sock.sendall(data)
                except OSError:
                    pass                                              # it died: collect() sees that

    def collect(self, timeout: float) -> list:
        """(job's number, outcome, row, packed log, error) of the solves that ended, waiting for one if need be."""
        out: list = []
        self.flush()
        for fd, _ in self.poll.poll(1000 * timeout):
            k, p = next((k, p) for k, p in enumerate(self.procs) if p is not None and p.fd == fd)
            try:
                data = p.sock.recv(1 << 20)
            except OSError:
                data = b""
            if data:
                for *x, waits, queued in p.frames.take(data):
                    if len(x) > 1:                                    # it ended
                        p.jobs.discard(x[0])
                        out.append(x)
                    self.gate.note(x[0], waits, queued)
            else:
                out += [(no, None, None, None, ENDED) for no in sorted(p.jobs)]
                self.gate.add(self.of.count(k))                       # (as many as it can have had)
                self._replace(k)
        self.gate.step()
        return out

    def _replace(self, k: int) -> None:
        p = self.procs[k]
        self._forget(p)
        self._strays()
        now = time.monotonic()
        self.died = [t for t in self.died if now - t < 60] + [now]
        if len(self.died) > DIE_MAX:
            self.procs[k], self.broken = None, True
            raise PoolError(f"the processes that run solves keep ending ({len(self.died)} in a minute)")
        self._start(k)

    def _forget(self, p) -> None:
        self.poll.unregister(p.fd)
        p.sock.close()
        try:
            os.kill(p.pid, signal.SIGKILL)
            os.waitpid(p.pid, 0)
        except (ProcessLookupError, ChildProcessError):
            pass

    def _strays(self) -> None:
        """Kill the solves of a launcher that died."""
        ours = {p.pid for p in self.procs if p is not None}
        for x in os.listdir("/proc"):
            try:
                _, parent, _, session = Path("/proc", x, "stat").read_text().rsplit(")", 1)[1].split()[:4] if x.isdigit() else "-000"
                if int(parent) == os.getpid() and session == x and int(x) not in ours:       # (each solve is a session of its own)
                    os.killpg(int(x), signal.SIGKILL)
                    os.waitpid(int(x), 0)
            except (OSError, ValueError):
                continue

    def kill(self) -> None:
        """Kill the solves that run; collect() gives what they printed."""
        for p in self.procs:
            if p is not None:
                p.out.append(_frame(None))
        self.flush()
        self.gate.add(len(self.of))                                   # whoever waits for their turn: nothing starts any more

    def close(self) -> None:
        """End the launchers (and what they run)."""
        procs, self.procs = [p for p in self.procs if p is not None], []
        for p in procs:
            self.poll.unregister(p.fd)
            p.sock.close()
        end = time.monotonic() + 5.0
        for p in procs:
            try:
                while not os.waitpid(p.pid, os.WNOHANG)[0]:
                    if time.monotonic() > end:
                        os.kill(p.pid, signal.SIGKILL)
                    time.sleep(0.005)
                    time.sleep(0.005)
            except (ProcessLookupError, ChildProcessError):
                pass
        self.gate.close()
