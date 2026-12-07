#!/usr/bin/env python3
"""Drive the UNO solver (`uno_ampl`) from Python via subprocess.

One call solves one AMPL `.nl` file with a chosen configuration and returns a
structured `UnoResult`. A configuration is any mix of:
  * a preset          -> preset=<name>        (ipopt / filtersqp / funnelsqp / filterslp)
  * custom options    -> key=value ...        (the run-time-options / strategy blocks)
Custom options are placed after `preset=` on the command line, so they override
the preset -- matching UNO's own parse order.

UNO is treated as a read-only external dependency: it is invoked only through
its command-line options, never modified.

Locating the binary (via tres.core.utils.select_uno_bin): pass uno_bin=..., else
set the environment variable UNO_AMPL_BIN, else the project's UNO 2.9.3 install
(tres.core.utils.PREFERRED_UNO_BIN), else `uno_ampl` on PATH. When the resolved binary
lives in a self-contained UNO release layout (a sibling `deps/` directory next to
`lib/`, as in UNO's Julia-built release tarballs), the matching `lib/` and `deps/`
are prepended to `LD_LIBRARY_PATH` automatically. The 2.9.3 install needs none of
this (it finds `../lib/` via its rpath).

Timing -- three numbers per solve, because UNO changed what it reports:
  * `cpu_time`      UNO-printed `CPU time:` (2.8.0 and earlier; std::clock, i.e.
                    process CPU summed over threads). None on 2.9+.
  * `solve_time`    UNO-printed `Solve time:` (2.9+; wall clock of the solve only).
  * `proc_cpu_time` user+sys CPU of the uno_ampl process measured by the OS
                    (os.wait4), on every version; includes model read + start-up.
  `UnoResult.cpu_seconds` = `cpu_time` if printed, else `proc_cpu_time`.

Important behavior this module accounts for (verified against the UNO source):
  * `uno_ampl` returns exit code 0 even when a solve fails (iteration limit,
    evaluation error, ...). It returns 1 only on a setup/parse error, printing
    `uno_ampl failed with the following error: <msg>` to stdout. So the outcome
    is classified from the printed `Optimization status:`, not the return code.
  * UNO echoes the *actually composed* method as a banner, e.g.
    `Uno 2.8.0 (TR Fletcher-filter ... SQP method ...)`, or
    `Uno 2.8.0 (strategy combination not initialized)` for an invalid combo.
    That banner is captured in `UnoResult.banner` so callers can detect the
    silently-rewritten / invalid-combination cases.

CLI:
    python -m tres.core.uno_runner <problem.nl> --preset ipopt
    python -m tres.core.uno_runner <problem.nl> --option globalization_mechanism=LS \\
        --option hessian_model=exact --json

Library:
    from tres.core.uno_runner import run_uno            # or: from tres.core import run_uno
    res = run_uno("problems/CUTE/hs071/hs071.nl", preset="ipopt")
    print(res.outcome, res.objective, res.iterations)

Stdlib only -- installs nothing.
"""
from __future__ import annotations

import argparse
import codecs
import hashlib
import io
import json
import os
import re
import select
import signal
import subprocess
import sys
import threading
import time
from dataclasses import asdict, dataclass, field
from functools import lru_cache
from pathlib import Path

from .utils import select_uno_bin

# --------------------------------------------------------------------------- #
# Constants
# --------------------------------------------------------------------------- #
ENV_BIN = "UNO_AMPL_BIN"          # env var pointing at the uno_ampl binary

# Default per-problem UNO time budget (seconds). Passed to UNO as time_limit=
# and used to derive the subprocess watchdog when no explicit timeout is given.
DEFAULT_TIME_LIMIT = 20.0

# Closed sets of `Optimization status:` values (from UNO's OptimizationStatus).
_SOLVED_STATES = {"Success"}
# ("User interruption" is new in UNO 2.9.)
_BUDGET_STATES = {"Iteration limit", "Time limit", "User termination", "User interruption"}
_ERROR_STATES = {"Evaluation error", "Algorithmic error", "Unknown"}

