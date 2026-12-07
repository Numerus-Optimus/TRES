"""Mission Control's view of the pools: the /api/pools and /api/pool/* endpoints of tres.ui.serve.

Reads and writes the pool directories directly (plans: Mission Control, Phase 3); it never talks
to a runner, and a runner never needs it. Which pools: PoolIndex, looked up again on every
request, so pools that start after the helper are found. Changes to the order go through
tres.core.priority as operations (via="mission-control"), so they never undo a change someone
else made at the same moment. Stdlib only.
"""
from __future__ import annotations

import collections
import getpass
import json
import math
import os
import re
import time
import threading
from datetime import datetime, timezone
from pathlib import Path

from tres.core.jobs import Jobs, job_number
from tres.core.pool import (LogArchive, Pool, PoolError, iso, node_name, pool_key, read_statuses,
                            registered_pools, shown)
from tres.core.priority import (Priority, Ranking, op_clear, op_first, op_park, op_pause, op_stop,
                                op_unpark, op_unpause, validate_selector)
from tres.core.tally import Tally
from tres.core.trash import in_trash, restore_pool, trash_pool, trashed_pools
from tres.core.utils import REPO_ROOT

# what this helper's API offers (a hub tells the page)
FEATURES_UI = ("board", "stage", "rerun-solves", "send", "config-options", "pool-cards", "pool-trash")
JOBS_EVERY = 60.0         # seconds between looks at whether a pool's PBS jobs have ended (qstat)
LIVE_RE = re.compile(r"^[A-Za-z0-9_.\[\]-]+/slot-\d{3}$")
READ_MAX = 256 * 1024
KEEP_POOLS = 3            # pools held in memory at once (each ~200 MB at 130,000 attempts)
KEEP_EVENTS = 2000
OPS = {"first", "park", "unpark", "pause", "unpause", "stop", "clear"}
VIA_RE = re.compile(r"[a-z][a-z-]{0,19}")
KEEP_KEYS = 200          # idempotency keys remembered per pool (an aborted POST retried)


def via_of(body) -> str:
    """Who asked, as the page says: "page" (a person) or "agent" (the chat agent); else "page"."""
    v = (body or {}).get("via") or "page"
    if not isinstance(v, str) or not VIA_RE.fullmatch(v):
        raise ApiFail(400, "via must be a short lowercase word (page, agent)")
    return v


QUICK_SOLVES = 1_000_000      # a dry run of more solves than this,
QUICK_CONFIGS = 20_000        # or more configurations, counts them without making them


class ApiFail(Exception):
    """An answer with an error status: {"error": msg}, and `more` for the page."""

    def __init__(self, status, msg, **more):
        super().__init__(msg)
        self.status, self.more = status, more


def pool_status(x: dict, t: dict | None) -> str:
    """One word for how a pool is doing (Mission Control's boxes), from its list entry and tally:
    completed (every solve done); with a runner there: running, paused or stopping; with none:
    empty (no work yet), stopped or paused (the order says so), queued (a PBS job waits), staged
    (only work held in Stage is left), stopped (it ran, and work is left) or ready (not started)."""
    alive = x.get("alive")
    if t is None:                           # its files cannot be read: what the runners say
        return "running" if alive else ("stopped" if x.get("runners") else "ready")
    if t["solves"] and not t["to_run"]:
        return "completed"
    if alive:
        return "stopping" if t["stop"] else "paused" if t["pause"] else "running"
    if not t["solves"]:
        return "empty"
    if t["stop"] or t["pause"]:
        return "stopped" if t["stop"] else "paused"
    if x.get("jobs"):
        return "queued"
    if t["staged"] >= t["to_run"]:
        return "staged"
    return "stopped" if x.get("runners") or t["finished"] else "ready"


def machine_label(pbs) -> str:
    """This machine's name on the page: `machine_label` in the local settings; else "workstation",
    or where jobs run, the cluster's ("Improv"), not the login node's: they all share its disk."""
    from tres.ui import settings
    name = settings.local_settings().get("machine_label")
    if not name and pbs:
        host = str(settings.cluster_settings()["cluster_host"])
        name = host[:1].upper() + host[1:]
    return str(name or "workstation")


