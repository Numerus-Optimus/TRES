"""Claims: several one-node runners sharing a pool divide the work by claiming whole problems.

A runner creates claims/<problem sha>.claim exclusively (only one runner can), reads it back,
and then runs that problem's solves; all configurations of a problem run on the node holding it
(plans/run_queue.md, Phase 2). The holder refreshes the claim's modification time every
`lease_refresh` seconds; a claim not refreshed for `stale_after` seconds is stale and another
runner takes it over by renaming it away (only one rename can succeed) and claiming afresh.
A claim whose holder has started none of its solves for `idle_after` seconds may also be taken
over, by a runner with free cores and nothing else to claim. A claim whose holder is known to
be gone is taken over at once: PBS says its job has ended, it is an earlier run of this same job
(requeued), or it ran on this node and its process no longer exists (found on Improv: a job killed
without notice left its claims, and the next job exited instead of waiting out the lease).
Claims are released when the problem has nothing pending left, on SIGTERM, and when the runner
leaves.

NullClaims is the single-runner version: everything may run, nothing is written.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import time

from .pool import Pool, append_event, create_exclusive, iso


class NullClaims:
    def can_run(self, sha, runner, idle_ok=False):
        return True

    def note_start(self, sha):
        pass

    def after_solve(self, sha, runner):
        pass

    def tick(self, runner):
        pass

    def draining(self, runner):
        return False

    def release_all(self, runner):
        pass

    def status(self):
        return []

    def idle_reason(self, runner):
        return None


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


class FileClaims:
    def __init__(self, pool: Pool, node: str, job: str, *, lease_refresh: float = 60.0,
                 stale_after: float = 600.0, idle_after: float = 600.0,
                 claim_margin: float = 600.0, margin_check: float = 60.0):
        self.pool, self.node, self.job, self.pid = pool, node, job, os.getpid()
        self.dir = pool.path("claims")
        self.lease_refresh, self.stale_after = float(lease_refresh), float(stale_after)
        self.idle_after, self.claim_margin = float(idle_after), float(claim_margin)
        self.margin_check = float(margin_check)
        self.held: dict = {}            # sha -> {"claimed": t, "last_start": t}
        self.last_refresh = 0.0
        self.last_margin = 0.0
        self.no_more_claims = False
        self._gone: dict = {}           # holder job -> (checked at, gone?)

    # ---- files ----
    def path(self, sha):
        return self.dir / f"{sha}.claim"

    def read(self, sha) -> dict | None:
        try:
            return json.loads(self.path(sha).read_text())
        except (OSError, ValueError):
            return None

    def mine(self, rec) -> bool:
        return bool(rec) and (rec.get("node"), rec.get("job"), rec.get("pid")) == (self.node, self.job, self.pid)

    def _claim(self, sha, runner, how="claimed", previous=None) -> bool:
        rec = {"node": self.node, "job": self.job, "pid": self.pid, "time": iso(),
               "problem": runner.work.problems[sha]["name"]}
        if not create_exclusive(self.path(sha), json.dumps(rec) + "\n"):
            return False
        if not self.mine(self.read(sha)):         # read back: exclusive create really worked
            append_event(self.pool, "claim-readback-failed", self.node, self.job, problem=sha)
            return False
        now = time.time()
        self.held[sha] = {"claimed": now, "last_start": now}
        if how != "claimed":
            append_event(self.pool, how, self.node, self.job, problem=rec["problem"], previous=previous)
        # Another runner may have finished this problem just before releasing it: read the
        # newest results before starting any of its solves.
        runner.on_claimed(sha)
        if not runner.pending_here(sha):
            self.release(sha)
            return False
        return True

    def _take_over(self, sha, runner, why) -> bool:
        target = self.dir / f"{sha}.claim.{why}.{self.node}.{self.pid}.{int(time.time())}"
        try:
            os.rename(self.path(sha), target)  # only one runner's rename can succeed
        except FileNotFoundError:
            return False
        try:
            old = json.loads(target.read_text())
            prev = f"{old.get('node')}.{old.get('job')}"
        except (OSError, ValueError):
            prev = "?"
        target.unlink(missing_ok=True)
        return self._claim(sha, runner, how=f"took-over-{why}", previous=prev)

    def clean_leftovers(self, older_than: float = 60.0) -> int:
        """Remove claims renamed away by a takeover that never got to delete them (before
        2026-12-05 they were kept; a runner killed between rename and delete leaves one)."""
        n = 0
        now = time.time()
        for f in self.dir.glob("*.claim.*"):
            try:
                ts = int(f.name.rsplit(".", 1)[1])
            except (IndexError, ValueError):
                continue
            if now - ts >= older_than:
                f.unlink(missing_ok=True)
                n += 1
        return n

    def _age(self, sha) -> float | None:
        try:
            return time.time() - self.path(sha).stat().st_mtime
        except OSError:
            return None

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

    def _holder_idle(self, rec, sha) -> bool:
        """The holder has started none of this problem's solves for idle_after seconds."""
        try:
            st = json.loads(self.pool.path("status.d", f"{rec['node']}.{rec['job']}.json").read_text())
        except (OSError, ValueError, KeyError):
            return False
        for c in st.get("claims", []):
            if c.get("sha") == sha:
                return (time.time() - float(c.get("last_start", time.time()))) >= self.idle_after
        return False

    # ---- runner interface ----
    def can_run(self, sha, runner, idle_ok=False) -> bool:
        if sha in self.held:
            if self.mine(self.read(sha)):
                return True
            self.held.pop(sha, None)          # taken over: stop starting its solves
            append_event(self.pool, "claim-lost", self.node, self.job,
                         problem=runner.work.problems[sha]["name"])
            return False
        if self.no_more_claims or self.draining(runner):
            return False
        rec = self.read(sha)
        if rec is None and not self.path(sha).exists():
            return self._claim(sha, runner)
        age = self._age(sha)
        if age is not None and age >= self.stale_after:
            return self._take_over(sha, runner, "stale")
        if rec and not self.mine(rec) and self._holder_gone(rec):
            return self._take_over(sha, runner, "dead")
        if idle_ok and rec and not self.mine(rec) and self._holder_idle(rec, sha):
            return self._take_over(sha, runner, "idle")
        return False

    def note_start(self, sha):
        if sha in self.held:
            self.held[sha]["last_start"] = time.time()

    def after_solve(self, sha, runner):
        # release only when nothing of this problem is pending or still running here
        if sha in self.held and not runner.pending_here(sha) and not runner.running_here(sha):
            self.release(sha)

    def release(self, sha):
        if self.mine(self.read(sha)):
            try:
                self.path(sha).unlink()
            except OSError:
                pass
        self.held.pop(sha, None)

    def tick(self, runner):
        now = time.time()
        if now - self.last_refresh >= self.lease_refresh:
            for sha in list(self.held):
                if self.mine(self.read(sha)):
                    try:
                        os.utime(self.path(sha))
                    except OSError:
                        pass
                else:
                    self.held.pop(sha, None)
            self.last_refresh = now
        if not self.no_more_claims and now - self.last_margin >= self.margin_check:
            self.last_margin = now
            w = walltime()
            # A short job (e.g. 10 min in the debug queue) keeps claiming for its first 3/4.
            margin = min(self.claim_margin, w[0] / 4) if w else self.claim_margin
            if w is not None and w[0] - w[1] < margin:
                self.no_more_claims = True
                append_event(self.pool, "claim-margin", self.node, self.job,
                             walltime_left_s=w[0] - w[1], margin_s=margin)

    def draining(self, runner) -> bool:
        """`pool drain POOL --job ID` names this runner's job: ID, ID.server, node.ID, or a whole
        array as 1234[] (every subjob 1234[N])."""
        for f in self.pool.path("drain.d").glob("*"):
            name = f.name.split(".")[0] if not f.name.startswith(self.node + ".") else f.name[len(self.node) + 1:]
            name = name.split(".")[0]
            if name == self.job or (name.endswith("[]") and self.job.startswith(name[:-1])):
                return True
        return False

    def release_all(self, runner):
        for sha in list(self.held):
            self.release(sha)

    def status(self):
        return [{"sha": sha, "claimed": v["claimed"], "last_start": v["last_start"]}
                for sha, v in self.held.items()]

    def idle_reason(self, runner):
        holders: dict = {}
        for p in self.dir.glob("*.claim"):
            try:
                rec = json.loads(p.read_text())
                key = f"{rec.get('node')}.{rec.get('job')}"
            except (OSError, ValueError):
                key = "?"
            holders[key] = holders.get(key, 0) + 1
        if holders:
            by = ", ".join(f"{k}: {n}" for k, n in sorted(holders.items(), key=lambda kv: -kv[1])[:4])
            return (f"the remaining problems are held by other runners "
                    f"({sum(holders.values())} claims; {by})")
        if self.no_more_claims:
            return "too close to the walltime to claim more problems"
        return None
