#!/usr/bin/env python3
"""The solve pool: independent solves, added at any time and reordered while runners work.

A pool is a directory (see plans/run_queue.md, "The pool on disk"):

  pool.json                    written by `pool init`: format, name, seed, created, share
                               (rewritten only by `pool share`)
  uno.d/<label>.json           UNO version label -> binary and build id (one file per label)
  cpu.json                     the CPU model, fixed by the first runner (created exclusively)
  requests.d/<stamp>-<host>-<pid>.json   one file per `pool add`, never changed; the configurations of a
                               large one are in .db beside it (tres.core.configs)
  priority.d/NNNNNN.json       the order, one numbered file per version (tres.core.priority)
  claims/held-<n>.json         which runner holds which solves; only the newest counts (tres.core.claims)
  results.d/<node>.<job>.csv   one row per finished solve, one file per runner
  done.d/<n>.bin               which solves are done, as bits, once there are millions (tres.core.snapshot)
  logs.d/<node>.<job>.log.gz   every solve's full UNO output (gzip member per solve) + .idx
  live.d/<node>.<job>/slot-NN.log   the output of the solve running in each core slot
  status.d/<node>.<job>.json   what each runner is doing (rewritten every poll)
  events.d/<node>.<job>.jsonl  each runner's state changes (started, idle, exited, ...)
  log.d/<node>.<job>.jsonl     the priority versions each runner applied
  reports/<name>/<stamp>/      rankings over selections of finished solves (tres.core.report)

One writer per file: requests are written once, priority versions are created exclusively,
and every runner writes only its own files. A pool shared with its group ("share": "group", the
default in a setgid folder such as a project directory; `pool share` for an existing one) has
every file TRES writes 0660 and every folder 2770, so anyone in the group can read and change
it. Stdlib only.
"""
from __future__ import annotations

import collections
import contextlib
import csv
import getpass
import gzip
import hashlib
import io
import json
import mmap
import os
import random
import re
import shutil
import socket
import stat
import sys
import tarfile
import tempfile
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

from . import bits
from .configs import LARGE, ConfigWriter
from .problem_sets import load_problem_set, problem_hash
from .search_space import deferred_relation, match_preset, short_label, validate_config
from .solving import RESULT_FIELDS, config_errors
from .uno_runner import DEFAULT_TIME_LIMIT, uno_build_id, uno_version
from .utils import REPO_ROOT, project_path

# How a pool names its solves (solve_id). 2, since 2026-12-07: names that say which problem and configuration
# they mean, so that nothing needs to look them up. Pools made before keep 1.
POOL_FORMATS = (1, 2)
POOL_FORMAT = 2
REQUEST_FORMAT = 1
DIRS = ("uno.d", "requests.d", "priority.d", "priority.d/first", "claims", "results.d",
        "logs.d", "live.d", "status.d", "events.d", "log.d", "reports", "drain.d")
ID_COLUMNS = ["attempt", "solve", "round", "repeat", "problem", "problem_sha", "config_id",
              "uno_build", "time_limit", "threads", "cpu_model", "core_kind", "node", "job",
              "started", "finished", "tres_commit", "tres_dirty"]
RESULT_COLUMNS = ID_COLUMNS + RESULT_FIELDS


class PoolError(Exception):
    """A pool operation refused, with a message for the user."""


# --------------------------------------------------------------------------- #
# Small helpers
# --------------------------------------------------------------------------- #
def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def iso(t: datetime | None = None) -> str:
    return (t or utc_now()).isoformat(timespec="seconds").replace("+00:00", "Z")


def round_stamp(t: datetime | None = None) -> str:
    """A round's name: the request's date and time in UTC, e.g. 20261205_104207."""
    return (t or utc_now()).strftime("%Y%m%d_%H%M%S")


def node_name() -> str:
    """This machine's short name (TRES_NODE_NAME overrides it, for tests)."""
    return os.environ.get("TRES_NODE_NAME") or socket.gethostname().split(".")[0]


def job_name() -> str:
    """The PBS job id without its server suffix (7892902, or 7892902[1] for an array subjob),
    else this process (pid<N>); safe as part of a file name."""
    job = os.environ.get("PBS_JOBID") or f"pid{os.getpid()}"
    return re.sub(r"[^A-Za-z0-9_\[\]-]", "_", job.split(".")[0])


def runner_key(node: str | None = None, job: str | None = None) -> str:
    return f"{node or node_name()}.{job or job_name()}"


# --------------------------------------------------------------------------- #
# Shared pools: a pool whose pool.json says "share": "group" (the project group on a cluster)
# gets every file TRES writes as 0660 and every folder as 2770 (setgid: new files keep the
# folder's group), so anyone in the group can read and change it. Other pools: files from
# temporary files stay 0600, the rest follows the umask, as before.
# --------------------------------------------------------------------------- #
SHARED_FILE_MODE = 0o660
SHARED_DIR_MODE = 0o2770
_ROOT_OF: dict[str, str] = {}             # folder -> the pool root above it (found once)
_SHARE_OF: dict[str, tuple] = {}          # pool root -> (pool.json mtime, shared?)


def _pool_root_of(folder: Path) -> str | None:
    """The pool a folder belongs to: the nearest folder (itself or up to 4 above) with a
    pool.json. Only found roots are remembered (a pool being created has none yet)."""
    key = str(folder)
    if key in _ROOT_OF:
        return _ROOT_OF[key]
    d = folder
    for _ in range(5):
        if (d / "pool.json").is_file():
            _ROOT_OF[key] = str(d)
            return str(d)
        if d.parent == d:
            break
        d = d.parent
    return None


def is_shared(folder) -> bool:
    """Whether files made in `folder` belong to a shared pool (re-read when pool.json changes,
    so `pool share` reaches running runners and helpers)."""
    root = _pool_root_of(Path(folder))
    if root is None:
        return False
    f = Path(root, "pool.json")
    try:
        mtime = f.stat().st_mtime_ns
    except OSError:
        return False
    hit = _SHARE_OF.get(root)
    if hit and hit[0] == mtime:
        return hit[1]
    try:
        shared = json.loads(f.read_text()).get("share") == "group"
    except (OSError, ValueError):
        shared = False
    _SHARE_OF[root] = (mtime, shared)
    return shared


def make_dir(path: Path) -> None:
    """mkdir -p; in a shared pool the folders it creates get SHARED_DIR_MODE."""
    path = Path(path)
    if path.is_dir():
        return
    missing, d = [], path
    while not d.exists() and d.parent != d:
        missing.append(d)
        d = d.parent
    path.mkdir(parents=True, exist_ok=True)
    if missing and is_shared(path):
        for m in reversed(missing):
            try:
                os.chmod(m, SHARED_DIR_MODE)
            except OSError:
                pass