class PoolIndex:
    """Every pool the helper can show, found again on each call:
    - the pool it was started with (--pool, TRES_POOL or pool_dir): the default;
    - the pools in `roots` (default: this checkout's pools/, where `python -m tres.core.run` puts them);
    - every pool in the registry (~/.tres/pools): a pool is written there when it is created and
      whenever a runner starts on it, wherever it lives.
    Only these pools can be reached through the API, by their key (pool_key)."""

    def __init__(self, default=None, roots=None, create_dir=None, pbs=None):
        self.pbs = pbs or None                           # this machine's PBS settings: jobs, not local runners
        self.default_root = str(Path(default).expanduser().resolve()) if default else None
        self.roots = [Path(r) for r in ([REPO_ROOT / "pools"] if roots is None else roots)]
        self.create_dir = Path(create_dir) if create_dir else None    # where new pools go
        self._apis: collections.OrderedDict[str, PoolApi] = collections.OrderedDict()
        self._lock = threading.Lock()
        self._tallies: dict = {}                         # key -> (which pool, its Tally)
        self._jobs_at: dict = {}                         # key -> when its PBS jobs were last looked at

    def paths(self) -> dict[str, str]:
        """key -> pool directory, for the pools that exist now (a pool.json)."""
        found = [self.default_root] if self.default_root else []
        for r in self.roots:
            if r.is_dir():
                found += [str(f.parent) for f in sorted(r.glob("*/pool.json"))]
        found += registered_pools()
        out: dict[str, str] = {}
        for p in found:
            k = pool_key(p)
            if k not in out and not in_trash(p) and Path(p, "pool.json").is_file():
                out[k] = str(Path(p).resolve())
        return out

    @staticmethod
    def summary(key: str, root: str) -> dict:
        """What the pool list shows, from the small files only (pool.json, status.d/): never the
        requests or the results, so it stays cheap for many large pools."""
        pool = Pool(root)
        try:
            meta = pool.meta()
        except (OSError, ValueError):
            meta = {}
        sts = read_statuses(pool, cleared=True)        # cleared runners still say it ran, and its last counts
        alive = [s for s in sts if s.get("state") != "exited" and not s.get("silent")]
        latest = max(sts, key=lambda s: s.get("time") or "", default=None)
        counts = (latest or {}).get("counts") or {}
        stale = False
        if latest is not None:              # the order or the work changed after that runner counted?
            try:
                versions = [int(f.name[:-5]) for f in os.scandir(pool.path("priority.d"))
                            if f.name.endswith(".json") and f.name[:-5].isdigit()]
            except OSError:
                versions = []
            if (max(versions, default=0) or None) != ((latest.get("priority") or {}).get("version") or None):
                stale = True
            try:
                req = os.stat(pool.path("requests.d")).st_mtime
                stale = stale or (time.time() - float(latest.get("age_s") or 0)) < req - 1
            except (OSError, ValueError, TypeError):
                pass
        state = "running" if alive else ("stopped" if sts else "not run yet")
        jobs = 0                             # PBS jobs submitted for it whose runner has not left (no qstat)
        if pool.path("jobs").is_dir():
            left = {str(s.get("job")) for s in sts if s.get("state") == "exited"}
            jobs = sum(1 for s in Jobs(pool).slots() if s.get("job") and job_number(s["job"]) not in left)
        sent = [s.get("to") or {} for s in pool.sends()[-1:]]
        return {"created": meta.get("created"), "by": meta.get("by"), "last_run": (latest or {}).get("time"),
                "rate": round(sum(float(s.get("rate_per_min") or 0) for s in alive), 2), "jobs": jobs,
                "sent": {k: sent[0].get(k) for k in ("machine", "name", "key")} if sent else None,
                "key": key, "name": meta.get("name") or Path(root).name, "path": root, "state": state,
                "alive": len(alive), "runners": len(sts), "done": counts.get("done"),
                "pending": counts.get("pending"), "parked": counts.get("parked"),
                "counts": "snapshot" if latest is not None else None, "counts_stale": stale,
                "shared": meta.get("share") == "group",
                "last": (latest or {}).get("time") or meta.get("created"),
                "age_s": None if latest is None else latest.get("age_s")}

    def list(self) -> dict:
        """The pools (running first, then the most recently active) and the one to show first: the
        helper's own pool, else the most recently active running one, else the most recent."""
        pools = [self.describe(self.summary(k, p)) for k, p in self.paths().items()]
        for k in set(self._tallies) - {x["key"] for x in pools}:
            self.forget(k)                    # gone since the last look
        for x in pools:                       # a pool this helper has read: its live counts, not a runner's last snapshot
            api = self._apis.get(x["key"])
            if api is not None and api._work is not None:
                x.update(api.counts(), counts="live", counts_stale=False)
        pools.sort(key=lambda x: x["last"] or "", reverse=True)
        pools.sort(key=lambda x: x["state"] != "running")
        for x in pools:
            x["machine"] = "local"            # this helper's own machine; a hub adds others
        dflt = pool_key(self.default_root) if self.default_root else None
        if dflt not in {x["key"] for x in pools}:
            dflt = pools[0]["key"] if pools else None
        return {"pools": pools, "default": dflt, "default_root": self.default_root,
                "machines": [{"name": "local", "reachable": True, "user": getpass.getuser(), "host": node_name(),
                              "label": machine_label(self.pbs), "pbs": bool(self.pbs), "features": list(FEATURES_UI)}]}

    def describe(self, x: dict) -> dict:
        """A list entry with what its box shows: its tally (tres.core.tally: counted from its files,
        cheap for every pool on every refresh), its status, and when it last changed."""
        which = (x["path"], x["created"])
        hit = self._tallies.get(x["key"])
        if hit is None or hit[0] != which:               # new, or made again in the same place
            hit = self._tallies[x["key"]] = (which, Tally(Pool(x["path"])))
        api = self._apis.get(x["key"])
        try:
            t = hit[1].read(api._work if api is not None else None)
        except Exception:                                # one pool that cannot be read never hides the others
            t = None
        times = (t or {}).pop("times", None) or {}
        at = lambda s: iso(datetime.fromtimestamp(s, timezone.utc)) if s else None
        x["tally"], x["status"] = t, pool_status(x, t)
        x["last_run"] = x["last_run"] or at(times.get("results"))
        x["updated"] = max([s for s in (x["created"], x["last_run"], *map(at, times.values())) if s], default=None)
        left = t["to_run"] - t["staged"] if t else 0
        x["eta_s"] = round(left / x["rate"] * 60) if x["rate"] and x["status"] == "running" else None
        if self.pbs and x["jobs"] and time.time() - self._jobs_at.get(x["key"], 0) > JOBS_EVERY:
            self._jobs_at[x["key"]] = time.time()        # a job that ended by itself leaves its slot: look, aside
            threading.Thread(target=self._look_at_jobs, args=(x["path"],), daemon=True).start()
        return x

    @staticmethod
    def _look_at_jobs(root: str) -> None:
        try:
            Jobs(Pool(root)).refresh()
        except Exception:                                # qstat or the folder not answering: next time
            pass

    def forget(self, key: str) -> None:
        """Drop what is kept of a pool that went (or is made again in the same place)."""
        with self._lock:
            self._apis.pop(key, None)
            self._tallies.pop(key, None)
            self._jobs_at.pop(key, None)

    def api(self, key: str | None) -> "PoolApi":
        """The pool's API, by key; no key = the default pool. Unknown keys are refused."""
        paths = self.paths()
        if not key:
            if self.default_root:
                key = pool_key(self.default_root)
                if key not in paths:
                    raise ApiFail(404, f"{self.default_root} is not a pool (no pool.json)")
            else:
                key = self.list()["default"]
                if key is None:
                    raise ApiFail(404, "no pool found yet")
        if key not in paths:
            raise ApiFail(404, f"no pool {key!r} here (Mission Control lists the pools it can show at /api/pools)")
        with self._lock:
            if key not in self._apis:
                self._apis[key] = PoolApi(paths[key], self.pbs)
                while len(self._apis) > KEEP_POOLS:          # the least recently used goes
                    self._apis.popitem(last=False)
            self._apis.move_to_end(key)
            return self._apis[key]

    def create(self, body) -> dict:
        """A new pool (Mission Control's "Add pool"), in create_dir, linked to this machine's UNO; shared with
        its group when create_dir is a setgid folder (a project directory)."""
        from tres.core.utils import select_uno_bin
        from tres.ui import settings
        name = (body or {}).get("name") or ""
        if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}", name):
            raise ApiFail(400, "a pool name: letters, digits, . _ - (up to 64)")
        if self.create_dir is None:
            raise ApiFail(409, "this helper has no folder for new pools (pools_dirs in the local settings)")
        root = self.create_dir / name
        reuse = (body or {}).get("reuse_from")
        if root.exists():
            old = Pool(root)
            if reuse and old.exists and self._reusable(old, str(reuse)):
                key = pool_key(old.root)
                if str(self.create_dir) not in {str(r) for r in self.roots}:
                    self.roots.append(self.create_dir)
                return {**self.summary(key, str(old.root)), "machine": "local", "shared": old.shared, "reused": True,
                        "uno": {k: v["build"] for k, v in old.uno_bindings().items()}}
            raise ApiFail(409, f"{root} exists already" + (" and holds other work: send it under another name" if reuse else ""))
        try:
            uno = settings.uno_bin() or str(select_uno_bin())
        except FileNotFoundError as e:
            raise ApiFail(409, f"no UNO binary found on this machine for a new pool: set uno_bin in the local settings ({e})")
        try:
            pool = Pool.init(root, uno_bin=uno)
        except (PoolError, OSError) as e:
            raise ApiFail(409, f"could not create the pool: {e}")
        key = pool_key(pool.root)
        if str(self.create_dir) not in {str(r) for r in self.roots}:
            self.roots.append(self.create_dir)
        return {**self.summary(key, str(pool.root)), "machine": "local", "shared": pool.shared,
                "uno": {k: v["build"] for k, v in pool.uno_bindings().items()}}

    def trash(self, body) -> dict:
        """Delete a pool: its folder goes to the .trash beside it (tres.core.trash), and can come
        back (restore, with the "trash" key this returns). Refused while a runner or job uses it;
        `name` must be the pool's, so a stale page never deletes another pool in its place."""
        body = body or {}
        key, name, via = str(body.get("key") or ""), body.get("name"), via_of(body)
        root = self.paths().get(key)
        if root is None:
            raise ApiFail(404, f"no pool {key!r} here")
        if not isinstance(name, str) or not name:
            raise ApiFail(400, "give the pool's name too (name)")
        links = [r / d.name for r in self.roots if r.is_dir() for d in os.scandir(r)
                 if d.is_symlink() and os.path.realpath(d.path) == root]
        if links:
            raise ApiFail(409, f"this pool is listed through a link ({links[0]}): remove the link yourself")
        try:
            out = trash_pool(Pool(root), name=name, via=via)
        except PoolError as e:
            raise ApiFail(409, str(e))
        self.forget(key)
        return out

    def restore(self, body) -> dict:
        """Undo trash: {"trash": the key it returned}."""
        body = body or {}
        path = trashed_pools().get(str(body.get("trash") or ""))
        if path is None:
            raise ApiFail(404, "no such pool in the trash")
        try:
            pool = restore_pool(path, via=via_of(body))
        except PoolError as e:
            raise ApiFail(409, str(e))
        key = pool_key(pool.root)
        self.forget(key)
        return {**self.summary(key, str(pool.root)), "machine": "local"}

    @staticmethod
    def _reusable(pool: Pool, source_key: str) -> bool:
        """A send may go into an existing pool of the same name only if that pool received work from
        the same source before (work sent again), or is empty and never run (a send that stopped
        half-way)."""
        if any((r.get("from") or {}).get("key") == source_key for r in pool.receipts()):
            return True
        return not pool.request_files() and not read_statuses(pool, cleared=True) and pool.cpu() is None

    def handle(self, method: str, sub: str, q: dict, body) -> tuple[int, dict]:
        try:
            api = self.api(q.get("pool"))
        except ApiFail as e:
            return e.status, {"error": str(e)}
        return api.handle(method, sub, q, body)