# Outcome categories returned in UnoResult.outcome.
OUTCOME_SOLVED = "solved"     # converged (Optimization status: Success)
OUTCOME_BUDGET = "budget"     # ran out of iteration/time budget (valid config)
OUTCOME_ERROR = "error"       # solver-level failure on this instance
OUTCOME_FAILED = "failed"     # could not run: setup/parse error or no output
OUTCOME_TIMEOUT = "timeout"   # exceeded the wall-clock timeout

_NUM = r"([-+0-9.eEnaN]+)"    # tolerant numeric token (also matches nan/inf-ish)

# The composed-method banner, e.g. "Uno 2.8.0 (TR Fletcher-filter ... method)".
_RE_BANNER = re.compile(r"^Uno [\d.]+ \((?P<desc>.+)\)\s*$", re.MULTILINE)

# stdout label -> (regex, cast). Labels are matched as substrings so the
# box-drawing prefixes (┌ │ └) on the residual lines don't matter.
_FIELDS = {
    "optimization_status":      (r"Optimization status:\s*(.+)", str),
    "solution_status":          (r"Solution status:\s*(.+)", str),
    "objective":                (rf"Objective value:\s*{_NUM}", float),
    "primal_feasibility":       (rf"Primal feasibility:\s*{_NUM}", float),
    "stationarity_residual":    (rf"Stationarity residual:\s*{_NUM}", float),
    "complementarity_residual": (rf"Complementarity residual:\s*{_NUM}", float),
    "cpu_time":                 (rf"CPU time:\s*{_NUM}s", float),     # UNO <= 2.8
    "solve_time":               (rf"Solve time:\s*{_NUM}s", float),   # UNO >= 2.9 (wall)
    "iterations":               (r"Iterations:\s*(\d+)", int),
    "objective_evals":          (r"Objective evaluations:\s*(\d+)", int),
    "constraint_evals":         (r"Constraints evaluations:\s*(\d+)", int),
    "objective_gradient_evals": (r"Objective gradient evaluations:\s*(\d+)", int),
    "jacobian_evals":           (r"Jacobian evaluations:\s*(\d+)", int),
    "hessian_evals":            (r"Hessian evaluations:\s*(\d+)", int),
    "subproblems":              (r"Number of subproblems solved:\s*(\d+)", int),
}
# UNO's stdout line on a setup/parse failure (exit code 1).
_SETUP_ERROR_RE = r"uno_ampl failed with the following error:\s*(.+)"
# UNO's message when it refuses an option combination at initialization (it then
# prints the banner "strategy combination not initialized" and exits 0).
_INIT_ERROR_RE = r"An error occurred during the initialization:\s*(.+)"


# --------------------------------------------------------------------------- #
# Result type
# --------------------------------------------------------------------------- #
@dataclass
class UnoResult:
    """Parsed outcome of a single `uno_ampl` run."""
    outcome: str
    optimization_status: str | None = None
    solution_status: str | None = None
    objective: float | None = None
    primal_feasibility: float | None = None
    stationarity_residual: float | None = None
    complementarity_residual: float | None = None
    cpu_time: float | None = None         # UNO-printed "CPU time:" (UNO <= 2.8)
    solve_time: float | None = None       # UNO-printed "Solve time:" (UNO >= 2.9, wall)
    proc_cpu_time: float | None = None    # OS-measured user+sys CPU of uno_ampl
    iterations: int | None = None
    objective_evals: int | None = None
    constraint_evals: int | None = None
    objective_gradient_evals: int | None = None
    jacobian_evals: int | None = None
    hessian_evals: int | None = None
    subproblems: int | None = None
    returncode: int | None = None
    timed_out: bool = False
    error: str | None = None
    solution_file: str | None = None
    problem: str | None = None            # .nl stem, for convenience in sweeps
    wall_time: float | None = None        # wall-clock seconds around the subprocess
    waits: int | None = None              # how often the process waited for something, early on
    banner: str | None = None             # composed-method description UNO printed
    options: dict = field(default_factory=dict)
    cmd: list = field(default_factory=list)
    stdout: str | None = None

    @property
    def ok(self) -> bool:
        """True if UNO ran and produced a result (solved or hit a budget)."""
        return self.outcome in (OUTCOME_SOLVED, OUTCOME_BUDGET)

    @property
    def cpu_seconds(self) -> float | None:
        """CPU seconds for this solve on any UNO version: UNO's own `CPU time:` when
        it prints one (<= 2.8), else the OS-measured process CPU time (2.9+)."""
        return self.cpu_time if self.cpu_time is not None else self.proc_cpu_time

    def to_dict(self) -> dict:
        return asdict(self)


