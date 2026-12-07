"""Claims: runners sharing a pool divide its work solve by solve (plans/split_by_solve.md).

claims/held-<n>.json is a table of who holds what, in numbered versions; only the newest counts:

  {"version": n, "by": lease, "time": ..., "left": how many lines were taken out so far,
   "runners": {lease: {"runner", "node", "job", "pid", "at": the version that wrote this line,
   "holds": [attempts], "ranges": [[slot, round, first, last, how many are not finished]...],
   "ready": how many of them wait for a core}}}

A range is every attempt of a slot (a problem with settings and a repeat: the first 12 digits of a solve's
id in a pool of format 2) in that round whose configuration's id lies between two: a runner that solves
thousands a second holds tens of thousands, which follow one another in the order. It may cover some that
the runner does not have (others in between): they are only left alone until it is out of the table.

A runner takes solves by writing version n+1: the newest it has read, with its own line changed. Only
one runner can create a number (create_exclusive: link()), as for the versions of the order; the others
read the new one and choose again. So a runner that succeeds knew everything the table said. It hands
solves back the same way. Nothing is written when a solve finishes: its row in results.d/ says so.

  - What it holds: the solves it runs, those it has ready to start, and those it finished in the last
    TAIL_S seconds (a range: all of it, until the last one has been finished that long): by the time one of these leaves the table the other runners, who read results at
    least every RESULTS_S seconds, have read its row. So taking work does not read results files that
    other nodes are writing (on Improv's shared disk that slowed the writers).
  - A runner is live while its status file (rewritten every second, put away as it leaves) carries its
    lease, is not older than `stale_after`, and nothing says it has gone: PBS that its job has ended, it
    is an earlier run of this same job (requeued), or it ran on this node and its process no longer
    exists. What a runner that is not live held is free, once the newest results are read: the next
    runner to write takes its line out and counts it in `left`, so that those who never saw it, or
    saw it go, read the results too before they choose.
  - Versions stay KEEP_S seconds, so a runner that was slow between reading and writing cannot use a
    number again; one that took over SLOW_S checks that its version is the newest.

A solve that runs twice in spite of it all (a runner that hung, was taken over and came back) does no
harm: its first row counts.
"""
from __future__ import annotations

import bisect
import json
import os
import re
import subprocess
import time

from .pool import Pool, append_event, create_exclusive, iso

TAIL_S = 20.0             # a finished solve stays in the table this long
RESULTS_S = 10.0          # and whoever takes solves has read the results since this long at most
KEEP_S = 60.0             # versions are deleted when older than this
SLOW_S = 20.0             # reading, choosing and writing normally take a fraction of a second
LIVE_S = 10.0             # a runner's status is looked at this often
QUIET_S = 30.0            # PBS is asked about a runner whose status is older than this
HELD_RE = re.compile(r"held-(\d{8,})\.json")


def _hms(text: str) -> int | None:
    m = re.fullmatch(r"\s*(\d+):(\d\d):(\d\d)\s*", text or "")
    return int(m.group(1)) * 3600 + int(m.group(2)) * 60 + int(m.group(3)) if m else None


def _qstat(job_id: str) -> tuple[str, str] | None:
    """`qstat -f JOB` (TRES_QSTAT overrides the command, for tests): (stdout, stderr), or None if
    it cannot be run (not on PBS)."""
    cmd = os.environ.get("TRES_QSTAT", "qstat")
    try:
        p = subprocess.run([cmd, "-f", job_id], capture_output=True, text=True, timeout=20)
    except (OSError, subprocess.SubprocessError):
        return None
    return p.stdout, p.stderr


def walltime(job_id: str | None = None) -> tuple[int, int] | None:
    """(requested, used) walltime in seconds of a PBS job (default: this one), from `qstat -f`;
    None outside PBS or if unknown."""
    job_id = job_id or os.environ.get("PBS_JOBID")
    out = _qstat(job_id) if job_id else None
    if out is None:
        return None
    req = used = None
    for line in out[0].splitlines():
        line = line.strip()
        if line.startswith("Resource_List.walltime"):
            req = _hms(line.split("=", 1)[1])
        elif line.startswith("resources_used.walltime"):
            used = _hms(line.split("=", 1)[1])
    return None if req is None else (req, used or 0)