def open_pool_file(path: Path, mode: str = "a", **kw):
    """open(); a file it creates in a shared pool gets SHARED_FILE_MODE."""
    path = Path(path)
    new = not path.exists()
    fh = open(path, mode, **kw)
    if new and is_shared(path.parent):
        try:
            os.chmod(path, SHARED_FILE_MODE)
        except OSError:
            pass
    return fh


def _tmp_mode(path: Path, mode: int | None) -> int | None:
    if mode is not None:
        return mode
    return SHARED_FILE_MODE if is_shared(path.parent) else None


def write_atomic(path: Path, text: str, mode: int | None = None) -> None:
    """Write a whole file through a temporary file and a rename (readers never see half)."""
    make_dir(path.parent)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "w") as fh:
            fh.write(text)
        m = _tmp_mode(path, mode)
        if m is not None:
            os.chmod(tmp, m)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def create_exclusive(path: Path, text: str) -> bool:
    """Publish a whole file only if nothing exists at `path` (False if it does).

    Written to a temporary file first, then hard-linked into place: link() fails if the
    target exists, so exactly one writer wins and readers never see a partial file."""
    make_dir(path.parent)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "w") as fh:
            fh.write(text)
        m = _tmp_mode(path, None)
        if m is not None:
            os.chmod(tmp, m)
        try:
            os.link(tmp, path)
            return True
        except FileExistsError:
            return False
    finally:
        Path(tmp).unlink(missing_ok=True)


def stable_rank(seed: int, *parts) -> int:
    """A deterministic 64-bit rank from the pool's seed and some identifiers."""
    h = hashlib.sha1(("\x1f".join([str(seed), *map(str, parts)])).encode()).digest()
    return int.from_bytes(h[:8], "big")


def config_id(options: dict) -> str:
    """Stable 12-hex id of a config (sha1 of its canonical JSON), as run_batch's."""
    return hashlib.sha1(json.dumps(options, sort_keys=True, default=str).encode()).hexdigest()[:12]


def config_label(options: dict, given: str | None = None) -> str:
    """A configuration's name: its six ingredients (e.g. IC.exact.primal.TR.merit) or its preset,
    then any other option as k=v (e.g. "IC.exact.primal.TR.merit TR_radius=10"); the id only when
    neither is there."""
    if given:
        return given
    ings = _ingredient_keys()
    six = (short_label({k: options[k] for k in ings})
           if "preset" not in options and all(k in options for k in ings) else None)
    base = six or (options.get("preset") if "preset" in options else None)
    extra = {k: v for k, v in options.items() if k != "preset" and not (six and k in ings)}
    if base and extra:
        return base + " " + " ".join(f"{k}={v}" for k, v in sorted(extra.items()))
    return base or config_id(options)


def _ingredient_keys():
    from .search_space import ingredients
    return set(ingredients())


def cpu_model() -> str:
    try:
        for line in Path("/proc/cpuinfo").read_text().splitlines():
            if line.startswith("model name"):
                return line.split(":", 1)[1].strip()
    except OSError:
        pass
    return "unknown"


def git_state() -> tuple[str, str]:
    """(TRES commit, hash of uncommitted changes or '') of the checkout this code runs from."""
    import subprocess
    try:
        git = ["git", "-C", str(REPO_ROOT)]
        commit = subprocess.run(git + ["rev-parse", "HEAD"],
                                capture_output=True, text=True, timeout=10).stdout.strip()
        h = hashlib.sha1(subprocess.run(git + ["diff", "HEAD"], capture_output=True,
                                        timeout=20).stdout)
        untracked = subprocess.run(git + ["ls-files", "--others", "--exclude-standard", "--",
                                          "tres", "agents"],
                                   capture_output=True, text=True, timeout=20).stdout.split()
        for f in sorted(untracked):          # new code not committed yet counts as a change
            try:
                h.update(f.encode() + (REPO_ROOT / f).read_bytes())
            except OSError:
                pass
        dirty = h.hexdigest()[:12] if (untracked or h.digest() != hashlib.sha1(b"").digest()) else ""
        return commit or "unknown", dirty
    except (OSError, subprocess.SubprocessError):
        return "unknown", ""


