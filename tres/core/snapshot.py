"""Which solves are done, saved in the pool now and then, so that a runner (or helper) that starts on a pool with
millions of results need not read them all: it takes the newest snapshot and reads the rows that came after it.

  done.d/<how many are done>.bin    a line of JSON, then the done bits of every round (tres.core.work), compressed:
    {"pool": [created, seed], "requests": [ids, in the order they are read: it gives configurations their numbers, and
     says which request asked for a solve first; none came in between or before since],
     "files": {results file: bytes of it that are in here}, "rounds": [[sha, settings key, repeat, round, bytes]...],
     "orphans": [attempts no request named], "sha1": of the bits}

Whoever has read WORTH more results than the newest snapshot holds writes one; the two newest are kept. A snapshot
only saves time: one that is damaged, or does not fit the pool, is not used. Pools of format 2 only. Stdlib only.
"""
from __future__ import annotations

import hashlib
import json
import os
import tempfile
import zlib
from pathlib import Path

from .pool import SHARED_FILE_MODE, Pool, make_dir

WORTH = 1_000_000             # results that make a snapshot worth writing
ORPHANS = 10_000              # with more rows no request names, none is written


def newest(pool: Pool) -> tuple[int, Path] | None:
    best = None
    try:
        with os.scandir(pool.path("done.d")) as it:
            for e in it:
                if e.name.endswith(".bin") and e.name[:-4].isdigit() and (best is None or int(e.name[:-4]) > best[0]):
                    best = (int(e.name[:-4]), Path(e.path))
    except OSError:
        pass
    return best


def in_order(pool: Pool, ids: list) -> bool:
    """Whether these requests are the pool's first ones, in the order that whoever opens it now reads them."""
    return [f.stem for f in pool.request_files()[:len(ids)]] == list(ids)


def maybe(work) -> Path | None:
    """Write a snapshot if it is worth it."""
    if work.fmt < 2 or not work.bits or work.n_done - work.snapshot < WORTH or work._mine:     # (_mine: done, but not seen in a file yet)
        return None
    have = newest(work.pool)
    work.snapshot = have[0] if have and have[1] != work.misfit else 0
    if work.n_done - work.snapshot < WORTH:
        return None
    out = None
    try:
        if len(work._orphans) <= ORPHANS and in_order(work.pool, work.request_ids):
            out = write(work)
    except OSError:                          # no room, no right to: the next one will
        pass
    work.snapshot = work.n_done              # (tried: not again before as many more)
    return out


def write(work) -> Path | None:
    pool, rounds, parts = work.pool, [], []
    for (sha, skey, repeat), slot in work.slots.items():
        for r in slot.rounds:
            x = r.done()
            if x:
                part = x.to_bytes((x.bit_length() + 7) >> 3, "little")
                rounds.append([sha, skey, repeat, r.name, len(part)])
                parts.append(part)
    data = b"".join(parts)
    meta = pool.meta()
    head = {"pool": [meta.get("created"), meta.get("seed")], "requests": list(work.request_ids), "rounds": rounds, "orphans": list(work._orphans),
            "files": {f.name: off for f, off in work._offsets.items()}, "sha1": hashlib.sha1(data).hexdigest()}
    d = pool.path("done.d")
    make_dir(d)
    target = d / f"{work.n_done:012d}.bin"
    fd, tmp = tempfile.mkstemp(prefix=".snapshot.", dir=d)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(json.dumps(head).encode() + b"\n" + zlib.compress(data, 1))
        os.chmod(tmp, SHARED_FILE_MODE if pool.shared else 0o600)
        if work.misfit is not None:
            work.misfit.unlink(missing_ok=True)
            work.misfit = None
        os.link(tmp, target)
    except FileExistsError:                  # someone else's, of the same moment
        pass
    finally:
        os.unlink(tmp)
    for f in sorted(x for x in d.glob("*.bin") if x.stem.isdigit())[:-2]:
        try:
            f.unlink()
        except OSError:
            pass
    return target


def load(work) -> bool:
    """Into a Work that has read nothing yet: the newest snapshot's requests and what they have done; whether
    there was one that fits."""
    pool = work.pool
    have = newest(pool) if pool.exists and pool.format >= 2 else None
    if have is None:
        return False
    work.misfit = have[1]                    # (until it is seen to fit)
    try:
        with open(have[1], "rb") as fh:
            head = json.loads(fh.readline())
            data = zlib.decompress(fh.read())
        meta = pool.meta()
        if head["pool"] != [meta.get("created"), meta.get("seed")] or hashlib.sha1(data).hexdigest() != head["sha1"]:
            return False
        files = {pool.path("results.d", name): int(off) for name, off in head["files"].items()}
        if any(f.stat().st_size < off for f, off in files.items()) or not in_order(pool, head["requests"]):
            return False
        work.load_requests()
        if work.request_ids[:len(head["requests"])] != head["requests"]:
            return False
        at, found = 0, []
        for sha, skey, repeat, name, size in head["rounds"]:
            slot = work.slots.get((sha, skey, repeat))
            rd = None if slot is None else slot.round(name)
            part, at = data[at:at + size], at + size
            x = int.from_bytes(part, "little")
            if rd is None or len(part) != size or x & ~rd.asked.value:
                return False
            found.append((rd, part, x))
    except (OSError, ValueError, KeyError, TypeError, zlib.error):
        return False
    for rd, part, x in found:
        rd.restore(part, x)
        work.n_done += rd.n_done
    work._offsets.update(files)
    for a in head["orphans"]:
        work._orphan(a, None, None)
    work._adopt()
    work.snapshot, work.version, work.misfit = have[0], work.version + 1, None
    return True