def walltime_left(job_id: str | None = None) -> int | None:
    """Seconds left before a PBS job's walltime (default: this job); None outside PBS."""
    w = walltime(job_id)
    return None if w is None else w[0] - w[1]


PBS_ID = re.compile(r"\d+(\[\d*\])?")


def pbs_job_gone(job_id: str) -> bool | None:
    """True if PBS says the job has ended (finished, or no longer known), False if it is queued,
    running or exiting, None if qstat cannot tell."""
    out = _qstat(job_id)
    if out is None:
        return None
    text = out[0] + out[1]
    if "Job has finished" in text or "Unknown Job Id" in text:
        return True
    m = re.search(r"^\s*job_state\s*=\s*(\w)", out[0], re.M)
    if m:
        return m.group(1) in ("F", "X")
    return None


class Chunk:
    """Attempts taken together that follow one another: one range of the table (or one attempt)."""

    __slots__ = ("attempts", "left", "last")

    def __init__(self, attempts: list, left: set, last: float = 0.0):
        self.attempts = attempts
        self.left = left                                 # those not finished
        self.last = last                                 # when the last one that is was

    def without(self, gone: set) -> list:
        """What stays when some are handed back."""
        out, run = [], []
        for a in [*self.attempts, None]:
            if a is not None and a not in gone:
                run.append(a)
            elif run:
                out.append(Chunk(run, self.left.intersection(run), self.last))
                run = []
        return out

    def range(self) -> list | None:
        a, b = self.attempts[0], self.attempts[-1]
        return None if a == b else [a[:12], a[25:], a[12:24], b[12:24], len(self.left)]


def chunks(attempts, cuts=()) -> list:
    """Attempts, in the order they were chosen, as chunks. cuts: those before which others were left out."""
    out, last = [], {}
    for a in attempts:
        k = (a[:12], a[25:]) if len(a) > 25 and a[24] == "@" else a
        run = last.get(k)
        if run is not None and len(k) == 2 and a > run[-1] and a not in cuts:
            run.append(a)
        else:
            run = last[k] = [a]
            out.append(run)
    return [Chunk(run, set(run)) for run in out]


class Held:
    """The attempts that some lines of the table hold."""

    def __init__(self, lines):
        self.one: set = set()
        self.ranges: dict = {}                           # (slot, round) -> [(first, last)...], in order and apart
        for e in lines:
            self.one.update(e.get("holds") or ())
            for slot, rnd, lo, hi, *_ in e.get("ranges") or ():
                self.ranges.setdefault((slot, rnd), []).append((lo, hi))
        for k, rs in self.ranges.items():
            rs.sort()
            out = [rs[0]]
            for lo, hi in rs[1:]:
                if lo <= out[-1][1]:
                    out[-1] = (out[-1][0], max(hi, out[-1][1]))
                else:
                    out.append((lo, hi))
            self.ranges[k] = out

    def __contains__(self, a: str) -> bool:
        if a in self.one:
            return True
        rs = self.ranges.get((a[:12], a[25:])) if self.ranges else None
        if rs is None:
            return False
        cid = a[12:24]
        i = bisect.bisect_right(rs, (cid, "~")) - 1
        return i >= 0 and cid <= rs[i][1]