# --------------------------------------------------------------------------- #
# The pool
# --------------------------------------------------------------------------- #
class Pool:
    """A pool directory. Cheap to create; every method reads the files it needs."""

    def __init__(self, root):
        self.root = Path(root).expanduser().resolve()

    # ---- layout ----
    def path(self, *parts) -> Path:
        return self.root.joinpath(*parts)

    @property
    def exists(self) -> bool:
        return self.path("pool.json").is_file()

    def require(self) -> "Pool":
        if not self.exists:
            raise PoolError(f"{self.root} is not a pool (no pool.json); create it with `pool init`")
        if self.format not in POOL_FORMATS:
            raise PoolError(f"{self.root} has pool format {self.meta().get('format')}; this TRES reads "
                            f"formats {', '.join(map(str, POOL_FORMATS))}")
        return self

    @property
    def format(self) -> int:
        return int(self.meta().get("format", 0))

    def meta(self) -> dict:
        return json.loads(self.path("pool.json").read_text())

    @property
    def shared(self) -> bool:
        return is_shared(self.root)

    def set_share(self, share: str) -> dict:
        """Share the pool with its group ("group") or not ("private"): pool.json, then every
        folder and file in it that this user owns and that has another mode (others' files stay
        as they are, and are counted). Runners and helpers pick it up at their next write."""
        if share not in ("group", "private"):
            raise PoolError(f"share must be group or private, not {share!r}")
        meta = self.meta()
        meta["share"] = share
        fmode, dmode = (SHARED_FILE_MODE, SHARED_DIR_MODE) if share == "group" else (0o600, 0o700)
        write_atomic(self.path("pool.json"), json.dumps(meta, indent=1) + "\n", mode=fmode)
        uid, counts = os.getuid(), {"folders": 0, "files": 0, "already": 0, "not_mine": 0}
        for p in [self.root, *self.root.rglob("*")]:
            try:
                st = p.lstat()
                if stat.S_ISLNK(st.st_mode):
                    continue
                is_dir = stat.S_ISDIR(st.st_mode)
                want = dmode if is_dir else fmode
                if stat.S_IMODE(st.st_mode) == want:
                    counts["already"] += 1
                    continue
                if st.st_uid != uid:
                    counts["not_mine"] += 1
                    continue
                os.chmod(p, want)
                counts["folders" if is_dir else "files"] += 1
            except OSError:
                counts["not_mine"] += 1
        return counts

    @property
    def seed(self) -> int:
        return int(self.meta()["seed"])

    # ---- creation ----
    @classmethod
    def init(cls, root, *, uno_bin=None, label=None, seed=None, name=None, share=None) -> "Pool":
        """share: "group" (every file 0660, folders 2770), "private", or None = "group" when the
        pool is made in a setgid folder (as a project directory's are), else "private"."""
        pool = cls(root)
        if pool.exists:
            raise PoolError(f"{pool.root} is already a pool")
        if pool.root.exists() and any(pool.root.iterdir()):
            raise PoolError(f"{pool.root} exists and is not empty")
        if share is None:
            d = pool.root if pool.root.exists() else pool.root.parent
            while not d.exists():
                d = d.parent
            share = "group" if os.stat(d).st_mode & stat.S_ISGID else "private"
        if share not in ("group", "private"):
            raise PoolError(f"share must be group or private, not {share!r}")
        pool.root.mkdir(parents=True, exist_ok=True)
        meta = {"format": int(os.environ.get("TRES_POOL_FORMAT") or POOL_FORMAT), "name": name or pool.root.name,
                "seed": int(seed if seed is not None else random.SystemRandom().randrange(2**31)),
                "created": iso(), "by": getpass.getuser(), "share": share}
        write_atomic(pool.path("pool.json"), json.dumps(meta, indent=1) + "\n",
                     mode=SHARED_FILE_MODE if share == "group" else None)
        if share == "group":
            os.chmod(pool.root, SHARED_DIR_MODE)
        for d in DIRS:
            make_dir(pool.path(d))
        if uno_bin:
            pool.add_uno(uno_bin, label)
        register_pool(pool)
        return pool

    # ---- UNO bindings ----
    def uno_bindings(self) -> dict:
        out = {}
        for f in sorted(self.path("uno.d").glob("*.json")):
            try:
                out[f.stem] = json.loads(f.read_text())
            except (OSError, ValueError):
                continue
        return out

    def add_uno(self, uno_bin, label=None) -> dict:
        binary = Path(uno_bin).expanduser().resolve()
        if not (binary.is_file() and os.access(binary, os.X_OK)):
            raise PoolError(f"not an executable: {binary}")
        version = uno_version(str(binary))
        if not version:
            raise PoolError(f"{binary} did not report a UNO version")
        label = label or version
        if not re.fullmatch(r"[A-Za-z0-9_.@+-]+", label):
            raise PoolError(f"bad UNO label {label!r}")
        rec = {"label": label, "version": version, "bin": str(binary),
               "build": uno_build_id(str(binary)), "added": iso()}
        existing = self.uno_bindings().get(label)
        if existing:
            if existing["build"] == rec["build"]:
                return existing
            raise PoolError(f"UNO {label} is already linked to build {existing['build']} "
                            f"({existing['bin']}); a rebuilt UNO needs another label "
                            f"(its solves are new solves)")
        if not create_exclusive(self.path("uno.d", f"{label}.json"), json.dumps(rec, indent=1) + "\n"):
            return self.add_uno(uno_bin, label)
        return rec

    def uno(self, label) -> dict:
        b = self.uno_bindings().get(label)
        if not b:
            raise PoolError(f"UNO {label!r} is not linked in this pool; `pool uno --add PATH`")
        return b

    # ---- CPU model ----
    def cpu(self) -> dict | None:
        try:
            return json.loads(self.path("cpu.json").read_text())
        except (OSError, ValueError):
            return None

    def claim_cpu(self, model: str, kind: str) -> dict:
        """Fix the pool's CPU model (first runner), or return the one already fixed."""
        rec = {"model": model, "core_kind": kind, "fixed_by": runner_key(), "time": iso()}
        create_exclusive(self.path("cpu.json"), json.dumps(rec, indent=1) + "\n")
        return self.cpu() or rec

    # ---- requests ----
    def request_files(self) -> list[Path]:
        return sorted(self.path("requests.d").glob("*.json"))

    def add_request(self, problems, configs, *, uno_label=None, time_limit=DEFAULT_TIME_LIMIT,
                    threads=1, repeats=1, tags=(), again=False, include_deferred=False,
                    fixed_options=None, by=None, via=None, check_only=False, work=None,
                    before_write=None, check_new=None, gate=None) -> dict:
        """Write one request: problems x configs with one set of settings.

        `problems` are .nl paths (or a problem-set JSON path), `configs` gives (label | None, options)
        pairs: any number, taken one by one (a large request's go straight into a file: tres.core.configs).
        Fixed options are merged into every config. Returns a summary with the request id, counts and
        warnings. `work`: the caller's Work, brought up to date (else one is read). Before the request file
        is written, `check_new(how many solves are new)` may raise to add nothing, and
        `before_write(req, how many are new)` may hold them in Stage, so no runner starts them meanwhile.
        gate: a lock to take once the configurations are there (making very many takes a while)."""
        self.require()
        bindings = self.uno_bindings()
        if not bindings:
            raise PoolError("no UNO linked in this pool; `pool uno --add PATH`")
        uno_label = uno_label or (sorted(bindings)[0] if len(bindings) == 1 else None)
        if uno_label is None:
            raise PoolError(f"several UNO versions are linked ({', '.join(bindings)}); "
                            f"choose one with --uno")
        binding = self.uno(uno_label)
        if isinstance(problems, (str, Path)):
            problems = load_problem_set(problems)
        if int(threads) < 1 or int(repeats) < 1 or float(time_limit) <= 0:
            raise PoolError("threads and repeats must be >= 1 and the time limit > 0")
        probs = []
        for p in problems:
            p = Path(p)
            if not p.is_file():
                raise PoolError(f"problem file not found: {p}")
            probs.append({"path": project_path(p), "name": p.stem, "sha1": problem_hash(p)})
        warnings, rounds = self._changed_problem_warnings(probs)
        now = utc_now()
        rnd, n = round_stamp(now), 2
        while rnd in rounds:                  # two requests in the same second: _2, _3, ...
            rnd, n = f"{round_stamp(now)}_{n}", n + 1
        req = {"format": REQUEST_FORMAT, "created": iso(now), "round": rnd,
               "again": bool(again), "tags": sorted(set(tags)), "by": by or getpass.getuser(),
               "via": via or "cli",
               "problems": probs, "configs": {},
               "settings": {"uno": uno_label, "time_limit": float(time_limit),
                            "threads": int(threads)},
               "repeats": int(repeats)}
        rid = f"{now.strftime('%Y%m%dT%H%M%S%fZ')}-{node_name()}-{os.getpid()}"
        req["id"] = rid
        tmp = self.path("requests.d", f".{rid}.db")
        try:
            n, skipped, large = self._gather(req, configs, fixed_options, include_deferred, binding["version"], tmp)
            if check_only:
                return {"id": None, "solves": len(probs) * n * int(repeats),
                        "skipped_deferred": skipped, "warnings": warnings}
            with gate or contextlib.nullcontext():
                if work is None:
                    work = self.work(read_results=False)     # the requests so far; results don't matter here
                else:
                    work.load_requests()
                new = work.new_count(req, tmp if large else None)
                if check_new is not None:
                    check_new(new)
                if before_write is not None:
                    before_write(req, new)
                if large:                                    # its configurations first: the request's file makes it count
                    os.chmod(tmp, SHARED_FILE_MODE if self.shared else 0o600)
                    os.rename(tmp, self.path("requests.d", req["configs_file"]))
                write_atomic(self.path("requests.d", f"{rid}.json"), json.dumps(req, indent=1) + "\n")
                work.load_requests()
        finally:
            tmp.unlink(missing_ok=True)
        return {"id": rid, "round": rnd, "solves": len(probs) * n * int(repeats),
                "new_attempts": new, "skipped_deferred": skipped, "warnings": warnings}

    @staticmethod
    def _gather(req: dict, configs, fixed_options, include_deferred: bool, version: str, tmp: Path) -> tuple[int, list, bool]:
        """A request's configurations, checked, into req["configs"], or (more than LARGE of them) into the
        file `tmp`, which req["configs_file"] then names. -> how many, labels left out as deferred, large?"""
        fixed, small, skipped, errors, writer = dict(fixed_options or {}), req["configs"], [], [], None
        try:
            for label, opts in configs:
                opts = {**opts, **fixed}
                if not include_deferred and deferred_relation(opts):
                    skipped.append(config_label(opts, label))
                    continue
                errs = validate_config(opts, version)
                if errs:
                    errors += [f"config {config_label(opts, label)}: {msg}" for msg in errs]
                    if len(errors) >= 20:
                        break
                    continue
                cid = config_id(opts)
                if writer is None:
                    small.setdefault(cid, {"label": config_label(opts, label), "options": opts, "preset_match": match_preset(opts)})
                    if len(small) > LARGE:
                        writer = ConfigWriter(tmp)
                        for k, c in small.items():
                            writer.add(k, c["options"], c["label"], c["preset_match"])
                        small.clear()
                else:
                    writer.add(cid, opts, config_label(opts, label), match_preset(opts))
            if errors:
                raise PoolError("invalid configuration(s):\n  " + "\n  ".join(errors))
            if writer is None:
                if not small:
                    raise PoolError("no configuration left to run (all deferred?)")
                return len(small), skipped, False
            try:
                n = writer.close()
            except ValueError as e:
                raise PoolError(str(e))
            writer = None
            req["configs_file"], req["n_configs"] = f"{req['id']}.db", n
            return n, skipped, True
        finally:
            if writer is not None:
                writer.abandon()

    def rerun(self, sids, *, work=None, via: str = "cli", by: str | None = None, before_write=None) -> dict:
        """Run these finished solves again, each exactly (problem x config x settings x repeat),
        in a new round: one request per settings group, listing its solves ("repeats": 0, so
        older TRES expands nothing). Refused: solves not done (still to run), unknown ones, those
        whose UNO label now links another build, and those whose problem file changed or is gone."""
        if work is None:
            work = self.work()
        else:
            work.load_requests()                  # its results: the caller keeps them read (the helper feeds Results)
        refused = {"not_done": [], "unknown": [], "uno": [], "problem": []}
        groups: dict = {}
        for sid in dict.fromkeys(sids):
            at = work.place(sid)
            if at is None:
                refused["unknown"].append(sid)
            elif work.is_pending(sid):
                refused["not_done"].append(sid)
            else:
                groups.setdefault(at[0].skey, []).append(sid)
        bindings = self.uno_bindings()
        out = {"requests": [], "rounds": [], "solves": 0, "refused": refused}
        made: set = set()
        for skey, group in groups.items():
            st = work.settings[skey]
            b = bindings.get(st["uno"])
            if b is None or b["build"] != st["build"]:
                refused["uno"] += group
                continue
            probs, ok = {}, []
            for sid in group:
                sha = work.place(sid)[0].sha
                rec = work.problems[sha]
                if sha not in probs:
                    f = REPO_ROOT / rec["paths"][0] if rec["paths"] else None
                    probs[sha] = (f is not None and f.is_file() and problem_hash(f) == sha,
                                  {"path": rec["paths"][0] if rec["paths"] else "", "name": rec["name"], "sha1": sha})
                (ok if probs[sha][0] else refused["problem"]).append(sid)
            if not ok:
                continue
            now = utc_now()
            rnd, n = round_stamp(now), 2
            while rnd in work.rounds or rnd in made:
                rnd, n = f"{round_stamp(now)}_{n}", n + 1
            made.add(rnd)
            sol = [work.solve(sid) for sid in ok]
            req = {"format": REQUEST_FORMAT, "kind": "rerun", "created": iso(now), "round": rnd, "again": True,
                   "tags": [], "by": by or getpass.getuser(), "via": via,
                   "problems": [probs[x][1] for x in dict.fromkeys(s["problem"] for s in sol)],
                   "configs": {cid: work.configs[cid] for cid in dict.fromkeys(s["config"] for s in sol)},
                   "settings": {"uno": st["uno"], "time_limit": st["time_limit"], "threads": st["threads"]},
                   "repeats": 0,
                   "solves": [{"problem": s["problem"], "config": s["config"], "repeat": s["repeat"]} for s in sol]}
            rid = f"{now.strftime('%Y%m%dT%H%M%S%fZ')}-{node_name()}-{os.getpid()}"
            while self.path("requests.d", f"{rid}.json").exists():
                rid += "x"
            req["id"] = rid
            if before_write is not None:
                before_write(req, work.new_solves(req))
            n = work.new_count(req)
            write_atomic(self.path("requests.d", f"{rid}.json"), json.dumps(req, indent=1) + "\n")
            work.load_requests()
            out["requests"].append(rid)
            out["rounds"].append(rnd)
            out["solves"] += n
        return out

    @staticmethod
    def _config_entries(configs, fixed_options=None, include_deferred=False) -> tuple[list, list]:
        """(entries, labels skipped as deferred): fixed options merged in, duplicates dropped."""
        fixed = dict(fixed_options or {})
        entries, skipped, seen = [], [], set()
        for label, opts in configs:
            opts = {**opts, **fixed}
            cid = config_id(opts)
            if cid in seen:
                continue
            seen.add(cid)
            rel = deferred_relation(opts)
            if rel and not include_deferred:
                skipped.append(config_label(opts, label))
                continue
            entries.append({"id": cid, "label": config_label(opts, label), "options": opts,
                            "preset_match": match_preset(opts), "deferred": rel})
        return entries, skipped

    def preview_request(self, problems, configs, *, uno_label=None, time_limit=DEFAULT_TIME_LIMIT,
                        threads=1, repeats=1, again=False, include_deferred=False, fixed_options=None,
                        work=None) -> dict:
        """What add_request would do, without writing anything: problems missing here, solves in
        all, how many would be new and how many are already done or pending in this pool."""
        self.require()
        bindings = self.uno_bindings()
        if not bindings:
            raise PoolError("no UNO linked in this pool")
        uno_label = uno_label or (sorted(bindings)[0] if len(bindings) == 1 else None)
        if uno_label is None:
            raise PoolError(f"several UNO versions are linked ({', '.join(bindings)}); choose one")
        binding = self.uno(uno_label)
        entries, skipped = self._config_entries(configs, fixed_options, include_deferred)
        errors = config_errors(entries, {}, binding["version"])
        here, missing = [], []
        for p in problems:
            p = Path(p)
            (here if p.is_file() else missing).append(p)
        shas = [problem_hash(p) for p in here]
        work = work if work is not None else self.work(slim=True)
        skey = f"{binding['build']}|{float(time_limit):g}|{int(threads)}"
        new = done = pending = 0
        if not errors:
            mine = work.configs.known(e["id"] for e in entries)
            for sha in shas:
                for r in range(int(repeats)):
                    slot = work.slots.get((sha, skey, r))
                    have = 0 if slot is None or again else slot.all.value & mine.value
                    new += len(entries) - bits.count(have)
                    for rd in slot.latest() if have else ():       # each solve's newest round says
                        part = have & rd.asked.value
                        left = bits.count(part & rd.pend())
                        pending, done, have = pending + left, done + bits.count(part) - left, have & ~part
        return {"problems": len(here) + len(missing), "missing": [p.stem for p in missing],
                "configs": len(entries), "deferred": len(skipped), "errors": errors,
                "solves": len(here) * len(entries) * int(repeats), "new": new, "already_done": done,
                "already_pending": pending, "uno": uno_label}

    def _changed_problem_warnings(self, probs) -> tuple[list[str], set]:
        """Warnings when a problem's file changed since earlier requests named it, and the
        rounds already used."""
        earlier: dict = {}
        rounds = set()
        for f in self.request_files():
            try:
                req = json.loads(f.read_text())
            except (OSError, ValueError):
                continue
            rounds.add(req.get("round"))
            for p in req.get("problems", []):
                earlier.setdefault(p["path"], set()).add(p["sha1"])
        out = []
        for p in probs:
            old = earlier.get(p["path"], set()) - {p["sha1"]}
            if old:
                out.append(f"{p['name']} changed since its last solves: earlier results for "
                           f"{p['path']} will not count for the current file")
        return out, rounds

    def work(self, **kw):
        from .work import Work
        return Work(self, **kw)

    # ---- results ----
    def results_files(self) -> list[Path]:
        return sorted(self.path("results.d").glob("*.csv"))

    # ---- export / import of work ----
    def export_work(self, out) -> dict:
        """A bundle of this pool's requests, current order and seed (never results)."""
        from .priority import Priority, stage_ref
        self.require()
        out = Path(out)
        prio = Priority(self)
        cur = prio.current()
        with tarfile.open(out, "w:gz") as tar:
            manifest = {"format": self.format, "seed": self.seed, "from": self.meta()["name"],
                        "exported": iso(), "priority": cur}
            data = json.dumps(manifest, indent=1).encode()
            ti = tarfile.TarInfo("manifest.json")
            ti.size = len(data)
            tar.addfile(ti, io.BytesIO(data))
            for f in self.request_files():
                tar.add(f, arcname=f"requests.d/{f.name}")
                if f.with_suffix(".db").is_file():               # a large request's configurations
                    tar.add(f.with_suffix(".db"), arcname=f"requests.d/{f.stem}.db")
            for rel in (cur.get("first"), stage_ref(cur)):       # only the lists the order names
                if rel and self.path("priority.d", rel).is_file():
                    tar.add(self.path("priority.d", rel), arcname=rel)
        return {"bundle": str(out), "requests": len(self.request_files())}

    def import_work(self, bundle, *, order: str = "all", check: bool = False, source: dict | None = None,
                    via: str = "import-work") -> dict:
        """Add a bundle's requests (checked against this machine's UNO and problem files) and
        its order as a new priority version.

        order: "all" (the bundle's order as it is), "plan" (its tiers, park and first lists, never
        its pause or stop: a pool sent to another machine starts running there), or "keep" (this
        pool's order stays: work sent again). check: only say what would happen, writing nothing
        (problem files missing or different, a UNO label or configurations this pool cannot run
        are listed, not refused). source: where the bundle came from (a send), recorded in
        received.d/ (see receipts())."""
        from .priority import Priority
        if order not in ("all", "plan", "keep"):
            raise PoolError("order is all, plan or keep")
        self.require()
        report = {"requests": 0, "already": 0, "solves": 0, "problems": 0, "problems_missing": [],
                  "problems_changed": [], "uno_missing": [], "errors": []}
        with tarfile.open(bundle, "r:gz") as tar:
            names = tar.getnames()
            manifest = json.loads(tar.extractfile("manifest.json").read())
            fmt = int(manifest.get("format", 0))
            if fmt not in POOL_FORMATS:
                raise PoolError("the bundle has another pool format")
            if fmt != self.format and not check:
                if not self.request_files() and not self.results_files():
                    write_atomic(self.path("pool.json"), json.dumps({**self.meta(), "format": fmt}, indent=1) + "\n")
                elif order != "keep" and any(n.startswith(("first/", "stage/")) for n in names):
                    raise PoolError("the bundle's hand-made order (or Stage) names solves as a pool of another format does: "
                                    "import it into a new pool, or leave its order (--order keep)")
            reqs = []
            for n in names:
                if n.startswith("requests.d/") and n.endswith(".json"):
                    reqs.append((Path(n).name, json.loads(tar.extractfile(n).read())))
            bindings = self.uno_bindings()
            seen: dict = {}
            for _, req in reqs:
                label = req["settings"]["uno"]
                if label not in bindings:
                    if check:
                        report["uno_missing"] = sorted(set(report["uno_missing"]) | {label})
                        continue
                    raise PoolError(f"the bundle needs UNO {label!r}; link it first "
                                    f"(`pool uno --add PATH --label {label}`)")
                errs = config_errors([{"label": c["label"], "options": c["options"]}
                                      for c in req["configs"].values()], {},
                                     bindings[label]["version"])      # (a large request's were checked when it was made)
                if req.get("configs_file") and f"requests.d/{req['id']}.db" not in names:
                    raise PoolError(f"the bundle lacks the configurations of request {req['id']}")
                if errs:
                    if check:
                        report["errors"] += errs
                        continue
                    raise PoolError("invalid configuration(s) here:\n  " + "\n  ".join(errs))
                for p in req["problems"]:
                    if p["path"] in seen:
                        continue
                    f = REPO_ROOT / p["path"]
                    seen[p["path"]] = ok = f.is_file() and problem_hash(f) == p["sha1"]
                    if not ok:
                        report["problems_missing" if not f.is_file() else "problems_changed"].append(p["path"])
            report["problems"] = len(seen)
            report["problems_missing"] = sorted(set(report["problems_missing"]))
            report["problems_changed"] = sorted(set(report["problems_changed"]))
            for fname, req in reqs:
                if self.path("requests.d", fname).exists():
                    report["already"] += 1
                else:
                    report["requests"] += 1
                    report["solves"] += (len(req.get("problems", [])) * (req.get("n_configs") or len(req.get("configs", {})))
                                         * int(req.get("repeats", 1)))
            if check:
                return report
            if report["problems_missing"] or report["problems_changed"]:
                raise PoolError("problem files missing or different here:\n  "
                                + "\n  ".join([f"missing: {p}" for p in report["problems_missing"][:20]]
                                              + [f"different: {p}" for p in report["problems_changed"][:20]]))
            for fname, req in reqs:
                target = self.path("requests.d", fname)
                if not target.exists():
                    if req.get("configs_file"):
                        self._put_file(tar.extractfile(f"requests.d/{req['id']}.db"), self.path("requests.d", f"{req['id']}.db"))
                    write_atomic(target, json.dumps(req, indent=1) + "\n")
            for n in names:
                for sub in ("first", "stage"):
                    if n.startswith(f"{sub}/") and n.endswith(".csv"):
                        target = self.path("priority.d", sub, Path(n).name)
                        if not target.exists():
                            write_atomic(target, tar.extractfile(n).read().decode())
        cur = manifest.get("priority")
        if cur and order != "keep":
            if order == "plan":
                cur = {**cur, "pause": False, "stop": False, "pause_since": None}
            Priority(self).replace(cur, via=via, change=f"order imported from {manifest.get('from')}"
                                   + (" (its plan: no pause or stop)" if order == "plan" else ""), force=True)
        report["order"] = "kept" if order == "keep" else "copied" if cur else "none"
        if source is not None:
            self._record("received.d", {"from": source, "requests": report["requests"], "already": report["already"],
                                        "solves": report["solves"], "order": report["order"], "via": via})
        return report

    def _put_file(self, src, target: Path) -> None:
        """A file copied into the pool whole or not at all."""
        fd, tmp = tempfile.mkstemp(prefix=f".{target.name}.", dir=target.parent)
        try:
            with os.fdopen(fd, "wb") as fh:
                shutil.copyfileobj(src, fh)
            os.chmod(tmp, SHARED_FILE_MODE if self.shared else 0o600)
            os.rename(tmp, target)
        except BaseException:
            os.unlink(tmp)
            raise

    # ---- where a pool's work was sent, and where it came from ----
    def _record(self, folder: str, rec: dict) -> dict:
        """A record written once, in its own file (one writer per file)."""
        rec = {"time": iso(), "user": getpass.getuser(), **rec}
        name = f"{utc_now().strftime('%Y%m%dT%H%M%S%fZ')}-{node_name()}-{os.getpid()}.json"
        if not create_exclusive(self.path(folder, name), json.dumps(rec, indent=1) + "\n"):
            raise PoolError(f"{folder}/{name} exists already")
        return rec

    def _records(self, folder: str) -> list[dict]:
        out = []
        for f in sorted(self.path(folder).glob("*.json")):
            try:
                out.append(json.loads(f.read_text()))
            except (OSError, ValueError):
                continue
        return out

    def record_sent(self, to: dict, *, requests: int, already: int = 0, solves: int = 0,
                    via: str = "send") -> dict:
        """This pool's work was copied to another pool (`to`: machine, key, name, path), e.g. on
        another machine: sent.d/<stamp>.json."""
        return self._record("sent.d", {"to": to, "requests": requests, "already": already, "solves": solves,
                                        "via": via})

    def sends(self) -> list[dict]:
        return self._records("sent.d")

    def receipts(self) -> list[dict]:
        return self._records("received.d")

    # ---- import of a run_batch run directory ----
    def import_run(self, run_dir) -> dict:
        """Bring an old `tres.core.run_batch` run directory into the pool: one request (tagged
        with the run's name) and its solves as results."""
        self.require()
        run_dir = Path(run_dir)
        meta = json.loads((run_dir / "run.json").read_text())
        build = meta["uno"]["build"]
        label = next((k for k, b in self.uno_bindings().items() if b["build"] == build), None)
        if label is None:
            raise PoolError(f"the run used UNO build {build}; link that binary in this pool first")
        configs = [(c["label"], c["options"]) for c in meta["configs"] if not c.get("deferred")]
        fixed = {k: v for k, v in meta.get("fixed_options", {}).items()}
        problems = [REPO_ROOT / p for p in meta["problem_set"]["problems"]]
        summary = self.add_request(problems, configs, uno_label=label,
                                   time_limit=meta["time_limit"], threads=1, repeats=1,
                                   tags=[run_dir.name], fixed_options=fixed,
                                   by=f"pool import {run_dir}")
        work = self.work(bits=True)
        st = {"uno": label, "time_limit": meta["time_limit"], "threads": 1}
        slots = {work.problems[x.sha]["name"]: x for x in work.slots.values() if x.skey == work.skey(st) and x.repeat == 0}
        options = {c["id"]: c["options"] for c in meta["configs"]}
        writer = ResultWriter(self, node="import", job=re.sub(r"[^A-Za-z0-9_.-]", "_", run_dir.name))
        n = 0
        with open(run_dir / "solves.csv", newline="") as fh:
            for r in csv.DictReader(fh):
                slot, c = slots.get(r["problem"]), work.configs.number(config_id({**options[r["config_id"]], **fixed}))
                rounds = [] if slot is None or c is None else slot.rounds_of(c)
                if not rounds:
                    continue
                a = f"{work.sid(slot, c)}@{rounds[-1].name}"
                row = {k: r.get(k, "") for k in RESULT_FIELDS}
                row.update(self._id_fields(work, a, node="import", job=writer.job,
                                           started="", finished=meta.get("updated", ""),
                                           cpu=("imported", "unknown"), commit=(meta.get("git", {}).get("commit") or "", "")))
                writer.write(row)
                n += 1
        writer.close()
        summary["imported_rows"] = n
        return summary

    def _id_fields(self, work, attempt, place=None, *, node, job, started, finished, cpu, commit) -> dict:
        sid, _, rnd = attempt.partition("@")
        slot, n = place or work.place(sid)
        st = work.settings[slot.skey]
        return {"attempt": attempt, "solve": sid, "round": rnd, "repeat": slot.repeat,
                "problem": work.problems[slot.sha]["name"], "problem_sha": slot.sha,
                "config_id": work.configs.cid(n), "uno_build": st["build"],
                "time_limit": st["time_limit"], "threads": st["threads"],
                "cpu_model": cpu[0], "core_kind": cpu[1], "node": node, "job": job,
                "started": started, "finished": finished,
                "tres_commit": commit[0], "tres_dirty": commit[1]}


