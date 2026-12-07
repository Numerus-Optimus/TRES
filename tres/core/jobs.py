"""PBS jobs for a pool: limits, slots, node hours, submitting, stopping, and chaining
(plans/frontend.md, "Runners and jobs"). Stdlib only; no UI code (runners use it).

In the pool:
  jobs.d/NNNNNN.json    the limits, one numbered version per change (created exclusively, so two
                        people never overwrite each other): chain, max_jobs, node_hour_cap,
                        total_cap, walltime, queue, select, cores, account. People set them; the
                        agent cannot (a change via "agent" is refused).
  jobs/slot-K.json      one per live job (K = 1..max_jobs, created exclusively, so at most max_jobs
                        however many submit at once): reserved before qsub (host, pid, time), then
                        the job id; a chain holds one slot, its queued successor in "next".
  jobs/ended/ID.json    a job that ended: when, how long, its node hours (from qstat -x, else the
                        runner's own status file, else the full walltime).
  jobs/chain/ID         made once per job id when its runner chains a successor (a requeued job
                        keeps its id and must not chain twice).
  jobs/lock             a short exclusive lock around a submission (stale after LOCK_STALE s);
                        ~/.tres/jobs.lock does the same across the user's pools (the total cap).

Node hours are counted conservatively: the ended jobs' hours plus every live job's full
walltime (queued successors included) plus the new job's must stay within the pool's cap and,
across every pool the user has, within the total cap.

The PBS commands are qsub, qstat, qdel, or $TRES_QSUB, $TRES_QSTAT, $TRES_QDEL (the checks'
stand-ins, tres/core/tests/fake_pbs.py). Never qsig: on Improv it kills the job.
"""
from __future__ import annotations

import getpass
import json
import os
import re
import socket
import subprocess
import time
from pathlib import Path

from .claims import _hms, _qstat
from .pool import (Pool, PoolError, append_event, create_exclusive, iso, make_dir, pool_key, read_statuses,
                   registered_pools, write_atomic)
from .utils import REPO_ROOT

DEFAULTS = {"chain": False, "max_jobs": 4, "node_hour_cap": 20.0, "total_cap": 100.0, "walltime": "06:00:00",
            "queue": "compute", "select": "1:ncpus=128", "cores": 127, "account": ""}
LOCK_STALE = 120.0           # seconds: a lock older than this was left by a dead process
RESERVE_STALE = 600.0        # seconds: a reservation with no job id after this is reclaimed
QSUB_TIMEOUT = 60
JOB_SCRIPT = REPO_ROOT / "scripts" / "lcrc" / "pool_job.pbs"


def pbs(name: str) -> str:
    return os.environ.get(f"TRES_{name.upper()}", name)


def nodes_of(select: str) -> int:
    m = re.match(r"\s*(\d+)\s*:", str(select or ""))
    return int(m.group(1)) if m else 1


def hms(seconds: float) -> str:
    s = int(round(seconds))
    return f"{s // 3600:02d}:{s // 60 % 60:02d}:{s % 60:02d}"


def qstat_fields(text: str) -> dict:
    """`qstat -f` output -> {field: value} (continuation lines, which start with a tab, joined)."""
    out, last = {}, None
    for line in text.splitlines():
        if line.startswith("\t") and last:
            out[last] += line.strip()
            continue
        m = re.match(r"\s+([\w.]+)\s*=\s*(.*)$", line)
        if m:
            last = m.group(1)
            out[last] = m.group(2).strip()
    return out


def job_number(job_id: str) -> str:
    """'7893091.imgt1' -> '7893091' (what drain.d and the runners' job names use)."""
    return str(job_id).split(".", 1)[0]