class SolveClaims:
    """One runner's view of who holds what, and its own line in it."""

    def __init__(self, pool: Pool, node: str, job: str, *, stale_after: float = 600.0, claim_margin: float = 600.0,
                 margin_check: float = 60.0, pid: int | None = None, clock=time.time):
        self.pool, self.node, self.job, self.pid = pool, node, job, pid or os.getpid()
        self.clock = clock
        self.runner = f"{node}.{job}"                    # its status file's name
        self.lease = f"{node}.{job}.{self.pid}.{int(clock() * 1000)}"
        self.dir = pool.path("claims")
        self.stale_after, self.claim_margin, self.margin_check = float(stale_after), float(claim_margin), float(margin_check)
        self.version, self.looked = 0, 0.0               # the newest version read, and when
        self.table: dict = {}                            # its runners: lease -> line
        self.left = 0                                    # its count of lines taken out
        self.mine: set = set()                           # what our line lists and we have not finished
        self.dropped = False                             # others took us for gone: our line is out of the table
        self.recheck = True                              # read the results before choosing, however new
        self.results_at = float("-inf")                  # when they were last read
        self._chunks: list = []                          # what our line lists: those and what we finished lately
        self._in: dict = {}                              # attempt of `mine` -> its chunk
        self.left_in = None                              # (slot, round, first, last) -> how many of a range are not done
        self._live: dict = {}                            # lease -> (when looked, live?)
        self._gone: dict = {}                            # PBS job -> (when asked, gone?)
        self._known: set = set()                         # lines of runners that had gone, results read since
        self._cleaned = 0.0
        self._drain: tuple = (0.0, False)
        self.last_margin = 0.0
        self.no_more_claims = False
        self.stats = {"taken": 0, "lost": 0, "ms": 0.0}  # versions written, races lost, time spent on the files

    # ---- the table ----
    def path(self, n: int):
        return self.dir / f"held-{n:08d}.json"

    def _versions(self) -> list[int]:
        out = []
        try:
            with os.scandir(self.dir) as it:
                for e in it:
                    m = HELD_RE.fullmatch(e.name)
                    if m:
                        out.append(int(m.group(1)))
        except FileNotFoundError:
            pass
        return out

    def look(self) -> None:
        """Read the newest version, if there is one newer than the last read."""
        t0 = time.perf_counter()
        for _ in range(50):
            n = max(self._versions(), default=0)
            if n > self.version:
                try:
                    rec = json.loads(self.path(n).read_text())
                    table, left = rec["runners"], int(rec["left"])
                except FileNotFoundError:
                    continue                             # deleted since the listing: there is a newer one
                except (ValueError, KeyError, TypeError):
                    table, left = {}, -1                 # not ours (links make whole files): nobody holds anything
                if left != self.left:
                    self.left, self.recheck = left, True
                self.version, self.table = n, table
                if self.mine and self.lease not in self.table:
                    self.dropped = True
                    self.mine, self._in = set(), {}
                    self._chunks = [x for ch in self._chunks for x in ch.without(ch.left)]
            break
        self.looked = self.clock()
        self.stats["ms"] += 1000 * (time.perf_counter() - t0)

    def publish(self, holds: list, ready: int, based_on: int, cuts=()) -> bool:
        """Write version `based_on` + 1, in which this runner holds `holds` (`ready` of them waiting for
        a core; new ones in the order they were chosen, cuts: those before which others were left out),
        chosen from what version `based_on` says. False: another runner wrote that version first, or
        what it was chosen from is out of date (look, read the results if need be, choose again)."""
        if based_on != self.version or (self.need_results() and not self.mine.issuperset(holds)):
            return False
        t0 = time.perf_counter()
        now = self.clock()
        want, mine = set(holds), []
        for ch in self._chunks:
            if not ch.left <= want:
                mine += ch.without(ch.left - want)       # some are handed back
            elif ch.left or now - ch.last <= TAIL_S:
                mine.append(ch)
        mine += chunks([a for a in holds if a not in self.mine], cuts)
        ranges = [ch.range() for ch in mine]
        line = {"runner": self.runner, "node": self.node, "job": self.job, "pid": self.pid, "at": self.version + 1, "ready": int(ready),
                "holds": [ch.attempts[0] for ch, r in zip(mine, ranges) if r is None], "ranges": [r for r in ranges if r is not None]}
        there = {k: e for k, e in self.table.items() if k != self.lease}
        table = {k: e for k, e in there.items() if self.live(k, e)}                              # those gone leave it
        left = max(self.left, 0) + len(there) - len(table)
        table[self.lease] = line
        n = self.version + 1
        ok = create_exclusive(self.path(n), json.dumps({"version": n, "by": self.lease, "time": iso(), "left": left,
                                                        "runners": table}) + "\n")
        if ok and self.clock() - self.looked > SLOW_S and max(self._versions(), default=n) > n:
            self.path(n).unlink(missing_ok=True)         # so slow that newer versions came, and this number had gone
            ok = False
        if ok:
            self.version, self.table, self.left, self.mine, self.dropped = n, table, left, want, False
            self._chunks, self._in = mine, {a: ch for ch in mine for a in ch.left}
            self.looked = self.clock()
            self._clean()
        self.stats["taken" if ok else "lost"] += 1
        self.stats["ms"] += 1000 * (time.perf_counter() - t0)
        return ok

    def _clean(self) -> None:
        """Delete the versions nobody can need any more (by any runner, now and then)."""
        now = self.clock()
        if now - self._cleaned < 10.0:
            return
        self._cleaned = now
        for n in sorted(self._versions()):
            if n >= self.version:
                break
            try:
                if now - os.stat(self.path(n)).st_mtime < KEEP_S:
                    break                                # the others are younger
                self.path(n).unlink()
            except FileNotFoundError:
                continue
            except OSError:
                break

    def tidy(self) -> None:
        """By the last runner to leave: keep the newest version only (with it, the next number)."""
        for n in sorted(self._versions())[:-1]:
            self.path(n).unlink(missing_ok=True)

    def start(self) -> list[str]:
        """Tidy what earlier runners left: claims of whole problems (before 2026-12-07) and temporary
        files of runners killed while writing one. Returns what was deleted."""
        out, now = [], self.clock()
        for f in os.scandir(self.dir) if self.dir.is_dir() else []:
            try:
                old = f.name.startswith(".held-") and now - f.stat().st_mtime > 3600
                if ".claim" in f.name or old:
                    os.unlink(f.path)
                    out.append(f.name)
            except OSError:
                continue
        return out

    # ---- who is there ----
    def live(self, lease: str, line: dict, ask: bool = False) -> bool:
        """Whether the runner that wrote this line is still there (looked at every LIVE_S seconds).
        ask: ask PBS too, whatever its status says."""
        if lease == self.lease:
            return True
        now = self.clock()
        at, ok = self._live.get(lease, (None, True))
        if at is not None and now - at < LIVE_S and not ask:
            return self._note(lease, line, ok)
        f = self.pool.path("status.d", f"{line.get('runner')}.json")
        try:
            st = json.loads(f.read_text())
            age = now - f.stat().st_mtime
            ok = st.get("lease") == lease and st.get("state") != "exited" and age < self.stale_after
            if ok and (ask or age > QUIET_S):
                ok = not self._holder_gone(line)
        except FileNotFoundError:
            ok = False                                   # it left (a runner's status is there before its line)
        except (OSError, ValueError):
            pass                                         # the disk does not answer: no news
        self._live[lease] = (now, ok)
        return self._note(lease, line, ok)

    def _note(self, lease: str, line: dict, ok: bool) -> bool:
        """What a runner that has gone held is free, but it may have finished some: read the results
        first (once for each line it wrote: a runner taken for gone may come back, and go again)."""
        if not ok and (lease, line.get("at")) not in self._known:
            self._known.add((lease, line.get("at")))
            self.recheck = True
        return ok

    def others(self, ask: bool = False) -> Held:
        """Every attempt another live runner holds."""
        return Held([e for k, e in self.table.items() if k != self.lease and self.live(k, e, ask)])

    def others_hold(self) -> int:
        """How many attempts other live runners list, at most."""
        return sum(len(e.get("holds") or ()) + sum(r[4] for r in e.get("ranges") or ()) for k, e in self.table.items() if k != self.lease and self.live(k, e))

    def _undone(self, line: dict, done) -> int:
        """How many of the attempts a line lists are not done."""
        n = sum(1 for a in line.get("holds") or () if a not in done)
        for *r, left in line.get("ranges") or ():
            n += left if self.left_in is None else min(left, self.left_in(*r))
        return n

    def runners(self) -> int:
        """How many live runners hold work, this one included."""
        return 1 + sum(1 for k, e in self.table.items() if k != self.lease and self.live(k, e))

    def others_ready(self, done) -> int:
        """Solves other live runners hold beyond what their cores can run (they may hand them back)."""
        return sum(min(int(e.get("ready") or 0), self._undone(e, done))
                   for k, e in self.table.items() if k != self.lease and self.live(k, e))

    def need_results(self) -> bool:
        """Whether the results must be read before solves are chosen."""
        return self.recheck or self.clock() - self.results_at > RESULTS_S

    def results_read(self) -> None:
        self.results_at, self.recheck = self.clock(), False

    def finished(self, attempt: str) -> None:
        """This runner finished an attempt it held, and its row is written."""
        self.mine.discard(attempt)
        ch = self._in.pop(attempt, None)
        if ch is None:                                   # others took us for gone meanwhile
            ch = Chunk([attempt], set())
            self._chunks.append(ch)
        ch.left.discard(attempt)
        ch.last = self.clock()

    def _holder_gone(self, rec) -> bool:
        """The claim's holder is known to have ended: an earlier run of this same PBS job (it
        was requeued), a PBS job that has ended (qstat, asked at most once a minute per job), or
        a process on this node that no longer exists. Unknown counts as alive: the lease decides."""
        job, node, pid = str(rec.get("job") or ""), rec.get("node"), rec.get("pid")
        if (node, job, pid) == (self.node, self.job, self.pid):
            return False
        if job == self.job and PBS_ID.fullmatch(job):
            return True                       # this job's earlier run; a job runs one runner
        if PBS_ID.fullmatch(job) and os.environ.get("PBS_JOBID"):
            now = time.time()
            seen = self._gone.get(job)
            if seen is None or (not seen[1] and now - seen[0] >= 60):
                seen = self._gone[job] = (now, bool(pbs_job_gone(job)))
            return seen[1]
        if node == self.node and job.startswith("pid") and isinstance(pid, int) and pid > 0:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return True
            except OSError:
                return False
        return False

    # ---- the runner's other questions ----
    def tick(self) -> None:
        """Close to the end of the job (its walltime), take nothing more."""
        now = self.clock()
        if not self.no_more_claims and now - self.last_margin >= self.margin_check:
            self.last_margin = now
            w = walltime()
            # A short job (e.g. 10 min in the debug queue) keeps claiming for its first 3/4.
            margin = min(self.claim_margin, w[0] / 4) if w else self.claim_margin
            if w is not None and w[0] - w[1] < margin:
                self.no_more_claims = True
                append_event(self.pool, "claim-margin", self.node, self.job,
                             walltime_left_s=w[0] - w[1], margin_s=margin)

    def draining(self) -> bool:
        """`pool drain POOL --job ID` names this runner's job: ID, ID.server, node.ID, or a whole
        array as 1234[] (every subjob 1234[N]). Looked at once a second."""
        now = self.clock()
        if now - self._drain[0] >= 1.0:
            self._drain = (now, self._drained())
        return self._drain[1]

    def _drained(self) -> bool:
        for f in self.pool.path("drain.d").glob("*"):
            name = f.name.split(".")[0] if not f.name.startswith(self.node + ".") else f.name[len(self.node) + 1:]
            name = name.split(".")[0]
            if name == self.job or (name.endswith("[]") and self.job.startswith(name[:-1])):
                return True
        return False

    def status(self) -> dict:
        """What the runner's status says of its claims."""
        return {"version": self.version, "holds": len(self.mine), **{k: round(v) for k, v in self.stats.items()}}

    def idle_reason(self, done) -> str | None:
        """Why there is nothing to take, if solves are pending."""
        by = {}
        for k, e in self.table.items():
            if k != self.lease and self.live(k, e):
                n = self._undone(e, done)
                if n:
                    by[e.get("runner")] = by.get(e.get("runner"), 0) + n
        if by:
            names = ", ".join(f"{k}: {n}" for k, n in sorted(by.items(), key=lambda kv: -kv[1])[:4])
            return f"the remaining solves are held by other runners ({sum(by.values())}; {names})"
        if self.no_more_claims:
            return "too close to the walltime to take more solves"
        return None