# --------------------------------------------------------------------------- #
# A solve's id, and reading results (the work itself: tres/core/work.py)
# --------------------------------------------------------------------------- #
# What a slim Work keeps of a done attempt (runners and Mission Control): about 300 bytes against
# about 2.3 KB for the whole row; reports read whole rows (Work(slim=False), the default).
Done = collections.namedtuple("Done", "category rewritten cpu solve wall proc finished node job")


def slot_id(problem_sha: str, skey: str, repeat: int) -> str:
    """The first half of a solve's id in format 2: its problem, settings and repeat."""
    return hashlib.sha1(f"{problem_sha}|{skey}|{repeat}".encode()).hexdigest()[:12]


def solve_id(problem_sha: str, options: dict, skey: str, repeat: int, fmt: int = 1) -> str:
    """A solve's id: the problem (content hash), the options, the settings key, the repeat. In a pool of
    format 1 one hash of them all (16 hex digits), in format 2 slot_id and the configuration's id (24)."""
    if fmt >= 2:
        return slot_id(problem_sha, skey, repeat) + config_id(options)
    canon = json.dumps(options, sort_keys=True, default=str)
    return hashlib.sha1(json.dumps({"p": problem_sha, "o": canon, "s": skey, "r": repeat},
                                   sort_keys=True).encode()).hexdigest()[:16]


