"""Deleting a pool, so that it can be brought back (plans/mission_control.md).

trash_pool moves a pool's whole folder to .trash/<name>-<date>-<time>/ beside it (one rename, on the
same filesystem; nothing is erased) and restore_pool moves it back as it was. Emptying .trash is left
to people.

A pool in use is never moved: a runner that is there (or stopped updating and may be), or a PBS job
of it that is queued or running. A runner that starts at the same moment is told to stop (the order's
stop switch is set first, then the pool is looked at again); restoring puts the switch back.

The trashed pool takes its old entry's place in the registry (~/.tres/pools), so the node hours its
jobs used still count against the user's caps; nothing under .trash is ever listed as a pool. Its
trash.json says where it came from. Stdlib only.
"""
from __future__ import annotations

import getpass
import json
import os
import stat
import time
from pathlib import Path

from .pool import (Pool, PoolError, append_event, iso, node_name, pool_key, read_statuses, register_pool,
                   registered_pools, registry_dir, write_atomic)
from .priority import Priority, op_stop
from .utils import REPO_ROOT

TRASH = ".trash"
LONG_SILENT = 3600.0      # a runner elsewhere that has not updated for an hour is taken for gone


def in_trash(path) -> bool:
    return TRASH in Path(path).parts


def users_of(pool: Pool) -> list[str]:
    """What is using the pool now (or may be): its runners and PBS jobs, in words."""
    from .claims import PBS_ID, pbs_job_gone
    from .jobs import Jobs
    out = []
    for st in read_statuses(pool):
        if st.get("state") == "exited" or st.get("gone"):
            continue
        who = st.get("runner") or f"{st.get('node')}.{st.get('job')}"
        if not st.get("silent"):
            out.append(f"runner {who} is there")
            continue
        age = float(st.get("age_s") or 0)
        job = str(st.get("job") or "")
        if age > LONG_SILENT or (PBS_ID.fullmatch(job) and pbs_job_gone(job) is True):
            continue
        out.append(f"runner {who} has not updated for {round(age / 60)} min and may still be there")
    if pool.path("jobs").is_dir():
        for s in Jobs(pool).refresh():
            out.append(f"job {s['job']} is queued or running" if s.get("job") else "a job is being submitted")
    return out


def _registry_drop(key: str) -> None:
    try:
        (registry_dir() / f"{key}.json").unlink(missing_ok=True)
    except OSError:
        pass


def trash_pool(pool: Pool, *, name: str | None = None, via: str = "cli") -> dict:
    """Move a pool to the trash beside it. With `name`, refused unless the pool is still called
    that (a key is a path, and another pool may be there by now)."""
    pool.require()
    meta, root = pool.meta(), pool.root
    if name is not None and name != meta.get("name"):
        raise PoolError(f"the pool at {root} is called {meta.get('name')!r}, not {name!r}: look again")
    if in_trash(root):
        raise PoolError(f"{root} is in the trash already")
    if root == REPO_ROOT or root in REPO_ROOT.parents or root == Path.home():
        raise PoolError(f"{root} holds more than a pool: not moved")
    busy = users_of(pool)
    if busy:
        raise PoolError("in use: " + "; ".join(busy[:3]) + ". Stop it first, then delete it once it has left")
    prio = Priority(pool)
    cur = prio.current()
    before = {"pause": bool(cur.get("pause")), "stop": bool(cur.get("stop"))}
    if not before["stop"]:
        prio.apply(op_stop, via=via, change="stop (being deleted)")
    busy = users_of(pool)
    if busy:
        raise PoolError("just taken into use: " + "; ".join(busy[:3]) + ". It was told to stop; delete it once it has left")
    bin_dir = root.parent / TRASH
    key, stamp = pool_key(root), time.strftime("%Y%m%d-%H%M%S")
    try:
        if not bin_dir.is_dir():
            bin_dir.mkdir()
            os.chmod(bin_dir, stat.S_IMODE(os.stat(root.parent).st_mode))      # a shared folder's trash is shared
        dest, n = bin_dir / f"{root.name}-{stamp}", 1
        while dest.exists():
            n += 1
            dest = bin_dir / f"{root.name}-{stamp}.{n}"
        append_event(pool, "trashed", node=node_name(), job="mc", via=via, to=str(dest))
        write_atomic(pool.path("trash.json"), json.dumps({"from": str(root), "name": meta.get("name"), "by": getpass.getuser(),
                                                          "via": via, "time": iso(), "before": before}, indent=1) + "\n")
        os.rename(root, dest)
    except OSError as e:
        pool.path("trash.json").unlink(missing_ok=True)
        raise PoolError(f"could not move {root} to the trash: {e}")
    _registry_drop(key)
    register_pool(Pool(dest))                 # its jobs' node hours still count
    return {"name": meta.get("name"), "from": str(root), "path": str(dest), "key": key, "trash": pool_key(dest)}


def trashed_pools() -> dict[str, str]:
    """key -> folder of the pools this user has in the trash (from the registry)."""
    return {pool_key(p): p for p in registered_pools() if in_trash(p) and Path(p, "trash.json").is_file()}


def restore_pool(path, *, via: str = "cli") -> Pool:
    """Bring a pool back from the trash to where it was, as it was. It only ever goes back beside
    the .trash it is in, whatever its trash.json says."""
    p = Path(path).expanduser().resolve()
    try:
        info = json.loads((p / "trash.json").read_text())
        home = Path(info["from"])
    except (OSError, ValueError, KeyError, TypeError):
        raise PoolError(f"{p} is not a pool in the trash (no trash.json)")
    Pool(p).require()
    if p.parent.name != TRASH or home.parent != p.parent.parent:
        raise PoolError(f"{p} did not come from beside its trash: move it back by hand")
    if os.path.lexists(home):
        raise PoolError(f"{home} exists now: rename or delete that one first")
    key = pool_key(p)
    try:
        os.rename(p, home)
    except OSError as e:
        raise PoolError(f"could not move {p} back: {e}")
    pool = Pool(home)
    pool.path("trash.json").unlink(missing_ok=True)
    _registry_drop(key)
    register_pool(pool)
    was = info.get("before") if isinstance(info.get("before"), dict) else {}

    def back(v):
        v["pause"], v["stop"] = bool(was.get("pause")), bool(was.get("stop"))
        return v
    if not was.get("stop"):
        Priority(pool).apply(back, via=via, change="back from the trash, as it was")
    append_event(pool, "restored", node=node_name(), job="mc", via=via)
    return pool
