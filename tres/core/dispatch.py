"""The pool runner: keeps the cores busy with the best-ranked pending solves.

  python -m tres.core.pool run POOL [--cores N] [--poll 5] [--shared] ...

Pending solves wait in a ranked list that is rebuilt whenever new requests or a new version of the
order appear (noticed within about a second). Whenever a core is free and this runner has nothing
ready for it, it takes the best-ranked solves no other runner holds (tres/core/claims.py): as many as
it has free cores, and a few seconds of work more while plenty is left. Its launchers (tres/core/launch.py:
processes, one for every 8 cores) run them; this process chooses, and writes the pool's files. So a solve moved to the top of
the Queue is the next to start, on whichever runner frees a core first: when the order changes, every
runner hands back what it has not started. A running solve is never interrupted by a change of order.
See plans/run_queue.md ("Running") and plans/split_by_solve.md.

Signals: SIGUSR1 rereads everything now; SIGTERM (a PBS walltime, qdel) kills the running solves,
archives their partial output and exits, which frees what it held (their attempts stay pending); Ctrl-C
stops starting solves, waits for the running ones and exits.

Every module this runner uses is imported here, at start-up, so editing or pushing the code
while it runs cannot change it half-way. Stdlib only.
"""
from __future__ import annotations

import collections
import getpass
import json
import os
import random
import resource
import signal
import sys
import time
from pathlib import Path

from . import bits
from . import claims as claims_mod
from .launch import ENDED, Launchers
from .local_uno import LocalUno
from .pool import (LogArchive, Pool, PoolError, ResultWriter, append_event, cpu_model,
                   git_state, iso, job_name, node_name, open_pool_file, read_statuses, register_pool,
                   retire_runner, runner_key, write_atomic)
from .priority import FEATURES, Priority, Ranking
from .problem_sets import problem_hash
from .solving import split_preset
from .uno_runner import uno_build_id
from .utils import REPO_ROOT

AHEAD_MAX = 50_000        # solves taken ahead, at most (in a pool of format 1: four for each core)
LOOK_S = 0.1              # how often the folders of requests and of the order are looked at
SETTLE_S = 3.0            # after the order changed, others may be handing back: take nothing ahead
TRIES = 20                # to take solves, when others take some at the same moment
HOLD_ON_S = 15.0          # with nothing to do, wait this long for what others may hand back


# --------------------------------------------------------------------------- #
# Cores and pinning
# --------------------------------------------------------------------------- #
def _cpu_list(text: str) -> list[int]:
    out = []
    for part in text.strip().split(","):
        if not part:
            continue
        if "-" in part:
            a, b = part.split("-")
            out += list(range(int(a), int(b) + 1))
        else:
            out.append(int(part))
    return out


def core_layout() -> tuple[list[list[int]], str]:
    """Physical cores this process may use, each as its logical CPUs, and the kind of CPU:
    'hybrid' (performance cores only are returned) or 'uniform'."""
    allowed = set(os.sched_getaffinity(0))
    sysfs = Path("/sys/devices/system/cpu")
    groups: dict = {}
    for cpu in sorted(allowed):
        sib = None
        for name in ("core_cpus_list", "thread_siblings_list"):
            try:
                sib = (sysfs / f"cpu{cpu}" / "topology" / name).read_text().strip()
                break
            except OSError:
                continue
        groups.setdefault(sib or str(cpu), []).append(cpu)
    cores = [sorted(c) for c in groups.values()]
    try:
        perf = set(_cpu_list(Path("/sys/devices/cpu_core/cpus").read_text()))
    except OSError:
        perf = set()
    if perf:
        cores = [c for c in cores if c[0] in perf] or cores
        return sorted(cores), "hybrid"
    return sorted(cores), "uniform"


def default_cores(layout=None) -> int:
    cores, kind = layout or core_layout()
    return len(cores) if kind == "hybrid" else max(1, len(cores) - 1)