def _num(v: str):
    try:
        return float(v) if v not in ("", None) else None
    except ValueError:
        return None


def _complete_lines(f: Path, off: int, size: int, state: dict, block: int = 4 << 20):
    """The lines of `f` from byte `off` to the last newline before `size`, decoded, read a block at a
    time (a whole results file at once, held by io.StringIO, cost ~4 bytes per character).
    state["tail"] is left as the number of bytes not read (an unfinished last line)."""
    try:
        with open(f, "rb") as fh:
            fh.seek(off)
            left, tail = size - off, b""
            while left > 0:
                buf = fh.read(min(block, left))
                if not buf:
                    break
                left -= len(buf)
                buf = tail + buf
                cut = buf.rfind(b"\n")
                if cut < 0:
                    tail = buf
                    continue
                tail = buf[cut + 1:]
                for ln in buf[:cut + 1].splitlines(keepends=True):
                    yield ln.decode("utf-8", "replace")
            state["tail"] = len(tail) + left
    except OSError:
        state["tail"] = size - off


def __getattr__(name: str):                 # tres.core.pool.Work: in its own module, which imports this one
    if name == "Work":
        from .work import Work
        return Work
    raise AttributeError(name)


# --------------------------------------------------------------------------- #
# Writers a runner owns
# --------------------------------------------------------------------------- #
def row_text(row: dict) -> str:
    """A row of a results file."""
    from .solving import fmt
    out = io.StringIO()
    csv.writer(out).writerow([fmt(row.get(k)) for k in RESULT_COLUMNS])
    return out.getvalue()