# --------------------------------------------------------------------------- #
# Binary resolution
# --------------------------------------------------------------------------- #
def resolve_uno_bin(explicit: str | None = None) -> str:
    """Locate the uno_ampl binary: explicit arg -> $UNO_AMPL_BIN -> UNO 2.9.3 install
    -> PATH.

    Thin wrapper over :func:`tres.core.utils.select_uno_bin` (the single UNO-location
    authority). Raises FileNotFoundError with guidance if none is usable.
    """
    return select_uno_bin(explicit)


@lru_cache(maxsize=None)
def _found(explicit: str | None, given: str | None, path: str | None) -> str:
    return resolve_uno_bin(explicit)


@lru_cache(maxsize=None)
def _bundled_libs(binary: str) -> str | None:
    base = Path(binary).resolve().parent.parent
    lib, deps = base / "lib", base / "deps"
    return f"{lib}:{deps}" if deps.is_dir() else None


def _bundled_env(binary: str) -> dict | None:
    """Env with LD_LIBRARY_PATH wired up for a self-contained UNO release.

    Detected by a `deps/` sibling of `lib/` two levels up from the binary
    (`<root>/bin/uno_ampl` -> `<root>/{lib,deps}`), which system installs lack.
    Returns None to inherit the current environment when not such a layout.
    """
    libs = _bundled_libs(binary)
    if libs is None:
        return None
    existing = os.environ.get("LD_LIBRARY_PATH", "")
    return {**os.environ, "LD_LIBRARY_PATH": libs + (f":{existing}" if existing else "")}


_RE_VERSION = re.compile(r"^Uno (\d+(?:\.\d+)+)", re.MULTILINE)


@lru_cache(maxsize=None)
def uno_version(binary: str) -> str | None:
    """UNO version (e.g. "2.9.3") of a ``uno_ampl`` binary, or None if unknown.

    Running ``uno_ampl`` with no arguments prints just ``Uno <version>``. Cached
    per path, so callers can ask once per sweep for free.
    """
    try:
        proc = subprocess.run([str(binary)], capture_output=True, text=True,
                              timeout=10, env=_bundled_env(str(binary)))
    except (OSError, subprocess.SubprocessError):
        return None
    m = _RE_VERSION.search((proc.stdout or "") + (proc.stderr or ""))
    return m.group(1) if m else None


@lru_cache(maxsize=None)
def uno_build_id(binary: str) -> str:
    """Identify one UNO build as ``"<version>-<first 8 hex of sha1(binary)>"``.

    Changes whenever the binary changes -- even a rebuild of the same version from a
    newer commit -- so it is safe to put in result-cache keys.
    """
    path = Path(binary).resolve()
    digest = hashlib.sha1(path.read_bytes()).hexdigest()[:8]
    return f"{uno_version(str(path)) or 'unknown'}-{digest}"


# Process groups of the uno_ampl runs in progress, so a runner can stop them all at once
# (SIGTERM at a PBS walltime, `pool stop`). Each run removes itself when it ends.
_RUNNING: set = set()
_RUNNING_LOCK = threading.Lock()


def kill_running() -> int:
    """SIGKILL the process group of every uno_ampl run in progress; return how many."""
    with _RUNNING_LOCK:
        pids = list(_RUNNING)
    for pid in pids:
        try:
            os.killpg(pid, signal.SIGKILL)
        except OSError:
            pass
    return len(pids)


LOOK_S = 0.03              # how often it is looked whether a program that prints nothing has been loaded
LOAD_S = 2.0               # after this it counts as loaded in any case
SLOW_S = 0.5               # loading takes a few milliseconds: what it waits for later is its own affair
GATHER_MS = 2              # how long output is left to gather, in the pipe (which holds 64 KB)
def _cpu_used(pid: int) -> float:
    """CPU seconds a process has used (0 if that cannot be told)."""
    try:
        f = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
        return (int(f[11]) + int(f[12])) / os.sysconf("SC_CLK_TCK")
    except (OSError, IndexError, ValueError):
        return 0.0


