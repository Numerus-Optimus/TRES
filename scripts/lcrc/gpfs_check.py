#!/usr/bin/env python3
"""What claims rely on, checked across two nodes of a job array on a shared file system: that only
one of two nodes can create a file. (How long real claims take is in each runner's status and its
`exited` event: "claims": {"taken", "lost", "ms"}.)

  gpfs_check.py DIR ROLE        (ROLE 1 or 2, e.g. $PBS_ARRAY_INDEX; both started together)

Both roles meet first (each writes ready-ROLE and waits for the other's; role 1 then names a
start time 3 s ahead, which both wait for), so the race below really is one. Then:
1. race: each tries to create the same 200 files exclusively, role 1 from the first and role 2
   from the last, so they meet in the middle (as tres.core.pool.create_exclusive
   does: write a temporary file, then link it into place) and to rename the same 200 files away
   (as claims of whole problems were taken over, until 2026-12-07); afterwards every file must have exactly one winner;
2. visibility: role 1 appends a timestamped line every 0.1 s (200 lines); role 2 follows the file
   as `pool tail -f` does (an open file, new lines read every 0.1 s) and records how late each
   line arrives (the delay a live log has between nodes), and how long role 1 took per line.
Writes DIR/race-ROLE.json and DIR/visibility.json; role 2 prints the verdict once both are done.
"raced" says whether both roles won some files: if one won everything, they did not overlap
and the race shows nothing (job B on Improv, 2026-12-05: the first version met at "the next
whole 20 s" by each node's own start time, and the two ran 20 s apart; the second walked the
files in the same order in both roles, so one led and the other trailed it, losing every file).
Stdlib only.
"""
import json
import os
import sys
import tempfile
import time
from pathlib import Path

N = 200


def create_exclusive(path: Path, text: str) -> bool:
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "w") as fh:
            fh.write(text)
        try:
            os.link(tmp, path)
            return True
        except FileExistsError:
            return False
    finally:
        os.unlink(tmp)


def wait_file(path: Path, timeout: float = 900.0) -> None:
    t0 = time.time()
    while not path.exists():
        if time.time() - t0 > timeout:
            raise SystemExit(f"gave up waiting for {path}")
        time.sleep(0.05)


def meet(d: Path, role: str) -> None:
    """Both roles are ready; then both start at the time role 1 names, 3 s ahead."""
    (d / f"ready-{role}").write_text(f"{time.time():.3f}\n")
    wait_file(d / f"ready-{'2' if role == '1' else '1'}")
    start_f = d / "start"
    if role == "1":
        tmp = d / ".start.tmp"
        tmp.write_text(f"{time.time() + 3:.3f}\n")
        os.rename(tmp, start_f)
    else:
        wait_file(start_f)
    time.sleep(max(0.0, float(start_f.read_text()) - time.time()))


def main(d, role) -> int:
    d = Path(d)
    (d / "race").mkdir(parents=True, exist_ok=True)
    (d / "ren").mkdir(parents=True, exist_ok=True)
    if role == "1":
        for i in range(N):
            (d / "ren" / f"r{i}").write_text("x")
    meet(d, role)
    wins, renames = [], []
    for i in (range(N) if role == "1" else range(N - 1, -1, -1)):
        if create_exclusive(d / "race" / f"c{i}.claim", f"{role}\n"):
            wins.append(i)
        try:
            os.rename(d / "ren" / f"r{i}", d / "ren" / f"r{i}.taken.{role}")
            renames.append(i)
        except FileNotFoundError:
            pass
    (d / f"race-{role}.json").write_text(json.dumps({"wins": wins, "renames": renames}))
    vis = d / "visibility.log"
    if role == "1":
        with open(vis, "w") as fh:
            for k in range(200):
                fh.write(f"{k} {time.time():.6f}\n")
                fh.flush()
                time.sleep(0.1)
        return 0
    delays, stamps, seen, t_end = [], [], 0, time.time() + 90
    wait_file(vis, 60)
    buf = ""
    with open(vis) as fh:                       # follow it like `pool tail -f`
        while time.time() < t_end and seen < 200:
            buf += fh.read()
            now = time.time()
            *done, buf = buf.split("\n")
            for ln in done:
                parts = ln.split()
                if len(parts) == 2:
                    delays.append(now - float(parts[1]))
                    stamps.append(float(parts[1]))
                    seen += 1
            time.sleep(0.1)
    other = d / "race-1.json"
    for _ in range(100):
        if other.exists():
            break
        time.sleep(0.5)
    a = json.loads(other.read_text())
    b = json.loads((d / f"race-{role}.json").read_text())
    both_won = set(a["wins"]) & set(b["wins"])
    none_won = set(range(N)) - set(a["wins"]) - set(b["wins"])
    both_ren = set(a["renames"]) & set(b["renames"])
    delays.sort()
    gaps = sorted(b - a - 0.1 for a, b in zip(stamps, stamps[1:]))
    res = {"exclusive_create_ok": not both_won and not none_won,
           "raced": bool(a["wins"]) and bool(b["wins"]),
           "split": [len(a["wins"]), len(b["wins"])], "both_won": sorted(both_won)[:10],
           "rename_ok": not both_ren and len(set(a["renames"]) | set(b["renames"])) == N,
           "lines_seen": seen,
           "delay_s": {"median": delays[len(delays) // 2] if delays else None,
                       "p95": delays[int(len(delays) * 0.95)] if delays else None,
                       "max": delays[-1] if delays else None},
           "writer_extra_s_per_line": {"median": gaps[len(gaps) // 2] if gaps else None,
                                       "max": gaps[-1] if gaps else None}}
    (d / "visibility.json").write_text(json.dumps(res, indent=1))
    print(json.dumps(res, indent=1))
    return 0 if res["exclusive_create_ok"] and res["rename_ok"] else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1], sys.argv[2]))