class ResultWriter:
    """Appends rows to results.d/<node>.<job>.csv, flushing what it is given."""

    def __init__(self, pool: Pool, node=None, job=None):
        self.node, self.job = node or node_name(), job or job_name()
        self.path = pool.path("results.d", f"{self.node}.{self.job}.csv")
        new = not self.path.exists()
        self.fh = open_pool_file(self.path, "a", newline="")
        if new:
            self.write_text(",".join(RESULT_COLUMNS) + "\r\n")

    def write(self, row: dict) -> None:
        self.write_text(row_text(row))

    def write_text(self, rows: str) -> None:
        self.fh.write(rows)
        self.fh.flush()

    def close(self) -> None:
        self.fh.close()


class LogArchive:
    """Every solve's full output: one gzip member per solve in logs.d/<runner>.log.gz, and an
    index line (attempt, offset, length, status) in logs.d/<runner>.idx."""

    def __init__(self, pool: Pool, node=None, job=None):
        key = runner_key(node, job)
        self.gz = pool.path("logs.d", f"{key}.log.gz")
        self.idx = pool.path("logs.d", f"{key}.idx")
        self._open = None

    def append(self, logs: list) -> None:
        """Outputs, packed by gzip.compress: (attempt, data, status) of each."""
        if self._open is None:                           # (kept open: thousands a second may come)
            self._open = open_pool_file(self.gz, "ab"), open_pool_file(self.idx, "a")
            self._open[0].seek(0, os.SEEK_END)
        gz, idx = self._open
        off, lines = gz.tell(), []
        for attempt, data, status in logs:
            lines.append(f"{attempt}\t{off}\t{len(data)}\t{status}\n")
            off += len(data)
        gz.write(b"".join(x[1] for x in logs))
        gz.flush()
        idx.write("".join(lines))
        idx.flush()

    def close(self) -> None:
        for fh in self._open or ():
            fh.close()
        self._open = None

    @staticmethod
    def find(pool: Pool, attempt_prefix: str, runner: str | None = None, most: int = 50) -> list[tuple[str, str, str]]:
        """(attempt, status, text) of the archived outputs whose attempt starts with the prefix (at most
        `most`); runner: the one that ran it, if known. The index files are searched on disk, not read."""
        out, want = [], attempt_prefix.encode()
        for idx in [pool.path("logs.d", f"{runner}.idx")] if runner else sorted(pool.path("logs.d").glob("*.idx")):
            try:
                with open(idx, "rb") as fh, mmap.mmap(fh.fileno(), 0, access=mmap.ACCESS_READ) as text:
                    at = 0
                    while len(out) < most:
                        at = text.find(want, at)
                        end = text.find(b"\n", at) if at >= 0 else -1
                        if end < 0:
                            break
                        if at and text[at - 1] != 10:              # not where a line begins
                            at += 1
                            continue
                        parts = text[at:end].decode().split("\t")
                        at = end + 1
                        if len(parts) == 4:
                            with open(idx.with_suffix(".log.gz"), "rb") as gz:
                                gz.seek(int(parts[1]))
                                out.append((parts[0], parts[3], gzip.decompress(gz.read(int(parts[2]))).decode("utf-8", "replace")))
            except (OSError, ValueError):                          # (an empty file cannot be mapped)
                continue
        return out