def _waited(pid: int) -> int | None:
    """How often a process has waited for something."""
    try:
        return int(re.search(r"^voluntary_ctxt_switches:\s*(\d+)", Path(f"/proc/{pid}/status").read_text(), re.M)[1])
    except (OSError, TypeError):
        return None


WATCHDOG_S = 10.0          # a solve still there this long after its time limit is killed


def _run_measured(argv: list, env: dict | None, watchdog: float | None,
                  on_line=None, on_start=None, on_text=None, on_begun=None, on_slow=None):
    """Run one ``uno_ampl`` subprocess; return (stdout, stderr, returncode, timed_out,
    proc_cpu_time, waits).

    ``on_line(line)``, if given, receives each output line as UNO prints it (UNO 2.9.3
    flushes every iteration line), for live views; the full output is still returned.
    ``on_text(text)`` receives it in the pieces it comes in, which costs less.
    ``on_start(pid)``, if given, is called right after the process starts (e.g. to pin it
    to a core with os.sched_setaffinity). ``on_begun()`` is called once the program has
    been loaded: it has printed something, or computes (it has used its core for half the
    time of late), or it has ended; at the latest after LOAD_S.

    ``waits``: how often it waited for something (voluntary context switches), in its first
    SLOW_S. Loading a program takes one or two; hundreds mean that it had to queue (see
    tres.core.launch.Gate). ``on_slow(waits)`` gets them then, if it still runs.

    ``proc_cpu_time`` is the child's user+sys CPU seconds summed over all its threads,
    read from the OS with ``os.wait4`` -- a true CPU time on every UNO version (2.9+
    only prints a wall-clock ``Solve time:``). It includes model reading and process
    start-up. On watchdog expiry the child is killed, ``timed_out`` is True,
    ``returncode`` is None and the partial stdout is kept.

    Runners launch very many short solves, so a solve costs as little here as it can: no
    thread for its watchdog, no temporary file for its stderr.
    """
    # Own process group, so a kill also reaches any helper processes it spawned
    # (otherwise they keep the stdout pipe open and the read below blocks).
    proc = subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE, bufsize=0,
                            env=env, start_new_session=True)
    t0 = time.monotonic()
    end = None if watchdog is None else t0 + watchdog
    fired = False
    assert proc.stdout is not None and proc.stderr is not None    # PIPEs above
    out_fd, err_fd = proc.stdout.fileno(), proc.stderr.fileno()
    text = io.IncrementalNewlineDecoder(codecs.getincrementaldecoder("utf-8")("replace"), True)
    parts, errs, rest = [], [], ""

    def _kill_group():
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
            pass

    def _left():
        """Seconds until the watchdog fires (None: it has, or there is none); kills at its time."""
        nonlocal fired
        if end is None or fired:
            return None
        left = end - time.monotonic()
        if left > 0:
            return left
        fired = True
        _kill_group()
        return None

    look, looked, used, waits = t0 + LOOK_S, t0, 0.0, None

    def _begun():
        nonlocal on_begun
        if on_begun is not None:
            tell, on_begun = on_begun, None
            tell()

    def _watch() -> float | None:
        """Whether it has been loaded, and how often it waited; when to look again (None: no more)."""
        nonlocal look, looked, used, waits
        now = time.monotonic()
        if on_begun is not None and now >= look:
            cpu = _cpu_used(proc.pid)
            if now - t0 >= LOAD_S or cpu - used >= 0.5 * (now - looked):
                _begun()
            look, looked, used = now + LOOK_S, now, cpu
        if waits is None and now >= t0 + SLOW_S:
            waits = _waited(proc.pid)
            if on_slow is not None and waits is not None:
                on_slow(waits)
            waits = -1 if waits is None else waits
        then = [look] * (on_begun is not None) + [t0 + SLOW_S] * (waits is None)
        return min(then) - now if then else None

    def _lines(new: str, last: bool = False):
        nonlocal rest
        *whole, rest = (rest + new).split("\n")
        for line in whole:
            on_line(line + "\n")
        if last and rest:
            on_line(rest)

    with _RUNNING_LOCK:
        _RUNNING.add(proc.pid)
    try:
        if on_start is not None:
            try:
                on_start(proc.pid)
            except OSError:
                pass
        poll = select.poll()
        poll.register(out_fd, select.POLLIN)
        poll.register(err_fd, select.POLLIN)
        more = True
        while more:                           # until UNO's stdout ends: it exited or was killed
            left = min((x for x in (_left(), _watch()) if x is not None), default=None)
            for fd, _ in poll.poll(None if left is None else 1000 * max(left, 0) + 1):
                data = os.read(fd, 1 << 16)
                if fd == out_fd:
                    _begun()
                    more = bool(data)
                    got = text.decode(data, final=not data)
                    parts.append(got)
                    if on_line is not None:
                        _lines(got, not data)
                    if on_text is not None and got:
                        on_text(got)
                elif data:
                    errs.append(data)
                else:
                    poll.unregister(fd)
            if more:                          # UNO flushes every line: let a few come, unless it ends
                poll.modify(out_fd, 0)
                poll.poll(GATHER_MS)
                poll.modify(out_fd, select.POLLIN)
        pid, status, rusage = os.wait4(proc.pid, os.WNOHANG)
        nap = 0.0001
        while not pid:                        # it takes a moment to go (or hangs: the watchdog)
            left = _left()
            time.sleep(nap if left is None else min(nap, left))
            nap = min(2 * nap, 0.05)
            pid, status, rusage = os.wait4(proc.pid, os.WNOHANG)
        if select.select([err_fd], [], [], 0)[0]:
            errs.append(os.read(err_fd, 1 << 16))
    except BaseException:                     # e.g. KeyboardInterrupt: don't orphan UNO
        _kill_group()
        proc.wait()
        raise
    finally:
        _begun()
        with _RUNNING_LOCK:
            _RUNNING.discard(proc.pid)
        proc.stdout.close()
        proc.stderr.close()
    # Record the exit status ourselves so Popen never tries to reap the pid again.
    proc.returncode = os.waitstatus_to_exitcode(status)
    # Timed out only if our watchdog actually killed it (not a natural exit that
    # raced it).
    timed_out = fired and os.WIFSIGNALED(status) and os.WTERMSIG(status) == signal.SIGKILL
    cpu = rusage.ru_utime + rusage.ru_stime
    err = b"".join(errs).decode("utf-8", "replace")
    return "".join(parts), err, (None if timed_out else proc.returncode), timed_out, cpu, rusage.ru_nvcsw if waits is None else waits