def default_tag() -> str:
    """The tag of work added without one: build-<date>-<time> (this machine's clock, to the minute;
    the page writes the same, tres.build.defaultTag)."""
    return time.strftime("build-%Y%m%d-%H%M")


class PoolApi:
    """One pool's endpoints. Light enough for a login node (plans/frontend.md): a slim Work read
    incrementally; the order of every attempt computed once per (requests, order version, first
    list) and walked past the done ones; events read from where the last call stopped; one
    request at a time per pool (the server is threaded)."""

    def __init__(self, root, pbs=None):
        self.pool = Pool(root)
        self.root = str(self.pool.root)
        self.prio = Priority(self.pool)
        self.pbs = pbs
        self._work = None
        self._view = None
        self._tags = (None, [])
        self._events: list = []
        self._ev_off: dict = {}
        self._outcomes = None               # Counter of done categories, kept as results arrive
        self._req = None                    # per request: solves named, solves done (latest round)
        self._req_meta: dict = {}           # request id -> what its file says (read once)
        self._keys: collections.OrderedDict = collections.OrderedDict()
        self._mean = None                   # (done count, (mean seconds per solve, n) | None)
        self._index = None                  # the database of finished solves (tres.core.index), and
        self._results = None                # the Results tab's questions to it
        self._board = None                  # the Queue board's columns, per view (see _board_state)
        self._board_new: set = set()        # solves with an attempt done since the board was cut
        self._completed = None              # (requests seen, [(finished, solve)] oldest first)
        self._hay: dict = {}                # solve -> the text a filter searches
        self._filtered: dict = {}           # (column, filter, stamp) -> filtered solves (paging)
        self._pruned_at = 0.0
        self._lock = threading.RLock()

    def work(self):
        with self._lock:
            if self._work is None:
                self._work = self.pool.work(slim=True)
            else:
                if self._work.load_requests():
                    self._req = None          # new requests: progress counted again
                self._absorb(self._work.read_results())
            return self._work

    @property
    def index(self):
        """The pool's database of finished solves, with the rows that have come since the last look."""
        if self._index is None:
            from tres.core.index import Index
            self._index = Index(self.pool)
        self._index.sync()
        return self._index

    @property
    def results(self):
        from tres.ui.results import Results
        index = self.index
        if self._results is None:
            self._results = Results(index)
        return self._results

    def _absorb(self, newly) -> None:
        """Attempts that just became done: outcome counts, request progress and the board follow."""
        w = self._work
        self._board_new.update(w.attempts[a][0] for a in newly if a in w.attempts)
        for a in newly:
            if self._outcomes is not None:
                self._outcomes[w.done[a].category] += 1
            if self._req is not None and a in w.attempts:
                sid, rnd = w.attempts[a]
                s = w.solves[sid]
                if rnd == s["rounds"][-1]:
                    for rid in set(s["requests"]):
                        self._req["done"][rid] += 1

    def outcomes(self) -> dict:
        w = self.work()
        if self._outcomes is None:
            self._outcomes = collections.Counter(d.category for d in w.done.values())
        return dict(self._outcomes)

    def requests(self) -> list:
        """Every request: what its file says and its progress (solves named, and those whose
        latest round is done)."""
        w = self.work()
        if self._req is None:
            total, done = collections.Counter(), collections.Counter()
            for sid, s in w.solves.items():
                latest_done = f"{sid}@{s['rounds'][-1]}" in w.done
                for rid in set(s["requests"]):
                    total[rid] += 1
                    if latest_done:
                        done[rid] += 1
            self._req = {"total": total, "done": done}
        out = []
        for rid in w.request_ids:
            m = self._req_meta.get(rid)
            if m is None:
                try:
                    r = json.loads(self.pool.path("requests.d", f"{rid}.json").read_text())
                except (OSError, ValueError):
                    continue
                st = r.get("settings") or {}
                m = self._req_meta[rid] = {
                    "id": rid, "round": r.get("round"), "again": bool(r.get("again")), "tags": r.get("tags", []),
                    "by": r.get("by"), "via": r.get("via"), "created": r.get("created"),
                    "problems": len(r.get("problems", [])), "configs": r.get("n_configs") or len(r.get("configs", {})),
                    "repeats": int(r.get("repeats", 1)), "uno": st.get("uno"),
                    "time_limit": st.get("time_limit"), "threads": st.get("threads"),
                    "kind": r.get("kind") or "add", "solves_listed": len(r.get("solves") or [])}
            out.append({**m, "solves": self._req["total"][rid], "done": self._req["done"][rid]})
        return out

    def view(self):
        """The ranking and the order of every attempt, for the current requests and order."""
        w = self.work()
        errs: list = []
        cur = self.prio.current(errs)
        key = (len(w.request_ids), cur.get("version"), cur.get("first"))
        v = self._view
        if v is None or v["key"] != key:
            rk = Ranking(w, cur, self.pool.seed, self.prio.read_first(cur.get("first")))
            v = self._view = {"key": key, "rk": rk, "order": rk.order(w.attempts), "start": 0}
        order, done, i = v["order"], w.done, v["start"]
        while i < len(order) and order[i] in done:    # everything before `start` is done
            i += 1
        v["start"] = i
        v["cur"], v["errors"] = cur, errs
        return v

    def events(self, since=None) -> list:
        """Events from every runner, read from where the last call stopped."""
        new = []
        for f in sorted(self.pool.path("events.d").glob("*.jsonl")):
            off = self._ev_off.get(f, 0)
            try:
                size = f.stat().st_size
                if size <= off:
                    continue
                with open(f, "rb") as fh:
                    fh.seek(off)
                    data = fh.read(size - off)
            except OSError:
                continue
            end = data.rfind(b"\n")
            if end < 0:
                continue
            self._ev_off[f] = off + end + 1
            for line in data[:end + 1].decode("utf-8", "replace").splitlines():
                try:
                    new.append(json.loads(line))
                except ValueError:
                    continue
        if new:
            self._events = sorted(self._events + new, key=lambda r: r.get("time", ""))[-KEEP_EVENTS:]
        return [e for e in self._events if since is None or e.get("time", "") > since]

    # ------------------------------------------------------------------ #
    def handle(self, method: str, sub: str, q: dict, body) -> tuple[int, dict]:
        with self._lock:
            try:
                if not self.pool.exists:
                    raise ApiFail(404, f"{self.root} is not a pool (no pool.json)")
                fn = getattr(self, f"{method.lower()}_{sub.replace('-', '_')}", None)
                if fn is None:
                    raise ApiFail(404, f"no endpoint {method} /api/pool/{sub}")
                return 200, (fn(q, body) if method == "POST" else fn(q))
            except ApiFail as e:
                return e.status, {"error": str(e), **e.more}
            except PoolError as e:
                return 409, {"error": str(e)}

    # ---- reading ----
    def counts(self) -> dict:
        """Done, pending (to run: not done, not parked) and parked (not done, its solve parked), from
        the cached view; as a runner's own counts say them."""
        with self._lock:
            v = self.view()
            w, rk = self._work, v["rk"]
            if "parked" not in v:                 # once per view (requests and order version)
                v["parked"] = [a for a in v["order"] if rk.parked(w.attempts[a][0])]
            done = w.done
            parked = sum(1 for a in v["parked"] if a not in done)
            staged = sum(1 for a in v["parked"] if a not in done and w.attempts[a][0] in rk.held)
            return {"done": len(done), "pending": len(w.attempts) - len(done) - parked, "parked": parked,
                    "staged": staged}

    def get_status(self, q):
        v = self.view()
        w, cur, errs = self._work, v["cur"], v["errors"]
        sts = shown(read_statuses(self.pool))          # a runner that exited or was killed is out of view
        alive = [s for s in sts if not s.get("silent")]
        from tres.core.priority import FEATURES
        old = [x["runner"] for x in alive if not set(FEATURES) <= set(x.get("features") or [])]
        return {"pool": self.root, "name": self.pool.meta().get("name"), "attempts": len(w.attempts),
                **self.counts(), "shared": self.pool.shared, "old_runners": old,
                "duplicates": sum(w.duplicates.values()), "runners": sts, "alive": len(alive),
                "priority": {k: cur.get(k) for k in ("version", "pause", "stop", "tiers", "park", "first", "by")},
                "priority_errors": errs, "cpu": self.pool.cpu(),
                "uno": {k: {"build": b["build"]} for k, b in self.pool.uno_bindings().items()},
                "tags": self._tag_list(w), "sent": self.pool.sends()[-10:], "received": self.pool.receipts()[-10:]}

    def _tag_list(self, w) -> list:
        if self._tags[0] != len(w.request_ids):
            self._tags = (len(w.request_ids), sorted({t for s in w.solves.values() for t in s["tags"]}))
        return self._tags[1]

    def get_events(self, q):
        return {"events": self.events(q.get("since"))[-500:]}

    def get_running(self, q):
        out = []
        for s in read_statuses(self.pool):
            if s.get("state") == "exited" or s.get("silent"):
                continue
            for r in s.get("running", []):
                out.append({**r, "runner": s["runner"], "file": f"{s['runner']}/slot-{r['slots'][0]:03d}"})
        return {"running": out}

    def get_tail(self, q):
        f = q.get("file", "")
        if not LIVE_RE.fullmatch(f):
            raise ApiFail(400, "file must be <runner>/slot-NNN")
        path = self.pool.path("live.d", f + ".log")
        if not path.is_file():
            raise ApiFail(404, "no such live file")
        off = max(0, int(q.get("offset") or 0))
        size = path.stat().st_size
        if off > size:                       # the slot started a new solve: start over
            off = 0
        with open(path, "rb") as fh:
            fh.seek(off)
            data = fh.read(min(READ_MAX, size - off))
        text = data.decode("utf-8", "replace")
        return {"text": text, "offset": off + len(data), "size": size,
                "finished": "\n# --- " in ("\n" + text) or text.startswith("# --- ")}

    def get_log(self, q):
        att = q.get("attempt", "")
        if len(att) < 8 or not re.fullmatch(r"[0-9a-f]+(@[0-9_]+)?", att):
            raise ApiFail(400, "give at least 8 characters of an attempt id")
        found = LogArchive.find(self.pool, att)
        if not found:
            raise ApiFail(404, "no archived output for that attempt")
        return {"logs": [{"attempt": a, "status": s, "text": t[-READ_MAX:]} for a, s, t in found[:3]]}

    def get_priority(self, q):
        errs: list = []
        return {"current": self.prio.current(errs), "errors": errs}

    def get_history(self, q):
        return {"history": self.prio.history()[-200:]}

    def get_list(self, q):
        v = self.view()
        w, rk = self._work, v["rk"]
        limit = min(int(q.get("limit") or 50), 500)
        out = []
        order, done = v["order"], w.done
        with_parked = q.get("parked") in ("1", "true")      # by default only what will run (not Stage)
        for i in range(v["start"], len(order)):
            a = order[i]
            if a in done:
                continue
            sid = w.attempts[a][0]
            if not with_parked and rk.parked(sid):
                continue
            s = w.solves[sid]
            out.append({"attempt": a, "problem": w.problems[s["problem"]]["name"],
                        "config": w.configs[s["config"]]["label"], "tier": rk.tier_name(a),
                        "parked": rk.parked(sid)})
            if len(out) >= limit:
                break
        return {"pending": out}

    def get_overview(self, q):
        """What the dashboard shows on each refresh, in one request: status, running solves, what
        runs next, the latest order changes and reports, and the events since `since`."""
        return {"status": self.get_status(q), "running": self.get_running(q)["running"],
                "next": self.get_list(q)["pending"], "history": self.prio.history()[-15:],
                "outcomes": self.outcomes(), "requests": self.requests()[-20:],
                "reports": self.get_reports(q)["reports"][-15:], "events": self.events(q.get("since"))[-500:]}

    # ---- runners here, and PBS jobs (plans/frontend.md, "Runners and jobs") ----
    def _jobs(self):
        from tres.core.jobs import Jobs
        p = self.pbs or {}
        d = {k: p[k] for k in ("account", "queue", "select", "cores", "walltime", "max_jobs", "node_hour_cap") if k in p}
        if "node_hour_cap_total" in p:
            d["total_cap"] = p["node_hour_cap_total"]
        return Jobs(self.pool, d)

    def get_jobs(self, q):
        """PBS jobs (on a machine with PBS settings), else what this machine can do: run here."""
        from tres.core.pool import node_name
        out = {"pbs": bool(self.pbs), "node": node_name(), "runners_here": not self.pbs}
        if self.pbs:
            out.update(self._jobs().summary())
        return out

    def post_jobs_submit(self, q, body):
        if not self.pbs:
            raise ApiFail(409, "this machine has no PBS settings (pbs in the local settings): start a runner here instead")
        n = int((body or {}).get("count", 1))
        if not 1 <= n <= 15:
            raise ApiFail(400, "count is 1 to 15")
        via = via_of(body)
        j = self._jobs()
        out = []
        for _ in range(n):
            try:
                out.append(j.submit(via=via))
            except PoolError as e:
                if not out:
                    raise
                out.append({"refused": str(e)})        # the ones before it stand
                break
        lim = j.limits.current()
        return {"submitted": [x for x in out if "job" in x], "refused": [x["refused"] for x in out if "refused" in x],
                "usage": j.usage(), "node_hour_cap": lim.get("node_hour_cap"), "total_cap": lim.get("total_cap"),
                "walltime": lim.get("walltime"), "chain": lim.get("chain")}

    def post_jobs_stop(self, q, body):
        body = body or {}
        return self._jobs().stop(str(body.get("job", "")), str(body.get("how", "")), via=via_of(body))

    def get_jobs_limits(self, q):
        j = self._jobs()
        return {"limits": j.limits.current(), "history": j.limits.history()[-20:]}

    def post_jobs_limits(self, q, body):
        body = body or {}
        via = via_of(body)
        if via == "agent":
            raise ApiFail(403, "job limits are set by people only, not by the agent")
        changes = body.get("changes")
        if not isinstance(changes, dict) or not changes:
            raise ApiFail(400, "give the changes, e.g. {\"max_jobs\": 2}")
        return {"limits": self._jobs().limits.set(changes, via=via)}

    def post_runner_start(self, q, body):
        """Start a runner on this machine (never on a cluster's login node: there, submit a job)."""
        import subprocess
        import sys as _sys
        from tres.core.pool import append_event, iso, make_dir, node_name, open_pool_file
        if self.pbs:
            raise ApiFail(409, "this machine runs pools in PBS jobs (no solves on a login node): submit a job")
        body = body or {}
        sends = self.pool.sends()
        if sends and not body.get("anyway"):
            to = sends[-1].get("to") or {}
            raise ApiFail(409, f"this pool's work was sent to {to.get('machine')}:{to.get('name')} ({sends[-1].get('time')}), "
                               "to run there: start a runner here too only if you mean to (anyway)")
        cores = int(body.get("cores") or max(1, (os.cpu_count() or 2) - 1))
        if not 1 <= cores <= (os.cpu_count() or 1):
            raise ApiFail(400, f"cores is 1 to {os.cpu_count()}")
        key = body.get("client_key")
        if key and key in self._keys:
            return {**self._keys[key], "repeated": True}
        make_dir(self.pool.path("log.d"))
        out = open_pool_file(self.pool.path("log.d", f"runner-{iso().replace(':', '')}-{os.getpid()}.out"), "a")
        p = subprocess.Popen([_sys.executable, "-m", "tres.core.pool", "run", self.root, "--cores", str(cores), "--quiet"],
                             cwd=str(REPO_ROOT), stdout=out, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                             start_new_session=True)
        out.close()
        res = {"pid": p.pid, "runner": f"{node_name()}.pid{p.pid}", "cores": cores}
        append_event(self.pool, "runner-start", node=node_name(), job="mc", via=via_of(body), pid=p.pid, cores=cores)
        if key:
            self._keys[key] = res
        return res

    def _runner_status(self, runner: str) -> dict:
        for st in read_statuses(self.pool):
            if st.get("runner") == runner:
                return st
        raise ApiFail(404, f"no runner {runner!r} in this pool (a runner that left is gone)")

    def post_runner_stop(self, q, body):
        """SIGTERM to a runner on this machine, checked: its status names it here, and the process
        is `tres.core.pool run` on this pool."""
        import signal as _signal
        from tres.core.pool import append_event, node_name
        body = body or {}
        st = self._runner_status(str(body.get("runner", "")))
        if st.get("state") == "exited":
            raise ApiFail(409, "that runner has exited")
        if st.get("node") != node_name():
            raise ApiFail(409, f"that runner is on {st.get('node')}, not here: drain it, or stop its job")
        pid = int(st.get("pid") or 0)
        try:
            cmd = Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\0")
        except OSError:
            raise ApiFail(409, "that runner's process is gone")
        if b"tres.core.pool" not in cmd or b"run" not in cmd or not any(Path(x.decode(errors="replace")).resolve() == self.pool.root
                                                                        for x in cmd if x.startswith(b"/")):
            raise ApiFail(409, "that process is not this pool's runner")
        os.kill(pid, _signal.SIGTERM)
        append_event(self.pool, "runner-stop", node=node_name(), job="mc", via=via_of(body), runner=st["runner"])
        return {"runner": st["runner"], "signal": "SIGTERM"}

    def post_runner_drain(self, q, body):
        """A runner (here or in a job) finishes its solves, takes nothing new, and exits."""
        from tres.core.jobs import job_number
        from tres.core.pool import append_event, node_name, write_atomic
        body = body or {}
        st = self._runner_status(str(body.get("runner", "")))
        job = job_number(str(st.get("job")))
        write_atomic(self.pool.path("drain.d", job), f"drain requested via {via_of(body)}\n")
        append_event(self.pool, "runner-drain", node=node_name(), job="mc", via=via_of(body), runner=st["runner"])
        return {"runner": st["runner"], "drain": job}

    # ---- sending the work to another machine (tres/ui/send.py) ----
    def get_export_work(self, q):
        """The pool's work (requests, order, first lists; never results) as a bundle, base64."""
        import base64
        import tempfile
        with tempfile.TemporaryDirectory(prefix="tres-export-") as d:
            f = Path(d) / "work.tar.gz"
            info = self.pool.export_work(f)
            data = f.read_bytes()
        return {"bundle": base64.b64encode(data).decode(), "bytes": len(data), "requests": info["requests"],
                "name": self.pool.meta().get("name"), "path": self.root}

    def post_import_work(self, q, body):
        """A bundle's work into this pool: check (say what would happen), or import with the order's
        plan ("plan": a new pool) or this pool's order kept ("keep": work sent again)."""
        import base64
        import binascii
        import tarfile
        import tempfile
        body = body or {}
        try:
            data = base64.b64decode(str(body.get("bundle") or ""), validate=True)
        except (binascii.Error, ValueError):
            raise ApiFail(400, "bundle: a work bundle, base64")
        if not data:
            raise ApiFail(400, "bundle: a work bundle, base64")
        order = body.get("order", "plan")
        if order not in ("all", "plan", "keep"):
            raise ApiFail(400, "order is all, plan or keep")
        source = body.get("source")
        if source is not None and not (isinstance(source, dict) and all(isinstance(source.get(k), str)
                                                                        for k in ("machine", "key", "name", "path"))):
            raise ApiFail(400, "source: {machine, key, name, path}")
        check = bool(body.get("check"))
        with tempfile.TemporaryDirectory(prefix="tres-import-") as d:
            f = Path(d) / "work.tar.gz"
            f.write_bytes(data)
            try:
                rep = self.pool.import_work(f, order=order, check=check, source=source, via=via_of(body))
            except (tarfile.TarError, KeyError, ValueError, TypeError) as e:
                raise ApiFail(400, f"not a work bundle ({type(e).__name__})")
        if not check:
            from tres.core.pool import append_event
            self._req = None
            append_event(self.pool, "received", node=node_name(), job="mc", via=via_of(body), requests=rep["requests"],
                         **({"source": f"{source['machine']}:{source['name']}"} if source else {}))
        return rep

    def post_sent(self, q, body):
        """Record that this pool's work was sent (sent.d/): Mission Control shows it, and asks
        before a runner starts here too."""
        from tres.core.pool import append_event
        body = body or {}
        to = body.get("to")
        if not (isinstance(to, dict) and all(isinstance(to.get(k), str) for k in ("machine", "key", "name", "path"))):
            raise ApiFail(400, "to: {machine, key, name, path}")
        try:
            n = {k: int(body.get(k) or 0) for k in ("requests", "already", "solves")}
        except (TypeError, ValueError):
            raise ApiFail(400, "requests, already and solves are integers")
        rec = self.pool.record_sent({k: to[k] for k in ("machine", "key", "name", "path")}, via=via_of(body), **n)
        append_event(self.pool, "sent", node=node_name(), job="mc", via=via_of(body), to=f"{to['machine']}:{to['name']}",
                     requests=n["requests"])
        return {"sent": rec}

    # ---- the Queue board (plans/queue_board.md; tres/core/board.py) ----
    def _board_state(self) -> dict:
        """Stage and Queue (rank order, one entry per solve), cut once per view and trimmed as
        solves finish; Completed (finish order), rebuilt when requests change, extended as solves
        finish."""
        import bisect
        from tres.core import board
        v = self.view()
        w, rk = self._work, v["rk"]
        fresh_completed = self._completed is None or self._completed[0] != len(w.request_ids)
        if fresh_completed:
            self._completed = (len(w.request_ids), board.completed(w))
        b = self._board
        fresh_board = b is None or b["key"] != v["key"]
        if fresh_board:
            queue, stage, seen = [], [], set()
            done = w.done
            for a in v["order"][v["start"]:]:
                if a in done:
                    continue
                sid = w.attempts[a][0]
                if sid in seen:
                    continue
                seen.add(sid)
                (stage if rk.parked(sid) else queue).append(sid)
            b = self._board = {"key": v["key"], "queue": queue, "stage": stage, "stamp": 0}
        if self._board_new:
            gone = set()
            for sid in self._board_new:
                s = w.solves.get(sid)
                if s is not None and all(f"{sid}@{r}" in w.done for r in s["rounds"]):
                    gone.add(sid)
                    if not fresh_completed:
                        d = w.done.get(f"{sid}@{s['rounds'][-1]}")
                        bisect.insort(self._completed[1], ((getattr(d, "finished", None) or ""), sid))
            if gone and not fresh_board:
                b["queue"] = [x for x in b["queue"] if x not in gone]
                b["stage"] = [x for x in b["stage"] if x not in gone]
            self._board_new = set()
            b["stamp"] += 1
        return b

    def _card(self, sid: str, rk, running: dict) -> dict:
        w = self._work
        s = w.solves[sid]
        st = w.settings.get(s["settings"]) or {}
        att = next((f"{sid}@{r}" for r in s["rounds"] if f"{sid}@{r}" not in w.done), f"{sid}@{s['rounds'][-1]}")
        card = {"solve": sid, "attempt": att, "problem": w.problems[s["problem"]]["name"],
                "config": w.configs[s["config"]]["label"], "config_id": s["config"],
                "settings": f"{st.get('time_limit', 0):g} s · {st.get('threads', 1)} thread{'s' if st.get('threads', 1) != 1 else ''}",
                "repeat": s["repeat"], "round": att.split("@", 1)[1], "rounds": len(s["rounds"]),
                "tags": sorted(s["tags"]), "running": running.get(sid), "parked": rk.parked_by(sid),
                "tier": rk.tier_name(att) if att not in w.done else None, "outcome": None, "finished": None}
        if att in w.done:
            d = w.done[att]
            card.update(outcome=getattr(d, "category", None), finished=getattr(d, "finished", None))
        return card

    def _hay_of(self, sid: str) -> str:
        h = self._hay.get(sid)
        if h is None:
            w = self._work
            s = w.solves[sid]
            h = self._hay[sid] = " ".join([w.problems[s["problem"]]["name"], w.configs[s["config"]]["label"],
                                           *sorted(s["tags"]), sid]).lower()
        return h

    def _column(self, name: str, flt: str, running: dict) -> list:
        b = self._board_state()
        if name == "completed":
            ids = [sid for _, sid in reversed(self._completed[1])]
        elif name == "queue":                    # running solves first (they are not moved), then the order
            ids = [x for x in b["queue"] if x in running] + [x for x in b["stage"] if x in running] \
                  + [x for x in b["queue"] if x not in running]
        else:
            ids = [x for x in b["stage"] if x not in running]
        words = [x for x in flt.lower().split() if x]
        if not words:
            return ids
        key = (name, flt, b["key"], b["stamp"], len(self._completed[1]), tuple(sorted(running)))
        hit = self._filtered.get(name)
        if hit is None or hit[0] != key:
            out = []
            for sid in ids:
                h = self._hay_of(sid)
                if name == "completed":
                    s = self._work.solves[sid]
                    d = self._work.done.get(f"{sid}@{s['rounds'][-1]}")
                    h = f"{h} {getattr(d, 'category', '')}"
                if all(x in h for x in words):
                    out.append(sid)
            hit = self._filtered[name] = (key, out)
        return hit[1]

    def get_board(self, q):
        """The board: for each column asked (stage, queue, completed), a page of cards and the total;
        counts of every column; the order's state; runners on older code (they ignore Stage)."""
        from tres.core import board
        cols = [x for x in (q.get("columns") or "stage,queue,completed").split(",") if x]
        if not cols or set(cols) - {"stage", "queue", "completed"}:
            raise ApiFail(400, "columns: stage, queue, completed")
        try:
            limit = max(1, min(int(q.get("limit") or 100), 500))
            offsets = {c: max(0, int(q.get(f"offset_{c}") or 0)) for c in cols}
        except ValueError:
            raise ApiFail(400, "limit and offset_<column> are integers")
        flt = str(q.get("filter") or "")[:200]
        running = board.running_solves(self.pool)
        b = self._board_state()
        v = self._view
        rk, cur = v["rk"], v["cur"]
        out = {}
        for c in cols:
            ids = self._column(c, flt, running)
            page = ids[offsets[c]:offsets[c] + limit]
            out[c] = {"total": len(ids), "offset": offsets[c], "cards": [self._card(x, rk, running) for x in page]}
        n_run = sum(1 for x in running if x in self._work.solves)
        sts = [x for x in shown(read_statuses(self.pool)) if not x.get("silent")]
        from tres.core.priority import FEATURES
        return {"version": cur.get("version") or 0, "pause": bool(cur.get("pause")), "stop": bool(cur.get("stop")),
                "errors": v["errors"], "filter": flt, "limit": limit,
                "old_runners": [x["runner"] for x in sts if not set(FEATURES) <= set(x.get("features") or [])],
                "counts": {"stage": len([x for x in b["stage"] if x not in running]),
                           "queue": len(b["queue"]) + len([x for x in b["stage"] if x in running]),
                           "running": n_run, "completed": len(self._completed[1])},
                "columns": out}

    def _board_solves(self, body, column: str) -> list:
        """The solves a board change names: ids, or a selection (a column, a filter, a selector)."""
        import re as _re
        from tres.core import board
        ids = body.get("solves")
        if ids is not None:
            if not isinstance(ids, list) or not ids or len(ids) > 10000 \
                    or not all(isinstance(x, str) and _re.fullmatch(r"[0-9a-f]{16}|[0-9a-f]{24}", x) for x in ids):
                raise ApiFail(400, "solves: 1 to 10,000 solve ids (16 or 24 hex characters)")
            return ids
        sel = body.get("select")
        if not isinstance(sel, dict):
            raise ApiFail(400, "give solves (ids) or select {column, filter, selector}")
        col = sel.get("column") or column
        if col not in ("stage", "queue", "completed"):
            raise ApiFail(400, "select.column: stage, queue or completed")
        ids = self._column(col, str(sel.get("filter") or "")[:200], board.running_solves(self.pool))
        if sel.get("selector"):
            errs = validate_selector(sel["selector"])
            if errs:
                raise ApiFail(400, "; ".join(errs))
            m = self._view["rk"].matcher
            ids = [x for x in ids if m.matches(sel["selector"], x)]
        return ids

    @staticmethod
    def _where(body) -> dict:
        pos = body.get("position")
        before, after = body.get("before") or [], body.get("after") or []
        if pos is not None and pos not in ("top", "bottom", "natural"):
            raise ApiFail(400, "position: top, bottom or natural")
        if not all(isinstance(x, list) and len(x) <= 20 and all(isinstance(y, str) for y in x) for x in (before, after)):
            raise ApiFail(400, "before and after: lists of solve ids, nearest first")
        return {"position": pos, "before": before, "after": after}

    def _idempotent(self, body, fn):
        """A repeated client_key returns the first answer (a POST retried after an abort)."""
        key = (body or {}).get("client_key")
        if key is not None:
            if not isinstance(key, str) or len(key) > 200:
                raise ApiFail(400, "client_key must be a short string")
            if key in self._keys:
                return {**self._keys[key], "repeated": True}
        out = fn()
        if key is not None:
            self._keys[key] = out
            while len(self._keys) > KEEP_KEYS:
                self._keys.popitem(last=False)
        return out

    def _after_write(self) -> None:
        self._req = None
        self._filtered = {}
        if time.time() - self._pruned_at > 600:
            self._pruned_at = time.time()
            try:
                self.prio.prune_files()
            except OSError:
                pass

    def post_board_move(self, q, body):
        """Move solves into the Queue (top, bottom, natural, or before/after solves) or to Stage."""
        from tres.core import board
        body = body or {}
        to = body.get("to")
        if to not in ("queue", "stage"):
            raise ApiFail(400, "to: queue or stage")
        where = self._where(body)
        if to == "queue" and not (where["position"] or where["before"] or where["after"]):
            raise ApiFail(400, "say where: position (top, bottom, natural) or before/after")

        def run():
            w = self.work()
            sids = self._board_solves(body, "stage" if to == "queue" else "queue")
            try:
                out = board.move(self.pool, w, sids, to=to, via=via_of(body), running=board.running_solves(self.pool),
                                 **where)
            except board.AnchorGone as e:
                raise ApiFail(409, str(e))
            self._after_write()
            return out
        return self._idempotent(body, run)

    def post_board_rerun(self, q, body):
        """Run finished solves again, each exactly, at a place in the Queue (default the top) or
        held in Stage."""
        from tres.core import board
        body = body or {}
        to = body.get("to") or "queue"
        if to not in ("queue", "stage"):
            raise ApiFail(400, "to: queue or stage")
        where = self._where(body)
        if not (where["position"] or where["before"] or where["after"]):
            where["position"] = "top"

        def run():
            w = self.work()
            sids = self._board_solves(body, "completed")
            out = board.rerun(self.pool, w, sids, to=to, via=via_of(body), **where)
            self._after_write()
            return out
        return self._idempotent(body, run)

    # ---- the Results tab (tres/ui/results.py) ----
    def _labels(self):
        return self.work().configs

    @staticmethod
    def _source(q) -> str:
        from tres.core.classify import TIME_SOURCES
        s = q.get("time_source") or "cpu"
        if s not in TIME_SOURCES:
            raise ApiFail(400, f"time_source is one of {', '.join(TIME_SOURCES)}")
        return s

    def get_results_groups(self, q):
        self.work()
        return {"groups": self.results.summary()}

    def get_results_ranking(self, q):
        labels = self._labels()
        return self.results.ranking(q.get("group"), self._source(q), labels, common=q.get("common") in ("1", "true"))

    def get_results_grid(self, q):
        labels = self._labels()
        sort = q.get("sort") or "name"
        if sort not in ("name", "solved"):
            raise ApiFail(400, "sort is name or solved")
        return self.results.grid(q.get("group"), self._source(q), labels, sort)

    def get_results_profile(self, q):
        labels = self._labels()
        cfgs = [c for c in (q.get("configs") or "").split(",") if c][:8]
        if not cfgs:
            raise ApiFail(400, "give configs (ids, comma-separated, at most 8)")
        return self.results.profile(q.get("group"), self._source(q), labels, cfgs)

    def get_results_compare(self, q):
        labels = self._labels()
        if not q.get("a") or not q.get("b"):
            raise ApiFail(400, "give a and b (two configuration ids)")
        return self.results.compare(q.get("group"), self._source(q), labels, q["a"], q["b"])

    def get_results_cell(self, q):
        """The attempt behind one cell of the grid (a configuration × a problem's name)."""
        w, cid, name = self.work(), q.get("config"), q.get("problem")
        if not cid or not name:
            raise ApiFail(400, "give config and problem")
        hit = self.results.cell(q.get("group"), cid, name)
        if hit is None:
            raise ApiFail(404, "no result there")
        sha, gk, rnd, repeat, cat = hit
        slot, n = w.slots.get((sha, gk.rsplit("|", 1)[0], repeat)), w.configs.number(cid)
        if slot is None or n is None:
            raise ApiFail(404, "no request names that solve")
        return {"attempt": f"{w.sid(slot, n)}@{rnd}", "round": rnd, "category": cat}

    def get_requests(self, q):
        return {"requests": self.requests()}

    def get_reports(self, q):
        out = []
        for d in sorted(self.pool.path("reports").glob("*/*/ranking.md")):
            out.append({"name": d.parent.parent.name, "stamp": d.parent.name})
        return {"reports": out[-200:]}

    def get_report(self, q):
        name, stamp = q.get("name", ""), q.get("stamp", "")
        if not (re.fullmatch(r"[A-Za-z0-9_.-]+", name) and re.fullmatch(r"[0-9_]+", stamp)):
            raise ApiFail(400, "bad report name or stamp")
        f = self.pool.path("reports", name, stamp, "ranking.md")
        if not f.is_file():
            raise ApiFail(404, "no such report")
        return {"name": name, "stamp": stamp, "markdown": f.read_text()[:READ_MAX]}

    def get_sets(self, q):
        return {"sets": sorted(str(p.relative_to(REPO_ROOT)) for p in (REPO_ROOT / "problems/sets").glob("*.json"))}

    # ---- changing ----
    def post_priority(self, q, body):
        op = (body or {}).get("op")
        if op not in OPS:
            raise ApiFail(400, f"op must be one of {sorted(OPS)}")
        sel = body.get("selector") or {}
        if op in ("first", "park", "unpark"):
            if op != "unpark" or sel:
                errs = validate_selector(sel) if sel else ["give a selector"]
                if errs:
                    raise ApiFail(400, "; ".join(errs))
        fn = {"first": lambda: op_first(sel, body.get("name") or None),
              "park": lambda: op_park(sel), "unpark": lambda: op_unpark(sel or None),
              "pause": lambda: op_pause, "unpause": lambda: op_unpause,
              "stop": lambda: op_stop, "clear": lambda: op_clear}[op]()
        change = f"{op} {json.dumps(sel)}" if sel else op
        v = self.prio.apply(fn, via=via_of(body), change=change)
        return {"version": v["version"], "change": change}

    def post_add(self, q, body):
        """Add a request, or with dry_run say what it would do. The work: "problems" (a Build
        spec: {set, names | filters | paths}; or "problem_set", a set's path) × "configs" ("all",
        a list of option objects, or {options, list, include_deferred, inactive}; no presets) with
        time_limit, threads, repeats, again and a tag. A repeated client_key returns the first
        answer (a POST the page or the agent retried after an abort must not add the work twice)."""
        body = body or {}
        if body.get("dry_run"):
            return self._dry_run(body)
        return self._idempotent(body, lambda: self._add(body))

    def _work_args(self, body, most: int | None = None, solves: int | None = None) -> dict:
        """The problems, configurations and settings a request body names (checked). With more than `most`
        configurations (or `solves` solves) they are only counted ("ex" is None)."""
        from tres.ui import library
        if "problems" in body:
            pspec = body["problems"]
        elif "problem_set" in body:
            pspec = {"set": body["problem_set"]}
        else:
            raise ApiFail(400, "give the problems: a set (problems/sets/*.json), with names or filters, or paths")
        bindings = self.pool.uno_bindings()
        version = next(iter(bindings.values()))["version"] if len(bindings) == 1 else None
        try:
            files = library.choose(pspec)
            count = library.count_configs(body.get("configs", "all"), version)
        except library.LibraryError as e:
            raise ApiFail(400, str(e))
        try:
            st = {"time_limit": float(body.get("time_limit", 20)), "threads": int(body.get("threads", 1)),
                  "repeats": int(body.get("repeats", 1)), "again": bool(body.get("again"))}
        except (TypeError, ValueError):
            raise ApiFail(400, "time_limit is a number of seconds; threads and repeats are integers")
        if st["time_limit"] <= 0 or st["threads"] < 1 or st["repeats"] < 1:
            raise ApiFail(400, "time_limit > 0, threads >= 1, repeats >= 1")
        ex = None
        if (most is None or count <= most) and (solves is None or len(files) * count * st["repeats"] <= solves):
            try:
                ex = library.expand_configs(body.get("configs", "all"), version)
            except library.LibraryError as e:
                raise ApiFail(400, str(e))
        set_rel = pspec.get("set") if isinstance(pspec, dict) else str(pspec)
        if set_rel and isinstance(pspec, dict) and pspec.get("paths") is not None:
            try:                                  # exact paths, maybe from several sets: the set's figure only if all are in it
                inset = {p["path"] for p in library.problems(set_rel)}
            except library.LibraryError:
                inset = set()
            if not all(library.repo_rel(f) in inset for f in files):
                set_rel = None
        return {"files": files, "ex": ex, "count": count, "settings": st, "set": set_rel, "version": version}

    def _dry_run(self, body) -> dict:
        a = self._work_args(body, QUICK_CONFIGS, QUICK_SOLVES)
        st = a["settings"]
        if a["ex"] is None:                   # very many: counted from the rows, not one by one
            self.work()
            n = len(a["files"]) * a["count"] * st["repeats"]
            return {"quick": True, "problems": len(a["files"]), "missing": [f.stem for f in a["files"] if not f.is_file()],
                    "configs": a["count"], "deferred": 0, "errors": [], "inactive": [], "config_warnings": [], "config_counts": None,
                    "solves": n, "new": n, "already_done": 0, "already_pending": 0, "uno": None,
                    "estimate": self._estimate(n, a["set"], st["time_limit"]), "worst": self._worst(n, st)}
        pv = self.pool.preview_request(a["files"], [(None, c) for c in a["ex"]["configs"]], include_deferred=True,
                                       work=self.work(), **st)
        pv["deferred"] = a["ex"]["counts"]["deferred"]
        pv["errors"] = pv["errors"] + a["ex"]["errors"]
        pv["inactive"] = a["ex"].get("inactive") or []          # options UNO would ignore (plans/build_options.md)
        pv["config_warnings"] = a["ex"].get("warnings") or []
        pv["config_counts"] = a["ex"]["counts"]
        pv["estimate"] = self._estimate(pv["new"], a["set"], st["time_limit"])
        pv["worst"] = self._worst(pv["new"], st)
        return pv

    def _worst(self, new: int, st: dict) -> dict:
        """The most node hours `new` solves can take: each runs until it is killed (its time limit and
        run_uno's WATCHDOG_S), as many at once as a node's cores hold. "ask": over
        build_defaults.json's ask_node_hours, a person must accept it before the work is added."""
        from tres.core.uno_runner import WATCHDOG_S
        from tres.ui import library
        d = library.defaults()
        lim = self._jobs().limits.current() if self.pbs else None          # elsewhere, as on an Improv node
        cores = int(lim["cores"] if lim else (d.get("cores") or {}).get("improv", 127))
        at_once, per = max(1, cores // st["threads"]), st["time_limit"] + WATCHDOG_S
        hours, over = math.ceil(new / at_once) * per / 3600, float(d.get("ask_node_hours", 100))
        return {"node_hours": math.ceil(hours * 100) / 100, "solves": new, "per_solve_s": per, "at_once": at_once,
                "over": over, "ask": hours > over,
                "caps": {"pool": lim["node_hour_cap"], "all": lim["total_cap"]} if lim else None}

    def _check_accepted(self, body, new: int, st: dict) -> None:
        """Work that could take very many node hours is added only once a person has seen the figure
        and accepted it (accept_node_hours); the chat's agent cannot."""
        w = self._worst(new, st)
        if not w["ask"]:
            return
        got, person = body.get("accept_node_hours"), via_of(body) == "page"
        if person and isinstance(got, (int, float)) and not isinstance(got, bool) and got >= w["node_hours"]:
            return
        raise ApiFail(409, f"not added: in the worst case these {new:,} solves take {w['node_hours']:,} node hours, over {w['over']:g}: "
                      + ("accept that to add them" if person else "only the user can accept that: fill in the Build form and ask them to press Add"), worst=w)

    def _estimate(self, new: int, set_rel, time_limit: float) -> dict:
        """CPU time the new solves would take: this pool's mean per solve when it has results,
        else build_defaults.json's rough figure for the problem set."""
        from tres.ui import library
        w = self._work
        if self._mean is None or self._mean[0] != len(w.done):
            walls = [d.wall for d in w.done.values() if d.wall]
            self._mean = (len(w.done), (sum(walls) / len(walls), len(walls)) if walls else None)
        d = library.defaults()
        sps = d.get("seconds_per_solve", {})
        if self._mean[1]:
            per, src = self._mean[1][0], f"this pool's mean over {self._mean[1][1]:,} solves"
        else:
            per, src = float(sps.get(set_rel) or sps.get("default", 1.0)), "a rough default for this problem set"
        per = min(per, float(time_limit))
        cores = d.get("cores") or {}
        ci, here = int(cores.get("improv", 127)), os.cpu_count() or 1
        sh = new * per / 3600
        out = {"per_solve_s": round(per, 4), "from": src, "solve_seconds": round(new * per, 3),
               "solve_hours": round(sh, 6), "cores_improv": ci, "node_hours_improv": round(sh / ci, 6)}
        if not self.pbs:                      # runners here: how long on this machine (never on a PBS login node)
            out.update(cores_here=here, minutes_here=round(sh * 60 / here, 3))
        return out

    def _add(self, body):
        from tres.core.configs import LARGE
        from tres.ui import library
        a = self._work_args(body, LARGE)
        tag = body.get("tag") or default_tag()              # none given: named by the date and time
        if not isinstance(tag, str) or not re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", tag):
            raise ApiFail(400, "a tag is letters, digits, . _ - (at most 64); or give none: the work is tagged build-<date>-<time>")
        missing = [f.stem for f in a["files"] if not f.is_file()]
        if missing:
            raise ApiFail(409, f"{len(missing)} problem file(s) are not on this machine ({', '.join(missing[:8])}"
                               f"{', ...' if len(missing) > 8 else ''}): push them first")
        if a["ex"] is None:                                  # very many: made one by one, as they are written
            configs = ((None, c) for c in library.stream_configs(body.get("configs", "all"), a["version"]))
        else:
            configs = [(None, c) for c in a["ex"]["configs"]]
        if a["ex"] is not None and not configs:
            raise ApiFail(400, "no configuration left (all deferred or refused): " + "; ".join(a["ex"]["errors"][:3]))
        st = a["settings"]
        to = body.get("to") or "queue"
        if to not in ("queue", "stage"):
            raise ApiFail(400, "to: queue or stage")
        staged: list = []

        def hold(req, new):                   # held before the request exists: no runner starts them meanwhile
            from tres.core import board
            if new is None:
                raise ApiFail(400, "this work is too large to hold in Stage: add it to the Queue (pause the pool first, if it should wait)")
            if new:
                board.hold(self.pool, new, via=via_of(body), change=f"add {tag} to Stage ({len(new)} solves)")
            staged.extend(new)
        out = self.pool.add_request(a["files"], configs, include_deferred=True, tags=[tag], via=via_of(body), work=self.work(),
                                    check_new=lambda new: self._check_accepted(body, new, st), before_write=hold if to == "stage" else None, **st)
        self._after_write()
        return {**out, "to": to, "staged": len(staged), "tag": tag}