class LiveSlot:
    """live.d/<runner>/slot-NN.log: the output of the solve running in one core slot.

    Lines are written by the solve's thread; `poke()`, called about every second by another, flushes
    what is buffered, so a solve stuck in a long iteration still shows its last lines (seen on Improv:
    lines arrived in bursts). The file is begun once a solve has run for `after` seconds: one that ends
    before that leaves it as it is (nobody could have read it, and opening it took longer than the solve)."""

    def __init__(self, pool: Pool, slot: int, node=None, job=None, flush_every: float = 1.0, after: float = 0.4):
        self.path = pool.path("live.d", runner_key(node, job), f"slot-{slot:03d}.log")
        self.flush_every, self.after = flush_every, after
        self.fh = None
        self._text: list | None = None                   # a solve runs: its lines that are not in the file
        self._last = 0.0                                 # when it started, then when the file was last flushed
        self._lock = threading.Lock()

    def start(self, header: str) -> None:
        with self._lock:
            if self.fh:
                self.fh.close()
                self.fh = None
            self._text, self._last = [header.rstrip("\n") + "\n"], time.monotonic()

    def write(self, line: str) -> None:
        with self._lock:
            if self._text is not None:
                self._text.append(line)
                self._flush()

    def poke(self) -> None:
        with self._lock:
            if self._text:
                self._flush()

    def _flush(self) -> None:
        now = time.monotonic()
        if now - self._last < (self.after if self.fh is None else self.flush_every):
            return
        if self.fh is None:
            make_dir(self.path.parent)
            self.fh = open_pool_file(self.path, "w")
        self.fh.write("".join(self._text))
        self.fh.flush()
        self._text, self._last = [], now

    def finish(self, status: str) -> None:
        with self._lock:
            if self.fh:
                self.fh.write("".join(self._text or ()) + f"# --- {status} {iso()}\n")
                self.fh.close()
            self.fh = self._text = None