# --------------------------------------------------------------------------- #
# Parsing / classification
# --------------------------------------------------------------------------- #
def _safe_cast(text: str, cast):
    try:
        return cast(text.strip())
    except (TypeError, ValueError):
        return None


def parse_stdout(text: str) -> dict:
    """Extract every known summary field from uno_ampl's stdout (missing->None)."""
    fields = {}
    for key, (pattern, cast) in _FIELDS.items():
        m = re.search(pattern, text)          # first match (Primal feasibility x2)
        fields[key] = _safe_cast(m.group(1), cast) if m else None
    return fields


def classify(returncode: int | None, optimization_status: str | None) -> str:
    """Map (returncode, printed status) onto an outcome category."""
    if returncode != 0 or optimization_status is None:
        return OUTCOME_FAILED
    if optimization_status in _SOLVED_STATES:
        return OUTCOME_SOLVED
    if optimization_status in _BUDGET_STATES:
        return OUTCOME_BUDGET
    if optimization_status in _ERROR_STATES:
        return OUTCOME_ERROR
    return OUTCOME_ERROR                        # any unmapped status -> error


# --------------------------------------------------------------------------- #
# Option formatting
# --------------------------------------------------------------------------- #
def _fmt_value(value) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"    # UNO uses true/false for bools
    return str(value)


def _build_argv(uno_bin, nl_path, preset, options, write_solution, extra_args):
    """Assemble the uno_ampl command line in UNO's expected order.

    [bin, nl, (-AMPL), option_file=, preset=, <custom options>, <extra_args>].
    -AMPL must be argv[2]; custom options come after preset= so they override it.
    """
    argv = [uno_bin, str(nl_path)]
    if write_solution:
        argv.append("-AMPL")                    # must be argv[2]
    opts = dict(options or {})
    for special in ("option_file", "preset"):   # honor UNO's parse precedence
        if special == "preset" and preset is not None:
            argv.append(f"preset={preset}")
        if special in opts:
            argv.append(f"{special}={_fmt_value(opts.pop(special))}")
    for key, value in opts.items():
        argv.append(f"{key}={_fmt_value(value)}")
    argv.extend(extra_args or [])
    return argv


