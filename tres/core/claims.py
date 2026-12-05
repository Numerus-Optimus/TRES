"""Claims: several one-node runners sharing a pool divide the work by claiming whole problems.

A runner creates claims/<problem sha>.claim exclusively (only one runner can), reads it back,
and then runs that problem's solves; all configurations of a problem run on the node holding it
(plans/run_queue.md, Phase 2). The holder refreshes the claim's modification time every
`lease_refresh` seconds; a claim not refreshed for `stale_after` seconds is stale and another
runner takes it over by renaming it away (only one rename can succeed) and claiming afresh.
A claim whose holder has started none of its solves for `idle_after` seconds may also be taken
over, by a runner with free cores and nothing else to claim. Claims are released when the
problem has nothing pending left, on SIGTERM, and when the runner leaves.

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


def walltime_left(job_id: str | None = None) -> int | None:
    """Seconds left before this PBS job's walltime, from `qstat -f` (TRES_QSTAT overrides the
    command, for tests); None outside PBS or if unknown."""
    job_id = job_id or os.environ.get("PBS_JOBID")
    if not job_id:
        return None
    cmd = os.environ.get("TRES_QSTAT", "qstat")
    try:
        out = subprocess.run([cmd, "-f", job_id], capture_output=True, text=True, timeout=20).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    req = used = None
    for line in out.splitlines():
        line = line.strip()
        if line.startswith("Resource_List.walltime"):
            req = _hms(line.split("=", 1)[1])
        elif line.startswith("resources_used.walltime"):
            used = _hms(line.split("=", 1)[1])
    if req is None:
        return None
    return req - (used or 0)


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

    def _claim(self, sha, runner, how="claimed") -> bool:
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
            append_event(self.pool, how, self.node, self.job, problem=rec["problem"])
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
        return self._claim(sha, runner, how=f"took-over-{why}")

    def _age(self, sha) -> float | None:
        try:
            return time.time() - self.path(sha).stat().st_mtime
        except OSError:
            return None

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
            left = walltime_left()
            if left is not None and left < self.claim_margin:
                self.no_more_claims = True
                append_event(self.pool, "claim-margin", self.node, self.job, walltime_left_s=left)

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
        others = [p for p in self.dir.glob("*.claim")]
        if others:
            return f"the remaining problems are held by other runners ({len(others)} claims)"
        return None