class _Lock:
    """An exclusive lock file (create_exclusive); a lock older than LOCK_STALE is taken over."""

    def __init__(self, path: Path, wait: float = 30.0):
        self.path, self.wait = Path(path), wait

    def __enter__(self):
        make_dir(self.path.parent)
        t0 = time.time()
        while True:
            if create_exclusive(self.path, json.dumps({"host": socket.gethostname(), "pid": os.getpid(), "time": time.time()})):
                return self
            try:
                held = json.loads(self.path.read_text())
                if time.time() - float(held.get("time", 0)) > LOCK_STALE:
                    self.path.unlink(missing_ok=True)
                    continue
            except (OSError, ValueError):
                pass
            if time.time() - t0 > self.wait:
                raise PoolError(f"{self.path} is held by another submission; try again")
            time.sleep(0.1)

    def __exit__(self, *exc):
        self.path.unlink(missing_ok=True)


# --------------------------------------------------------------------------- #
# limits
# --------------------------------------------------------------------------- #
def _check_limits(v: dict) -> list[str]:
    errs = []
    if not isinstance(v.get("chain"), bool):
        errs.append("chain is true or false")
    if not (isinstance(v.get("max_jobs"), int) and 1 <= v["max_jobs"] <= 15):
        errs.append("max_jobs is 1 to 15 (Improv runs at most 15 jobs per user)")
    for k in ("node_hour_cap", "total_cap"):
        if not (isinstance(v.get(k), (int, float)) and v[k] > 0):
            errs.append(f"{k} is a positive number of node hours")
    w = _hms(str(v.get("walltime", "")))
    if w is None or not 60 <= w <= 72 * 3600:
        errs.append("walltime is HH:MM:SS, 1 minute to 72 hours")
    if not (isinstance(v.get("queue"), str) and re.fullmatch(r"[A-Za-z0-9_-]{1,32}", v["queue"])):
        errs.append("queue is a PBS queue name")
    if not (isinstance(v.get("select"), str) and re.fullmatch(r"\d+(:[\w=.-]+)*", v["select"])):
        errs.append("select is a PBS select statement, e.g. 1:ncpus=128")
    if not (isinstance(v.get("cores"), int) and 1 <= v["cores"] <= 1024):
        errs.append("cores is the number of solves at once per job")
    if not (isinstance(v.get("account"), str) and re.fullmatch(r"[A-Za-z0-9_.-]{0,64}", v["account"])):
        errs.append("account is a PBS account (project) name")
    return errs


class Limits:
    """The pool's job limits, as numbered versions in jobs.d/ (version 0 = the defaults given)."""

    def __init__(self, pool: Pool, defaults: dict | None = None):
        self.pool = pool
        self.dir = pool.path("jobs.d")
        self.defaults = {**DEFAULTS, **(defaults or {})}

    def versions(self) -> list[tuple[int, Path]]:
        return sorted((int(f.stem), f) for f in self.dir.glob("*.json") if f.stem.isdigit()) if self.dir.is_dir() else []

    def current(self) -> dict:
        for n, f in reversed(self.versions()):
            try:
                v = json.loads(f.read_text())
            except (OSError, ValueError):
                continue
            if not _check_limits(v):
                return v
        return {**self.defaults, "version": 0}

    def set(self, changes: dict, *, via: str, change: str | None = None) -> dict:
        """A new version with `changes`; people only (via "agent" is refused)."""
        if via == "agent":
            raise PoolError("job limits are set by people only, not by the agent")
        unknown = set(changes) - set(DEFAULTS)
        if unknown:
            raise PoolError(f"unknown limit(s) {sorted(unknown)}; known: {sorted(DEFAULTS)}")
        for _ in range(20):
            versions = self.versions()
            base = versions[-1][0] if versions else 0
            cur = self.current()
            new = {**{k: cur.get(k, DEFAULTS[k]) for k in DEFAULTS}, **changes}
            errs = _check_limits(new)
            if errs:
                raise PoolError("; ".join(errs))
            new.update({"version": base + 1, "by": {"user": getpass.getuser(), "via": via, "time": iso(),
                                                    "change": change or ", ".join(f"{k}={v}" for k, v in changes.items())}})
            make_dir(self.dir)
            if create_exclusive(self.dir / f"{base + 1:06d}.json", json.dumps(new, indent=1) + "\n"):
                return new
        raise PoolError("could not write the limits (too many changes at once)")

    def history(self) -> list[dict]:
        out = []
        for n, f in self.versions():
            try:
                v = json.loads(f.read_text())
                out.append({"version": n, **(v.get("by") or {})})
            except (OSError, ValueError):
                pass
        return out