# --------------------------------------------------------------------------- #
# Core API
# --------------------------------------------------------------------------- #
def run_uno(nl_path, options=None, *, preset=None, uno_bin=None, time_limit=None,
            timeout=None, write_solution=False, capture_stdout=False,
            log_path=None, extra_args=None, env=None, on_line=None,
            on_start=None, on_text=None, on_begun=None, on_slow=None) -> UnoResult:
    """Solve one .nl with UNO and return a structured UnoResult.

    nl_path        : path to the AMPL .nl model.
    options        : dict of custom run-time-options (override the preset).
    preset         : preset name (e.g. "ipopt"), or None.
    uno_bin        : path to uno_ampl (else $UNO_AMPL_BIN, else the UNO 2.9.3 install,
                     else PATH).
    time_limit     : UNO's own time budget (added as time_limit=<v> unless already
                     in options); also sets the default watchdog to time_limit+10.
    timeout        : explicit wall-clock watchdog (s); overrides the time_limit
                     default. On expiry outcome="timeout".
    write_solution : add -AMPL so UNO writes <stub>.sol (path in .solution_file).
    capture_stdout : keep UNO's raw stdout in .stdout.
    log_path       : if given, write the command + full output to this file.
    extra_args     : extra raw CLI tokens appended verbatim.
    env            : extra environment variables for this solve (e.g. OMP_NUM_THREADS),
                     merged over the inherited environment.
    on_line        : callback receiving each output line as UNO prints it.
    on_text        : callback receiving the output in the pieces it comes in.
    on_start       : callback receiving the process id right after the start.
    on_begun       : callback once the program has been loaded.
    on_slow        : callback after SLOW_S, with how often it has waited for something.
    """
    opts_record = {**({"preset": preset} if preset else {}), **(options or {})}
    nl = Path(nl_path)

    try:                                      # (looked for once, not for every solve)
        binary = _found(None if uno_bin is None else str(uno_bin), os.environ.get(ENV_BIN), os.environ.get("PATH"))
    except FileNotFoundError as exc:
        return UnoResult(outcome=OUTCOME_FAILED, error=str(exc),
                         options=opts_record, problem=nl.stem)

    if not nl.is_file():
        return UnoResult(outcome=OUTCOME_FAILED, options=opts_record, problem=nl.stem,
                         error=f"model file not found: {nl}")

    build_opts = dict(options or {})
    if time_limit is not None and "time_limit" not in build_opts:
        build_opts["time_limit"] = time_limit
    argv = _build_argv(binary, nl, preset, build_opts, write_solution, extra_args)

    base_env = _bundled_env(binary)
    if env:
        base_env = {**(base_env or os.environ), **{k: str(v) for k, v in env.items()}}
    watchdog = timeout if timeout is not None else (
        time_limit + WATCHDOG_S if time_limit is not None else None)

    t0 = time.perf_counter()
    try:
        out, stderr, returncode, timed_out, proc_cpu, waits = _run_measured(
            argv, base_env, watchdog, on_line=on_line, on_start=on_start, on_text=on_text, on_begun=on_begun,
            on_slow=on_slow)
    except OSError:
        _found.cache_clear()                  # UNO has gone, perhaps: look again next time
        raise
    wall = time.perf_counter() - t0

    fields = parse_stdout(out)
    m = _RE_BANNER.search(out)
    banner = m.group("desc") if m else None

    outcome = OUTCOME_TIMEOUT if timed_out else classify(
        returncode, fields["optimization_status"])

    error = None
    if outcome == OUTCOME_FAILED:
        m2 = re.search(_SETUP_ERROR_RE, out)
        error = m2.group(1).strip() if m2 else (stderr or "").strip()[:300] or None
    elif banner == "strategy combination not initialized":
        m3 = re.search(_INIT_ERROR_RE, out)
        error = m3.group(1).strip() if m3 else None

    sol_file = None
    if write_solution and not timed_out:
        candidate = nl.with_suffix(".sol")
        if candidate.is_file():
            sol_file = str(candidate)

    if log_path is not None:
        log_path = Path(log_path)
        log_path.parent.mkdir(parents=True, exist_ok=True)
        log_path.write_text("$ " + " ".join(argv) + "\n\n" + out)

    return UnoResult(
        outcome=outcome,
        returncode=returncode,
        timed_out=timed_out,
        error=error,
        solution_file=sol_file,
        options=opts_record,
        cmd=argv,
        stdout=out if capture_stdout else None,
        problem=nl.stem,
        wall_time=wall,
        proc_cpu_time=proc_cpu,
        waits=waits,
        banner=banner,
        **fields,
    )


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #
def _parse_options(option_list, options_csv) -> dict:
    """Merge --option k=v (repeatable) and --options "k1=v1,k2=v2" into a dict."""
    opts = {}
    items = list(option_list or [])
    if options_csv:
        items += [tok for tok in options_csv.split(",") if tok.strip()]
    for item in items:
        if "=" not in item:
            raise ValueError(f"option must be key=value, got: {item!r}")
        key, value = item.split("=", 1)
        opts[key.strip()] = value.strip()
    return opts