class Rate:
    """How many solves finished lately."""

    KEEP_S = 600

    def __init__(self):
        self._by: collections.deque = collections.deque()        # [second, how many]

    def add(self, n: int = 1, now: float | None = None) -> None:
        t = int(time.time() if now is None else now)
        if self._by and self._by[-1][0] == t:
            self._by[-1][1] += n
        else:
            self._by.append([t, n])
            while self._by[0][0] < t - self.KEEP_S:
                self._by.popleft()

    def within(self, seconds: float) -> int:
        t, n = time.time() - seconds, 0
        for at, k in reversed(self._by):
            if at < t:
                break
            n += k
        return n


# --------------------------------------------------------------------------- #
# The runner
# --------------------------------------------------------------------------- #
class Runner:
    def __init__(self, pool: Pool, *, cores: int | None = None, poll: float = 5.0,
                 idle_exit: float = 0.0, pause_limit: float = 900.0,
                 max_solves: int | None = None, pin: bool = True, shared: bool = False,
                 claim_opts: dict | None = None, claim_ahead: float = 5.0, verbose: bool = True,
                 launchers: int | None = None):
        self.pool = pool.require()
        self.layout = core_layout()
        self.cores = int(cores) if cores else default_cores(self.layout)
        self.poll, self.idle_exit, self.pause_limit = float(poll), float(idle_exit), float(pause_limit)
        self.max_solves, self.pin, self.verbose, self.n_launchers = max_solves, pin, verbose, launchers
        self.node, self.job = node_name(), job_name()
        self.key = runner_key(self.node, self.job)
        # Claims are always on: a runner that ignored them could solve, a second time, what another
        # runner on the same pool holds (found in the rehearsal). `shared` is kept for the scripts'
        # --shared flag; it changes nothing.
        self.claims = claims_mod.SolveClaims(pool, self.node, self.job, **(claim_opts or {}))
        self.claim_ahead = float(claim_ahead)
        self.ready: collections.deque = collections.deque()      # attempts held and not started, best first
        self.picked: dict = {}           # of these: attempt -> its tier's name
        self.ready_at = 0.0              # when they were taken
        self.failed: set = set()         # attempts that failed here, inside TRES: not again before a new ranking
        self.unlucky: set = set()        # attempts whose launcher died: once more
        self.reranked = 0.0              # when the order or the work last changed
        self.lost = False                # others took solves first, every time: not "nothing left"
        self.prio = Priority(pool)
        self.reload = False              # read everything again now
        self.terminating = False
        self.interrupted = False
        self.started = 0
        self.rate = Rate()
        self.running: dict = {}          # number (the `started`-th solve) -> info
        self.free_slots = list(range(self.cores))
        self._dir_stamp, self._dir_at = None, 0.0
        self.blocked: dict = {}          # problem sha or settings key -> reason
        self.paths: dict = {}            # problem sha -> Path on this machine
        self.copies: dict = {}           # UNO's label -> a copy of it on this machine's own disk (tres.core.local_uno)
        self.version: dict = {}
        self.ranking = None
        self._counted = (0.0, 0.0, {"pending": 0, "parked": 0, "by_tier": {}})     # when, how long it took, the counts
        self._chained = False
        self.errors: list = []
        self.last_state, self.status_at = None, 0.0
        self.exit_reason = None

    # ---- output ----
    def say(self, msg: str) -> None:
        if self.verbose:
            print(f"[{iso()}] {msg}", flush=True)

    def event(self, name: str, **detail) -> None:
        append_event(self.pool, name, self.node, self.job, **detail)
        self.say(f"{name} {json.dumps(detail) if detail else ''}".rstrip())

    # ---- checks at start ----
    def check_machine(self) -> None:
        model, kind = cpu_model(), self.layout[1]
        fixed = self.pool.cpu()
        if fixed is None:
            fixed = self.pool.claim_cpu(model, kind)
        if fixed["model"] != model:
            raise PoolError(f"this pool runs on {fixed['model']!r}; this machine is {model!r} "
                            f"(one CPU model per pool)")
        self.cpu = (model, "performance" if kind == "hybrid" else "uniform")
        self.binaries = {}
        for label, b in self.pool.uno_bindings().items():
            try:
                ok = uno_build_id(b["bin"]) == b["build"]
            except OSError:
                ok = False
            self.binaries[label] = b["bin"] if ok else None

    # ---- state ----
    def refresh(self, force: bool = False) -> bool:
        """Read new requests, results and order. New requests or a new order mean a new ranking
        (tres.core.priority.Ranking: a way to walk the work, not a list of it, so it costs little)."""
        rerank = self.work.load_requests() > 0
        new_results = self._read_results()
        errs: list = []
        version = self.prio.current(errs)
        if errs != self.errors:
            self.errors = errs
            if errs:
                self.event("priority-error", errors=errs[:3])
        if version.get("version") != self.version.get("version"):
            self.version = version
            rerank = True
            with open_pool_file(self.pool.path("log.d", f"{self.key}.jsonl"), "a") as fh:
                fh.write(json.dumps({"time": iso(), "version": version.get("version"),
                                     "change": (version.get("by") or {}).get("change")}) + "\n")
        if rerank:
            self.reranked, self.failed = time.time(), set()
        if rerank or force or self.ranking is None:
            first = self.prio.read_first(self.version.get("first"))
            self.ranking = Ranking(self.work, self.version, self.pool.seed, first)
            self.ready.clear()           # handed back (_hand_back), and chosen again by the new order
        return rerank or new_results

    def _read_results(self) -> bool:
        """Read the rows other runners added; whether there were any."""
        newly = self.work.read_results()
        self.claims.results_read()
        return bool(newly)

    def _running(self) -> list:
        return [i["attempt"] for i in self.running.values()]

    def _dirs_changed(self) -> bool:
        """Whether requests.d/ or priority.d/ changed since the last look (a stat each, every
        LOOK_S). New requests and new versions of the order are files created in them,
        so runners notice them within about a second without any signal; qsig with SIGUSR1
        killed a job on LCRC Improv (2026-12-05), so nothing should rely on signals."""
        now = time.monotonic()
        if now - self._dir_at < LOOK_S:
            return False
        stamp, self._dir_at = [], now
        for d in ("requests.d", "priority.d"):
            try:
                st = os.stat(self.pool.path(d))
                stamp.append((st.st_mtime_ns, st.st_size))
            except OSError:
                stamp.append(None)
        changed = self._dir_stamp not in (None, stamp)
        self._dir_stamp = stamp
        return changed

    def problem_path(self, sha: str):
        if sha not in self.paths:
            self.paths[sha] = None
            for rel in self.work.problems[sha]["paths"]:
                p = REPO_ROOT / rel
                try:
                    if p.is_file() and problem_hash(p) == sha:
                        self.paths[sha] = p
                        break
                except OSError:
                    continue
            if self.paths[sha] is None:
                self.blocked[sha] = (f"no file here matches problem {self.work.problems[sha]['name']} "
                                     f"({', '.join(self.work.problems[sha]['paths'][:2])})")
        return self.paths[sha]

    def runnable(self, slot) -> bool:
        """Whether a slot's solves (a problem with settings) can run here."""
        st = self.work.settings[slot.skey]
        if not self.binaries.get(st["uno"]):
            self.blocked[st["uno"]] = (f"UNO {st['uno']} is not linked here or its binary "
                                       f"changed (build {st['build']})")
            return False
        if int(st["threads"]) > self.cores:
            self.blocked[slot.skey] = f"needs {st['threads']} cores, this runner has {self.cores}"
            return False
        return self.problem_path(slot.sha) is not None

    # ---- starting a solve ----
    def start(self, attempt: str) -> bool:
        slot, n = self.work.place(attempt.partition("@")[0])
        st = self.work.settings[slot.skey]
        need = max(1, int(st["threads"]))
        if len(self.free_slots) < need:
            return False
        slots = [self.free_slots.pop(0) for _ in range(need)]
        cpus = set()
        for i in slots:
            if i < len(self.layout[0]):
                cpus.add(self.layout[0][i][0])
        cfg = self.work.configs.at(n)
        preset, opts = split_preset(cfg["options"])
        name, at = self.work.problems[slot.sha]["name"], iso()
        self.started += 1
        self.running[self.started] = {"attempt": attempt, "slots": slots, "started": at, "problem": name, "config": cfg["label"],
                                      "tier": self.picked.get(attempt) or self.ranking.tier_name(attempt)}
        self.launchers.submit({
            "no": self.started, "slot": slots[0], "cpus": cpus if self.pin else None, "threads": need, "path": str(self.problem_path(slot.sha)),
            "options": opts, "preset": preset, "uno": self.binaries[st["uno"]], "copy": self.copies.get(st["uno"]), "time_limit": st["time_limit"],
            "head": f"# attempt {attempt} problem {name} config {cfg['label']} threads {need} node {self.node} job {self.job} started {at}",
            "ids": self.pool._id_fields(self.work, attempt, (slot, n), node=self.node, job=self.job, started=at, finished="", cpu=self.cpu, commit=self.commit)})
        return True

    # ---- taking solves (tres/core/claims.py) ----
    def fill(self) -> None:
        """Start the solves this runner has ready on its free cores, best first; with none ready, take some."""
        if time.time() - self.claims.looked > 20.0:      # it may have hung, and been taken for gone
            self.claims.look()
            self._if_dropped()
        while self.free_slots and not self._enough():
            if not self.ready and not self._take():
                return
            a = self.ready[0]
            if a in self.work.done:              # finished elsewhere meanwhile
                self.ready.popleft()
                continue
            if not self.start(a):
                return                           # strict order: wait for enough free cores
            self.ready.popleft()

    def _enough(self) -> bool:
        return self.max_solves is not None and self.started >= self.max_solves

    def _rate(self) -> float:
        """Solves finished a second, over the last 10 s."""
        return self.rate.within(10.0) / min(10.0, max(1.0, time.time() - self.t_start))

    def _held_by(self, others):
        """slot -> those of its solves that others hold, as bits: the ranges only, so that a long one need
        not be gone through solve by solve."""
        memo: dict = {}

        def held(slot) -> int:
            x = memo.get(slot)
            if x is None:
                x = 0
                for lo, hi in others.ranges.get((slot.id, slot.rounds[0].name), ()) if len(slot.rounds) == 1 else ():
                    x |= self.work.configs.between(lo, hi)
                memo[slot] = x
            return x
        return held if others.ranges else None

    def _pick(self, ask: bool = False) -> tuple[list, set]:
        """The best-ranked attempts no live runner holds, as many as this runner should take now: enough
        for its free cores (k); and while plenty is left, a few seconds of work ahead, but never more
        than its share of half of what is free in the best one's tier (the solves placed by hand are a
        tier), so that a few placed first, or the last ones, are not held by a runner with no core free.
        And those of them before which others were left out (tres.core.claims)."""
        k, few = len(self.free_slots), 4 * self.cores
        ahead = 0
        if self.max_solves is None and (time.time() - self.reranked > SETTLE_S or self.claims.runners() == 1):
            ahead = min(few if self.work.fmt < 2 else max(few, AHEAD_MAX), int(self.claim_ahead * self._rate()))
        most, share = k + ahead, 2 * self.claims.runners()
        others, mine = self.claims.others(ask), {*self._running(), *self.ready}
        picks, cores, tier, free = [], 0, None, 0          # free: attempts of the best tier seen free
        left, cuts, last = {}, set(), {}                   # slot -> its solves left to run, when chosen from; its last one picked
        for t, a, slot, n in self.ranking.run(self.runnable, self._held_by(others)):
            if a in others or a in mine or a in self.failed:
                continue
            if cores < most:
                need = max(1, int(self.work.settings[slot.skey]["threads"]))
                picks.append((a, need, t))
                cores += need
                before = last.get(slot, n)
                if n > before + 1:
                    if slot not in left:
                        x = slot.pend()
                        left[slot] = x.to_bytes((x.bit_length() + 7) >> 3, "little")
                    if bits.between(left[slot], before + 1, n):
                        cuts.add(a)
                last[slot] = n
            elif not ahead or free >= share * most:
                break
            elif ahead > few:                              # (too many to look at each)
                theirs = len(mine) + self.claims.others_hold()
                free = max(free, self.ranking.left_in(tier, share * most + theirs, self.runnable) - theirs)
                break
            tier = t if tier is None else tier
            if t == tier:
                free += 1
            elif cores >= most:
                break
        limit, out, got = max(k, min(most, free // share)), [], 0
        if self.max_solves is not None:
            picks = picks[:max(0, self.max_solves - self.started)]
        self.picked, names = {}, {}
        for a, need, t in picks:
            if got >= limit:
                break
            out.append(a)
            got += need
            if t not in names:
                names[t] = self.ranking._tier_name(t)
            self.picked[a] = names[t]
        return out, cuts

    def _take(self) -> bool:
        """Take the next solves; whether there were any."""
        c, self.lost, ask = self.claims, False, False
        if c.no_more_claims:
            return False
        for i in range(TRIES):
            if self.terminating:
                return False
            c.look()
            if c.need_results():
                self._read_results()
            v, (picks, cuts) = c.version, self._pick(ask)
            if c.need_results():                 # a runner was found gone: what it finished, first
                continue
            if not picks:
                if ask or self.running:
                    return False
                ask = True                       # about to have nothing to do: are the others really there?
                continue
            if c.publish(self._running() + picks, max(0, len(picks) - len(self.free_slots)), v, cuts):
                self.ready, self.ready_at = collections.deque(picks), time.time()
                return True
            time.sleep(random.uniform(0, 0.02 * (i + 1)))
        self.lost = True
        return False

    def _if_dropped(self) -> None:
        """It hung, and others took it for gone: what it had not started may be theirs now."""
        if self.claims.dropped:
            self.ready.clear()
            self.claims.dropped = False

    def _hand_back(self) -> None:
        """Hand back what this runner holds and will not start now: what was ready when the order
        changed (or the pool paused, ...), or has been for too long; what failed here."""
        c = self.claims
        self._if_dropped()
        if self.ready and time.time() - self.ready_at > max(2.0, 2 * self.claim_ahead):
            keep = 1 if self.free_slots else 0   # one that waits for more free cores stays
            self.ready, self.ready_at = collections.deque(list(self.ready)[:keep]), time.time()
        if len(c.mine) == len(self.running) + len(self.ready):       # (as nearly always: these are the ones)
            return
        holds = self._running() + list(self.ready)
        if not c.mine.issubset(holds) and not c.publish(holds, len(self.ready), c.version):
            c.look()                             # another runner wrote first: the next time round

    # ---- results ----
    def collect(self, timeout: float) -> None:
        """Record the solves that ended, waiting up to `timeout` seconds for one."""
        done, rows, logs = [], [], []
        for no, category, row, log, error in self.launchers.collect(timeout):
            info = self.running.pop(no)
            self.free_slots += info["slots"]
            attempt = info["attempt"]
            if error is not None:         # inside TRES: record nothing, keep pending
                if not self.terminating:
                    (self.unlucky if error == ENDED and attempt not in self.unlucky else self.failed).add(attempt)
                    self.event("solve-error", attempt=attempt, error=error)
                continue
            logs.append((attempt, log, "interrupted" if self.terminating else "finished"))
            if not self.terminating:
                done.append(attempt)
                rows.append(row)
        self.free_slots.sort()
        if rows:
            self.writer.write_text("".join(rows))
        if logs:
            self.archive.append(logs)
        for attempt in done:
            self.work.mark_done(attempt, {})
            self.claims.finished(attempt)
        if done:
            self.rate.add(len(done))

    # ---- status ----
    def counts(self) -> dict:
        now, (at, took, left) = time.time(), self._counted
        if self.ranking is not None and now - at >= 50 * took:       # at most a fiftieth of the time goes into counting
            t0 = time.perf_counter()
            left = self.ranking.counts()
            self._counted = (now, time.perf_counter() - t0, left)
        tiers = dict(left["by_tier"])
        for i in self.running.values():                              # running attempts are not pending
            if tiers.get(i["tier"], 0) > 1:
                tiers[i["tier"]] -= 1
            else:
                tiers.pop(i["tier"], None)
        return {"attempts": self.work.n_attempts, "done": self.work.n_done,
                "running": len(self.running), "pending": sum(tiers.values()), "parked": left["parked"],
                "pending_by_tier": tiers, "duplicates": sum(self.work.duplicates.values())}

    def write_status(self, state: str) -> None:
        """The runner's status file, about once a second: others see by it that the runner is there
        (its lease, tres/core/claims.py)."""
        now = time.time()
        if state == self.last_state and now - self.status_at < 1.0:
            return
        self.status_at = now
        recent = self.rate.within(600.0)
        rate = recent / (min(600.0, now - self.t_start) / 60.0) if recent and now > self.t_start else 0.0
        counts = self.counts()
        eta = (counts["pending"] / rate * 60.0) if rate > 0 else None
        st = {"runner": self.key, "node": self.node, "job": self.job, "pid": os.getpid(), "user": getpass.getuser(),
              "started": self.started_iso, "time": iso(), "state": state, "cores": self.cores,
              "cpu": {"model": self.cpu[0], "core_kind": self.cpu[1]},
              "tres_commit": self.commit[0], "tres_dirty": self.commit[1],
              "running": [{k: i[k] for k in ("attempt", "problem", "config", "tier", "started", "slots")}
                          for i in self.running.values()],
              "counts": counts, "rate_per_min": round(rate, 2),
              "eta_s": round(eta) if eta is not None else None,
              "priority": {"version": self.version.get("version"), "errors": self.errors},
              "blocked": dict(list(self.blocked.items())[:20]),
              "starting": {"at_a_time": self.launchers.gate.width} if hasattr(self.launchers, "gate") else None,
              "lease": self.claims.lease, "claims": {**self.claims.status(), "ready": len(self.ready)},
              "features": list(FEATURES)}
        write_atomic(self.pool.path("status.d", f"{self.key}.json"), json.dumps(st, indent=1) + "\n")
        if state != self.last_state:
            self.last_state = state

    # ---- signals ----
    # These only set plain flags. One that took a lock (a threading.Event has one) and was interrupted by the same
    # signal again, as `timeout` sends it, waited for itself for ever (Improv, 2026-12-07).
    def _on_usr1(self, *_):
        self.reload = True

    def _on_term(self, *_):
        self.terminating = True
        self.reload = True

    def _on_int(self, *_):
        self.interrupted = True
        self.reload = True

    # ---- main loop ----
    def check_others(self) -> None:
        """Runners of older TRES (before 2026-12-08) would not see all this one's claims."""
        old = [st.get("runner") for st in read_statuses(self.pool) if st.get("state") != "exited" and not st.get("silent")
               and not (st.get("lease") and "claim-ranges" in (st.get("features") or ())) and st.get("runner") != self.key]
        if old:
            msg = f"{', '.join(map(str, old[:3]))} run{'s' if len(old) == 1 else ''} older TRES, which would run the same solves: drain {'it' if len(old) == 1 else 'them'} first"
            self.event("error", error=msg)
            raise PoolError(msg)

    def run(self) -> int:
        self.check_machine()
        self.check_others()
        self.commit = git_state()
        self.t_start = time.time()
        self.started_iso = iso()
        local = LocalUno()
        try:
            for label, binary in self.binaries.items():
                if binary:
                    self.copies[label], said = local.bring(binary, self.pool.uno_bindings()[label]["build"])
                    if said:
                        self.event("uno-copied" if self.copies[label] else "uno-copy-failed", uno=label, **said)
            xalt, said = local.bring_xalt()
            if said:
                self.event("xalt-copied" if xalt else "xalt-copy-failed", **said)
            self.launchers = Launchers(self.pool, self.cores, self.node, self.job, self.n_launchers, local.dir, xalt)       # before anything large is read: it forks
            try:
                return self._run()
            finally:
                self.launchers.close()
        finally:
            local.remove()

    def _run(self) -> int:
        self.work = self.pool.work(bits=True)
        self.claims.left_in = self.work.left_in
        self.writer = ResultWriter(self.pool, self.node, self.job)
        self.archive = LogArchive(self.pool, self.node, self.job)
        signal.signal(signal.SIGUSR1, self._on_usr1)
        signal.signal(signal.SIGTERM, self._on_term)
        signal.signal(signal.SIGINT, self._on_int)
        self.event("started", cores=self.cores, pid=os.getpid(), cpu=self.cpu[0],
                   tres_commit=self.commit[0][:12], launchers=self.launchers.n)
        register_pool(self.pool)                  # so Mission Control finds it, wherever it is
        self.write_status("starting")             # before it can hold anything: its lease
        cleaned = self.claims.start()
        if cleaned:
            self.event("cleaned-claims", leftovers=len(cleaned))
        idle_since = None
        last_refresh = 0.0
        code = 0
        try:
            while True:
                now = time.time()
                if self._dirs_changed():          # a new request or order version: now, not at the poll
                    self.reload = True
                if self.reload or now - last_refresh >= self.poll:
                    self.reload = False
                    self.refresh()
                    last_refresh = now
                if self.terminating:
                    self.exit_reason = "sigterm"
                    break
                self.claims.tick()
                v = self.version
                stopping = bool(v.get("stop")) or self.interrupted or self.claims.draining()
                paused = bool(v.get("pause"))
                max_reached = self._enough()
                self.lost = False
                if not (stopping or paused or max_reached):
                    self.fill()
                else:
                    self.ready.clear()
                self._hand_back()
                if not self._chained:                # a PBS job with something to do: queue its successor (once)
                    self._chained = True
                    self._chain()
                if not self.running:
                    if stopping:
                        self.exit_reason = ("stop" if v.get("stop") else
                                            "interrupted" if self.interrupted else "drain")
                        break
                    if max_reached:
                        self.exit_reason = "max-solves"
                        break
                    if paused:
                        since = v.get("pause_since") or self.started_iso
                        if idle_since is None:
                            idle_since = now
                            self.event("paused", since=since)
                        if now - idle_since >= self.pause_limit:
                            self.exit_reason = "paused too long"
                            break
                    else:
                        # nothing running and nothing started: check again with a fresh read
                        self.refresh(force=True)
                        self.fill()
                        if self.running or self.lost:
                            idle_since = None
                        else:
                            reason = self.idle_reason()
                            if idle_since is None:
                                idle_since = now
                                self.event("idle", reason=reason)
                            patience = HOLD_ON_S if self.claims.others_ready(self.work.done) else 0.0
                            if now - idle_since >= max(self.idle_exit, patience):
                                self.exit_reason = f"nothing runnable: {reason}"
                                break
                else:
                    if idle_since is not None:
                        self.event("busy")
                    idle_since = None
                self.write_status("paused" if paused else "stopping" if stopping else
                                  "idle" if not self.running else "running")
                self.collect(0.05 if self.lost else min(self.poll, 1.0))
        except PoolError as exc:
            self.event("error", error=str(exc))
            code = 2
            self.exit_reason = "error"
        finally:
            end = time.monotonic() + 30
            while self.running and not self.launchers.broken and time.monotonic() < end:
                if self.terminating:
                    self.launchers.kill()            # (again: one may just have been starting)
                try:
                    self.collect(1.0)
                except PoolError:
                    break
            self.launchers.close()
            self.writer.close()
            self.archive.close()
            self._unchain()
            for leave in (lambda: self.write_status("exited"), lambda: retire_runner(self.pool, self.key), self._tidy):
                try:
                    leave()                              # gone from view (the file kept as the record): what it held is free
                except Exception:
                    pass
            self.event("exited", reason=self.exit_reason, solves_started=self.started, claims=self.claims.status(),
                       **({"starting_at_a_time": self.launchers.gate.width} if hasattr(self.launchers, "gate") else {}),
                       mb=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss // 1024)
        return code

    def _tidy(self) -> None:
        """The last runner to leave a pool deletes the old versions of the claims. One that was killed
        leaves its status behind: it counts as there until that is so old that others take its solves."""
        if not any(st.get("state") != "exited" and not st["gone"] and st["age_s"] is not None
                   and st["age_s"] < self.claims.stale_after for st in read_statuses(self.pool)):
            self.claims.tidy()

    # ---- PBS jobs: chaining (plans/frontend.md, "Runners and jobs") ----
    def _chain(self) -> None:
        """In a PBS job whose pool's limits say chain: submit the successor that waits for this
        job (-W depend=afterany), so the work goes on after the walltime; once per job id."""
        job = os.environ.get("PBS_JOBID")
        if not job:
            return
        from .jobs import Jobs
        v = self.version
        why_not = "the pool is stopped" if v.get("stop") else "the pool is paused" if v.get("pause") else None
        try:
            # with nothing to do here (others hold the rest) a successor would only find the same
            res = Jobs(self.pool).chain(job, work_left=bool(self.running or self.ready or self.lost), why_not=why_not)
        except Exception as exc:                  # chaining must never stop the solving
            self.event("error", error=f"chaining: {exc}"[:300])
            return
        if res and res.get("chained"):
            self.event("job-chained", successor=res["job"], walltime=res["walltime"])

    def _unchain(self) -> None:
        """Leaving because the pool was stopped, drained, paused too long or has no work left:
        the queued successor would start for nothing, so delete it. Not at the walltime (SIGTERM,
        or idle because too close to it to claim more), nor on an error: then it carries on."""
        job = os.environ.get("PBS_JOBID")
        r = self.exit_reason or ""
        if not job:
            return
        if not (r in ("stop", "drain", "max-solves", "paused too long")
                or (r.startswith("nothing runnable") and not self.ranking.counts()["pending"])):     # nothing left but parked work
            return
        from .jobs import Jobs
        try:
            Jobs(self.pool).cancel_successor(job, reason=self.exit_reason)
        except Exception as exc:
            self.event("error", error=f"cancelling the successor: {exc}"[:300])

    def idle_reason(self) -> str:
        left = self.ranking.counts()
        if not left["pending"] and not left["parked"]:
            return "all done"
        if self.blocked:
            return "blocked: " + "; ".join(list(self.blocked.values())[:3])
        if not left["pending"]:
            return f"only parked solves left ({left['parked']}" + (f", {left['held']} of them in Stage)" if left["held"] else ")")
        return self.claims.idle_reason(self.work.done) or "nothing this runner can start"


def run_pool(pool_dir, **kw) -> int:
    return Runner(Pool(pool_dir), **kw).run()


if __name__ == "__main__":
    sys.exit(run_pool(sys.argv[1]))
