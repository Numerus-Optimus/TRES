#!/usr/bin/env python3
"""What claims rely on, checked across two nodes of a job array on a shared file system.

  gpfs_check.py DIR ROLE        (ROLE 1 or 2, e.g. $PBS_ARRAY_INDEX; both started together)

Both roles meet at the next whole 20 seconds, then:
1. race: each tries to create the same 200 files exclusively (as tres.core.pool.create_exclusive
   does: write a temporary file, then link it into place) and to rename the same 200 files away
   (as a claim takeover does); afterwards every file must have exactly one winner;
2. visibility: role 1 appends a timestamped line every 0.1 s for 20 s; role 2 reads the file and
   records how late each line arrives (the delay a live log or a status file has between nodes).
Writes DIR/race-ROLE.json and DIR/visibility.json; role 2 prints the verdict once both are done.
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


def main(d, role) -> int:
    d = Path(d)
    (d / "race").mkdir(parents=True, exist_ok=True)
    (d / "ren").mkdir(parents=True, exist_ok=True)
    if role == "1":
        for i in range(N):
            (d / "ren" / f"r{i}").write_text("x")
    start = (int(time.time()) // 20 + 1) * 20 + (20 if role == "1" else 20)
    time.sleep(max(0, start - time.time()))
    wins, renames = [], []
    for i in range(N):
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
    delays, seen, t_end = [], 0, time.time() + 40
    while time.time() < t_end and seen < 200:
        try:
            lines = vis.read_text().splitlines()
        except OSError:
            lines = []
        now = time.time()
        for ln in lines[seen:]:
            parts = ln.split()
            if len(parts) == 2:
                delays.append(now - float(parts[1]))
        seen = max(seen, len(lines))
        time.sleep(0.02)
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
    res = {"exclusive_create_ok": not both_won and not none_won,
           "split": [len(a["wins"]), len(b["wins"])], "both_won": sorted(both_won)[:10],
           "rename_ok": not both_ren and len(set(a["renames"]) | set(b["renames"])) == N,
           "lines_seen": seen,
           "delay_s": {"median": delays[len(delays) // 2] if delays else None,
                       "p95": delays[int(len(delays) * 0.95)] if delays else None,
                       "max": delays[-1] if delays else None}}
    (d / "visibility.json").write_text(json.dumps(res, indent=1))
    print(json.dumps(res, indent=1))
    return 0 if res["exclusive_create_ok"] and res["rename_ok"] else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1], sys.argv[2]))