def main(argv=None):
    ap = argparse.ArgumentParser(allow_abbrev=False,
        description="Solve an AMPL .nl with UNO (uno_ampl) using a preset and/or "
                    "custom run-time-options.")
    ap.add_argument("nl", help="path to the AMPL .nl model")
    ap.add_argument("--preset", default=None,
                    help="UNO preset (e.g. ipopt, filtersqp, funnelsqp, filterslp)")
    ap.add_argument("--option", action="append", metavar="KEY=VALUE", default=[],
                    help="custom run-time-option (repeatable); overrides the preset")
    ap.add_argument("--options", default=None, metavar="K1=V1,K2=V2",
                    help="comma-separated custom options (merged with --option)")
    ap.add_argument("--uno-bin", default=None,
                    help=f"path to uno_ampl (else ${ENV_BIN}, else the UNO 2.9.3 install, "
                         "else PATH)")
    ap.add_argument("--time-limit", type=float, default=None,
                    help="UNO time budget in seconds (added as time_limit=)")
    ap.add_argument("--timeout", type=float, default=None,
                    help="wall-clock seconds before giving up (outcome=timeout)")
    ap.add_argument("--write-solution", action="store_true",
                    help="pass -AMPL so UNO writes <stub>.sol")
    ap.add_argument("--print-stdout", action="store_true",
                    help="echo UNO's raw stdout")
    ap.add_argument("--json", action="store_true",
                    help="print the result as JSON")
    args = ap.parse_args(argv)

    try:
        options = _parse_options(args.option, args.options)
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    res = run_uno(
        args.nl, options=options, preset=args.preset, uno_bin=args.uno_bin,
        time_limit=args.time_limit, timeout=args.timeout,
        write_solution=args.write_solution, capture_stdout=args.print_stdout,
    )

    if args.print_stdout and res.stdout:
        print(res.stdout)

    if args.json:
        d = res.to_dict()
        if not args.print_stdout:
            d.pop("stdout", None)
        print(json.dumps(d, indent=2))
    else:
        print(f"problem : {args.nl}")
        cfg = res.options or {}
        print(f"config  : {cfg if cfg else '(defaults)'}")
        print(f"outcome : {res.outcome}")
        print(f"banner  : {res.banner}")
        print(f"opt status : {res.optimization_status}")
        print(f"sol status : {res.solution_status}")
        print(f"objective  : {res.objective}")
        print(f"iterations : {res.iterations}")
        print(f"cpu_time   : {res.cpu_time}  (UNO-printed, <= 2.8)")
        print(f"solve_time : {res.solve_time}  (UNO-printed wall, >= 2.9)")
        print(f"proc_cpu   : {res.proc_cpu_time}  (OS-measured user+sys)")
        if res.solution_file:
            print(f"solution   : {res.solution_file}")
        if res.error:
            print(f"error      : {res.error}")

    return 0 if res.ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