# --------------------------------------------------------------------------- #
# jobs
# --------------------------------------------------------------------------- #
class Jobs:
    """A pool's PBS jobs (see the module's docstring)."""

    def __init__(self, pool: Pool, defaults: dict | None = None):
        self.pool = pool
        self.limits = Limits(pool, defaults)
        self.dir = pool.path("jobs")

    # ---- reading ----
    def _slot_files(self) -> list[Path]:
        return sorted(self.dir.glob("slot-*.json")) if self.dir.is_dir() else []

    def slots(self) -> list[dict]:
        out = []
        for f in self._slot_files():
            try:
                out.append({**json.loads(f.read_text()), "slot": f.stem})
            except (OSError, ValueError):
                continue
        return out

    def ended(self) -> list[dict]:
        d = self.dir / "ended"
        out = []
        for f in sorted(d.glob("*.json")) if d.is_dir() else []:
            try:
                out.append(json.loads(f.read_text()))
            except (OSError, ValueError):
                continue
        return out

    def _write_slot(self, name: str, rec: dict) -> None:
        rec = {k: v for k, v in rec.items() if k != "slot"}
        write_atomic(self.dir / f"{name}.json", json.dumps(rec, indent=1) + "\n")

    @staticmethod
    def _cost(rec: dict) -> float:
        """A live job's node hours, counted in full (its whole walltime)."""
        return float(rec.get("walltime_s") or 0) * int(rec.get("nodes") or 1) / 3600.0

    def usage(self) -> dict:
        ended = sum(float(e.get("node_hours") or 0) for e in self.ended())
        live = 0.0
        for s in self.slots():
            live += self._cost(s) if s.get("job") else 0.0
            live += self._cost(s["next"]) if isinstance(s.get("next"), dict) and s["next"].get("job") else 0.0
        return {"ended_node_hours": round(ended, 4), "live_node_hours": round(live, 4), "node_hours": round(ended + live, 4)}

    def _ended_hours(self, job: str, rec: dict) -> dict:
        """When a job ended and how many node hours it used: qstat -x, else the runner's status
        file, else its full walltime."""
        nodes = int(rec.get("nodes") or 1)
        out = _qstat_x(job)
        if out:
            f = qstat_fields(out)
            used = _hms(f.get("resources_used.walltime", ""))
            if used is not None:
                return {"used_s": used, "node_hours": round(used * nodes / 3600, 4), "from": "qstat -x",
                        "exit_status": f.get("Exit_status"), "started": f.get("stime"), "ended": f.get("mtime")}
            if f.get("job_state") == "F" and not f.get("stime"):
                return {"used_s": 0, "node_hours": 0.0, "from": "qstat -x (never started)", "exit_status": f.get("Exit_status")}
        num = job_number(job)
        for st in read_statuses(self.pool, cleared=True):          # a runner cleared from view still counts
            if str(st.get("job")) == num and st.get("started") and st.get("time"):
                used = _iso_seconds(st["time"]) - _iso_seconds(st["started"])
                return {"used_s": round(used), "node_hours": round(used * nodes / 3600, 4), "from": "the runner's status"}
        return {"used_s": rec.get("walltime_s"), "node_hours": round(self._cost(rec), 4), "from": "its full walltime"}

    def refresh(self) -> list[dict]:
        """Close slots whose jobs ended (a chain's queued successor takes the slot over), and
        reclaim reservations that never got a job id. Returns the slots now."""
        from .claims import pbs_job_gone
        now = time.time()
        for s in self.slots():
            name = s["slot"]
            job = s.get("job")
            if not job:
                if now - float(s.get("reserved_at") or 0) > RESERVE_STALE:
                    (self.dir / f"{name}.json").unlink(missing_ok=True)
                    append_event(self.pool, "job-slot-reclaimed", slot=name, reason="no job id after the reservation")
                continue
            if pbs_job_gone(job) is not True:
                continue
            info = self._ended_hours(job, s)
            make_dir(self.dir / "ended")
            write_atomic(self.dir / "ended" / f"{job_number(job)}.json",
                         json.dumps({**{k: v for k, v in s.items() if k not in ("slot", "next")}, **info, "state": "ended",
                                     "closed": iso()}, indent=1) + "\n")
            nxt = s.get("next") if isinstance(s.get("next"), dict) else None
            if nxt and nxt.get("job") and pbs_job_gone(nxt["job"]) is not True:
                self._write_slot(name, {**nxt, "chained_from": job})      # the chain goes on in this slot
            else:
                if nxt and nxt.get("job"):
                    self._close_quietly(nxt)
                (self.dir / f"{name}.json").unlink(missing_ok=True)
            append_event(self.pool, "job-ended", job=job, node_hours=info["node_hours"], how=info["from"])
        return self.slots()

    def _close_quietly(self, rec: dict) -> None:
        info = self._ended_hours(rec["job"], rec)
        make_dir(self.dir / "ended")
        write_atomic(self.dir / "ended" / f"{job_number(rec['job'])}.json",
                     json.dumps({**rec, **info, "state": "ended", "closed": iso()}, indent=1) + "\n")

    # ---- submitting ----
    def _check_caps(self, lim: dict, extra: float) -> None:
        u = self.usage()
        if u["node_hours"] + extra > float(lim["node_hour_cap"]) + 1e-9:
            raise PoolError(f"this would pass the pool's node-hour cap: {u['ended_node_hours']:.2f} used + "
                            f"{u['live_node_hours']:.2f} for live jobs + {extra:.2f} for this one > {lim['node_hour_cap']}")
        total = extra
        for root in _user_pools(self.pool):
            try:
                total += Jobs(Pool(root)).usage()["node_hours"]
            except (OSError, ValueError):
                continue
        if total > float(lim["total_cap"]) + 1e-9:
            raise PoolError(f"this would pass your total node-hour cap across pools: {total:.2f} > {lim['total_cap']}")

    def submit(self, *, via: str, after: str | None = None, into_slot: str | None = None,
               checkout: str | Path | None = None) -> dict:
        """Submit one job running this pool's runner (scripts/lcrc/pool_job.pbs). With `after`,
        it waits for that job (-W depend=afterany) and goes into `into_slot` as its successor."""
        lim = self.limits.current()
        if not lim.get("account"):
            raise PoolError("no PBS account in the pool's job limits: set it first (people only)")
        wall = _hms(lim["walltime"])
        nodes = nodes_of(lim["select"])
        cost = wall * nodes / 3600.0
        user_lock = Path.home() / ".tres" / "jobs.lock"
        with _Lock(user_lock), _Lock(self.dir / "lock"):
            slots = self.refresh()
            if into_slot is None and len(slots) >= int(lim["max_jobs"]):
                raise PoolError(f"{len(slots)} job(s) already (at most {lim['max_jobs']} at once for this pool)")
            self._check_caps(lim, cost)
            rec = {"state": "reserved", "reserved_at": time.time(), "host": socket.gethostname(), "pid": os.getpid(),
                   "by": getpass.getuser(), "via": via, "walltime_s": wall, "nodes": nodes, "queue": lim["queue"],
                   "after": after}
            if into_slot is None:
                name = None
                for k in range(1, int(lim["max_jobs"]) + 1):
                    if create_exclusive(self.dir / f"slot-{k}.json", json.dumps(rec) + "\n"):
                        name = f"slot-{k}"
                        break
                if name is None:
                    raise PoolError(f"every slot is taken (at most {lim['max_jobs']} jobs at once)")
            else:
                name = into_slot
            job_name = f"tres-{self.pool.meta().get('name', 'pool')}-{name.split('-')[1]}"[:200]
            make_dir(self.pool.path("log.d"))
            # output: a folder, so PBS names each job's file <name>.o<number> (one per job, not one per
            # slot); group-writable in a shared pool (Improv's default qsub arguments say umask 0022);
            # no email (pool_job.pbs asks for one at the end, -m ae)
            args = [pbs("qsub"), "-A", lim["account"], "-q", lim["queue"], "-l", f"select={lim['select']}",
                    "-l", f"walltime={lim['walltime']}", "-N", job_name, "-r", "n", "-m", "n",
                    "-o", str(self.pool.path("log.d")) + "/", "-j", "oe",
                    *(["-W", "umask=007"] if self.pool.shared else []),
                    "-v", ",".join([f"POOL={self.pool.root}", f"TRES_CHECKOUT={Path(checkout or REPO_ROOT)}",
                                    f"TRES_CORES={lim['cores']}"])]
            if after:
                args += ["-W", f"depend=afterany:{after}"]
            args.append(str(Path(checkout or REPO_ROOT) / "scripts" / "lcrc" / "pool_job.pbs"))
            try:
                p = subprocess.run(args, capture_output=True, text=True, timeout=QSUB_TIMEOUT, cwd=str(self.pool.root))
                job = p.stdout.strip().splitlines()[-1].strip() if p.returncode == 0 and p.stdout.strip() else None
                err = p.stderr.strip()
            except subprocess.TimeoutExpired:
                job, err = _find_job_by_name(job_name), "qsub timed out"
            except OSError as e:
                job, err = None, str(e)
            if not job:
                if into_slot is None:
                    (self.dir / f"{name}.json").unlink(missing_ok=True)
                raise PoolError(f"qsub failed: {err[:300] or 'no job id'}")
            rec.update({"state": "submitted", "job": job, "name": job_name, "submitted": iso()})
            if into_slot is None:
                self._write_slot(name, rec)
            else:
                cur = json.loads((self.dir / f"{name}.json").read_text())
                cur["next"] = rec
                self._write_slot(name, cur)
            append_event(self.pool, "job-submitted", job=job, slot=name, via=via, after=after, walltime=lim["walltime"],
                         node_hours=round(cost, 3))
            return {"job": job, "slot": name, "name": job_name, "walltime": lim["walltime"], "node_hours": round(cost, 3),
                    "after": after, "via": via}

    # ---- stopping ----
    def stop(self, job: str, how: str, *, via: str) -> dict:
        """drain: the runner finishes its solves and exits (the job ends); now: qdel (PBS sends
        SIGTERM: the runner archives and leaves, which frees what it held). Either way the job's queued
        successor is deleted (qdel satisfies afterany). Never qsig."""
        if how not in ("drain", "now"):
            raise PoolError("how is drain or now")
        slot = next((s for s in self.slots() if s.get("job") == job), None)
        if slot is None:
            raise PoolError(f"no job {job} in this pool's slots")
        done = []
        nxt = slot.get("next") if isinstance(slot.get("next"), dict) else None
        if nxt and nxt.get("job"):
            _qdel(nxt["job"])
            done.append(f"deleted the queued successor {nxt['job']}")
            self._write_slot(slot["slot"], {**slot, "next": None})
            self._close_quietly(nxt)
        if how == "drain":
            write_atomic(self.pool.path("drain.d", job_number(job)), f"drain requested via {via} {iso()}\n")
            done.append("asked its runner to finish its solves and exit")
        else:
            _qdel(job)
            done.append("deleted it (qdel)")
        append_event(self.pool, "job-stop", job=job, how=how, via=via)
        return {"job": job, "how": how, "done": done}

    # ---- chaining (the runner of a PBS job) ----
    def chain(self, job_id: str, *, work_left: bool, why_not: str | None = None) -> dict | None:
        """At a runner's start in job `job_id`: once per job id, submit its successor (waiting for
        this job) into its slot, if the limits say chain and work is left."""
        make_dir(self.dir / "chain")
        if not create_exclusive(self.dir / "chain" / job_number(job_id), f"{iso()} {socket.gethostname()}\n"):
            return None                                   # chained already (a requeued job keeps its id)
        slot = None
        for s in self.slots():
            nxt = s.get("next") if isinstance(s.get("next"), dict) else None
            if s.get("job") == job_id:
                slot = s
                break
            if nxt and nxt.get("job") == job_id:          # I am the successor and started: the slot is mine
                if s.get("job"):
                    self._close_quietly({k: v for k, v in s.items() if k not in ("slot", "next")})   # my predecessor ended
                slot = {**nxt, "slot": s["slot"], "chained_from": s.get("job")}
                self._write_slot(s["slot"], slot)
                break
        lim = self.limits.current()
        reason = (None if lim.get("chain") else "chaining is off in the job limits") or why_not \
            or (None if work_left else "no work left") or (None if slot else "this job is not in the pool's slots")
        if reason:
            append_event(self.pool, "job-chain-skipped", job=job_id, reason=reason)
            return {"chained": False, "reason": reason}
        try:
            out = self.submit(via="chain", after=job_id, into_slot=slot["slot"])
        except PoolError as e:
            append_event(self.pool, "job-chain-skipped", job=job_id, reason=str(e)[:300])
            return {"chained": False, "reason": str(e)}
        return {"chained": True, **out}

    def cancel_successor(self, job_id: str, reason: str) -> str | None:
        """A runner leaving with nothing to do: its queued successor would start for nothing."""
        for s in self.slots():
            nxt = s.get("next") if isinstance(s.get("next"), dict) else None
            if s.get("job") == job_id and nxt and nxt.get("job"):
                _qdel(nxt["job"])
                self._write_slot(s["slot"], {**s, "next": None})
                self._close_quietly(nxt)
                append_event(self.pool, "job-successor-cancelled", job=job_id, successor=nxt["job"], reason=reason)
                return nxt["job"]
        return None

    def summary(self) -> dict:
        """What the page shows: the limits, the live jobs (with their state from qstat), the ended
        ones, node hours."""
        lim = self.limits.current()
        live = []
        for s in self.refresh():
            row = {k: s.get(k) for k in ("slot", "job", "name", "state", "by", "via", "submitted", "walltime_s", "nodes", "after",
                                         "chained_from")}
            f = qstat_fields((_qstat(s["job"]) or ("", ""))[0]) if s.get("job") else {}
            row.update({"pbs_state": f.get("job_state"), "used": f.get("resources_used.walltime"), "host": (f.get("exec_host") or "").split("/")[0]})
            nxt = s.get("next") if isinstance(s.get("next"), dict) else None
            row["next"] = {"job": nxt.get("job"), "via": nxt.get("via")} if nxt else None
            live.append(row)
        return {"limits": lim, "live": live, "ended": self.ended()[-50:], "usage": self.usage(),
                "limits_history": self.limits.history()[-20:]}