def append_event(pool: Pool, event: str, node=None, job=None, **detail) -> None:
    path = pool.path("events.d", f"{runner_key(node, job)}.jsonl")
    rec = {"time": iso(), "node": node or node_name(), "job": job or job_name(),
           "event": event, "user": getpass.getuser(), **detail}
    with open_pool_file(path, "a") as fh:
        fh.write(json.dumps(rec) + "\n")


def read_events(pool: Pool, since: str | None = None) -> list[dict]:
    out = []
    for f in sorted(pool.path("events.d").glob("*.jsonl")):
        for line in f.read_text().splitlines():
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            if since is None or rec.get("time", "") > since:
                out.append(rec)
    return sorted(out, key=lambda r: r.get("time", ""))


SILENT_AFTER = 120.0      # seconds; a runner rewrites its status about every second


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except (PermissionError, OSError):
        return True
    return True


def read_statuses(pool: Pool, cleared: bool = False) -> list[dict]:
    """Every runner's status file, with `age_s`, `silent` (not exited, yet not updated for
    SILENT_AFTER seconds: killed without notice, or hung) and `gone` (silent, on this machine,
    and its process no longer exists: killed). A runner that exits moves its own file to
    status.d/cleared/ (retire_runner), so it is read only with cleared=True ("cleared": True)."""
    out = []
    files = sorted(pool.path("status.d").glob("*.json"))
    if cleared:
        files += sorted(pool.path("status.d", "cleared").glob("*.json"))
    here = node_name()
    for f in files:
        try:
            st = json.loads(f.read_text())
        except (OSError, ValueError):
            continue
        try:
            age = time.time() - f.stat().st_mtime
        except OSError:
            age = None
        st["age_s"] = age
        st["silent"] = st.get("state") != "exited" and (age is None or age > SILENT_AFTER)
        st["gone"] = bool(st["silent"] and st.get("node") == here and st.get("pid")
                          and not _pid_alive(int(st["pid"])))
        if f.parent.name == "cleared":
            st["cleared"] = True
        out.append(st)
    return out


def shown(statuses: list[dict]) -> list[dict]:
    """The runners to show: neither exited nor gone (a runner that left is out of view)."""
    return [s for s in statuses if s.get("state") != "exited" and not s.get("gone") and not s.get("cleared")]


def _retire(pool: Pool, f: Path) -> bool:
    """A status file into status.d/cleared/, kept as the record (jobs' node hours read it)."""
    dest = pool.path("status.d", "cleared")
    make_dir(dest)
    target, n = dest / f.name, 1
    while target.exists():                       # a job id seen twice (a requeued job)
        n += 1
        target = dest / f"{f.stem}.{n}.json"
    try:
        os.replace(f, target)
        return True
    except OSError:
        return False


def retire_runner(pool: Pool, key: str) -> bool:
    """A runner leaving takes its own status file out of view (its last words: state exited)."""
    f = pool.path("status.d", f"{key}.json")
    return f.is_file() and _retire(pool, f)


def clear_exited(pool: Pool, via: str = "cli") -> list[str]:
    """Tidy status.d/: the files of runners that left before they took their own out (older
    TRES), and of runners on this machine that were killed (gone), move to status.d/cleared/.
    Runners still alive, or not updating elsewhere (perhaps hung), stay. Returns those moved."""
    out = []
    for st in read_statuses(pool):
        if st.get("state") != "exited" and not st.get("gone"):
            continue
        key = st.get("runner") or f"{st.get('node')}.{st.get('job')}"
        if retire_runner(pool, key):
            out.append(key)
    if out:
        append_event(pool, "runners-cleared", node=node_name(), job="mc", via=via, runners=out)
    return out


# --------------------------------------------------------------------------- #
# The registry: pools announce themselves, so Mission Control finds them wherever they are
# --------------------------------------------------------------------------- #
def registry_dir() -> Path:
    """$TRES_POOL_REGISTRY, else ~/.tres/pools. On an LCRC cluster the home is shared by the login
    and compute nodes, so a helper on a login node finds the pools that jobs run."""
    v = os.environ.get("TRES_POOL_REGISTRY")
    return Path(v).expanduser() if v else Path.home() / ".tres" / "pools"


def pool_key(root) -> str:
    """A pool's short id: a hash of its resolved path (the registry's file name, Mission Control's
    pool parameter)."""
    return hashlib.sha1(str(Path(root).expanduser().resolve()).encode()).hexdigest()[:12]


def register_pool(pool: Pool) -> bool:
    """Write `pool` into the registry: one small file per pool, named by pool_key, holding its path.
    Done by `pool init` and by every runner as it starts (so pools made before the registry, or
    copied in, are found too); written once, then left alone. Never fails the caller: False if
    the registry cannot be written."""
    d = registry_dir()
    f = d / f"{pool_key(pool.root)}.json"
    try:
        try:
            if json.loads(f.read_text()).get("path") == str(pool.root):
                return True
        except (OSError, ValueError):
            pass
        d.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        d.mkdir(exist_ok=True, mode=0o700)
        write_atomic(f, json.dumps({"path": str(pool.root), "registered": iso()}) + "\n")
        return True
    except OSError:
        return False


def registered_pools() -> list[str]:
    """The paths in the registry (unreadable entries left out; the pool may be gone since)."""
    out = []
    for f in sorted(registry_dir().glob("*.json")):
        try:
            p = json.loads(f.read_text()).get("path")
        except (OSError, ValueError):
            continue
        if isinstance(p, str) and p:
            out.append(p)
    return out


# --------------------------------------------------------------------------- #
# CLI: python -m tres.core.pool <command>
# --------------------------------------------------------------------------- #
def main(argv=None) -> int:
    from .pool_cli import main as cli_main
    return cli_main(argv)


if __name__ == "__main__":
    sys.exit(main())