# --------------------------------------------------------------------------- #
def _qstat_x(job: str) -> str | None:
    try:
        p = subprocess.run([pbs("qstat"), "-x", "-f", job], capture_output=True, text=True, timeout=20)
    except (OSError, subprocess.SubprocessError):
        return None
    return p.stdout if p.returncode == 0 and p.stdout.strip() else None


def _qdel(job: str) -> None:
    try:
        subprocess.run([pbs("qdel"), job], capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        pass


def _find_job_by_name(name: str) -> str | None:
    """After a qsub that timed out: did it make a job anyway? (qstat -f of the user's jobs)."""
    try:
        p = subprocess.run([pbs("qstat"), "-f"], capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return None
    job = None
    for line in p.stdout.splitlines():
        m = re.match(r"Job Id:\s*(\S+)", line)
        if m:
            job = m.group(1)
        elif job and re.match(r"\s+Job_Name\s*=\s*(\S+)", line) and line.split("=", 1)[1].strip() == name:
            return job
    return None


def _iso_seconds(s: str) -> float:
    from datetime import datetime
    try:
        return datetime.strptime(s, "%Y-%m-%dT%H:%M:%SZ").timestamp()
    except ValueError:
        return 0.0


def _user_pools(pool: Pool) -> list[str]:
    """This user's pools (the registry), this one included once."""
    seen, out = set(), []
    for p in [str(pool.root), *registered_pools()]:
        k = pool_key(p)
        if k not in seen and Path(p, "pool.json").is_file():
            seen.add(k)
            out.append(p)
    return out
