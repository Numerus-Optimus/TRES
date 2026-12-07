#!/usr/bin/env python3
"""How several runners shared a pool (plans/split_by_solve.md), from the pool's own files:

  split_check.py POOL          (from the checkout: python3 scripts/lcrc/split_check.py POOL)
  split_check.py POOL move     moves the last solve of the Queue to its top, while runners work

For each tag: the solves each node did, when, how many a second, and how busy its cores were. Then the
runners' claims (versions written, races lost, milliseconds each), how long after a solve was moved in
the Queue it started, and how the nodes' speeds compare (the same configuration of the same problem on
several nodes). It changes nothing (but for `move`). Times are the pool's, to the second. Stdlib only.
"""
import calendar
import collections
import csv
import json
import statistics
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from tres.core import board                                       # noqa: E402
from tres.core.pool import Pool, read_events                      # noqa: E402
from tres.core.priority import Priority                           # noqa: E402


def secs(stamp: str) -> int:
    return calendar.timegm(time.strptime(stamp[:19], "%Y-%m-%dT%H:%M:%S"))


def move(root: str) -> int:
    pool = Pool(root).require()
    work, going = pool.work(), board.running_solves(pool)
    queue = [s for s in board.solve_lists(work, board.ranking(pool, work))[0] if s not in going]
    print(board.move(pool, work, queue[-1:], to="queue", position="top", via="cli")["change"], "of", len(queue))
    return 0


def main(root: str) -> int:
    pool = Pool(root).require()
    work = pool.work()
    rows, n = {}, 0
    for f in pool.results_files():
        with open(f, newline="") as fh:
            for r in csv.DictReader(fh):
                n += 1
                rows.setdefault(r["attempt"], r)
    missing = [a for a in work.attempts if a not in rows]
    print(f"{len(work.attempts)} solves, {len(rows)} done, {len(missing)} missing, {n - len(rows)} done twice")
    ev = read_events(pool)
    cores = {f"{e['node']}.{e['job']}": e.get("cores") for e in ev if e["event"] == "started"}

    tag_of = {}
    for f in pool.request_files():
        req = json.loads(f.read_text())
        for p in req["problems"]:
            for c in req["configs"]:
                tag_of.setdefault((p["sha1"], c), (req.get("tags") or ["?"])[0])
    by = collections.defaultdict(list)
    for r in rows.values():
        by[tag_of.get((r["problem_sha"], r["config_id"]), "?")].append(r)
    for tag, rs in sorted(by.items(), key=lambda kv: min(r["started"] for r in kv[1])):
        t0 = min(secs(r["started"]) for r in rs)
        print(f"\n{tag}: {len(rs)} solves, {dict(collections.Counter(r['category'] for r in rs))}, from {min(r['started'] for r in rs)}")
        for key in sorted({f"{r['node']}.{r['job']}" for r in rs}):
            mine = [r for r in rs if f"{r['node']}.{r['job']}" == key]
            a, b = min(secs(r["started"]) for r in mine), max(secs(r["finished"]) for r in mine)
            used = sum(float(r["wall_time"] or 0) for r in mine)
            k = cores.get(key)
            busy = f"{100 * used / (max(1, b - a) * k):.0f}% of {k} cores busy" if k else ""
            print(f"  {key}: {len(mine)} solves, +{a - t0} s to +{b - t0} s, {len(mine) / max(1, b - a):.1f} a second, {busy}")
        per = collections.Counter((secs(r["finished"]) - t0) // 10 for r in rs)
        print("  finished a second, in 10 s steps:", " ".join(f"{per[i] / 10:.0f}" for i in range(max(per) + 1)))

    print("\nrunners:")
    for e in ev:
        if e["event"] == "exited":
            cl = e.get("claims") or {}
            w = cl.get("taken") or 0
            print(f"  {e['node']}.{e['job']}: left {e['time']}, {e.get('reason')}; claims: {w} written, {cl.get('lost')} races lost, "
                  f"{(cl.get('ms') or 0) / max(1, w):.0f} ms each")
        elif e["event"] in ("error", "solve-error", "priority-error"):
            print(f"  {e['time']} {e['node']}: {e['event']} {e.get('error')}")

    print("\nmoved in the Queue:")
    prio = Priority(pool)
    for _, f in prio.version_files():
        rec = json.loads(f.read_text())
        change, at = str((rec.get("by") or {}).get("change") or ""), f.stat().st_mtime
        if not change.startswith("move "):
            continue
        first = list(prio.read_first(rec.get("first")))
        row = next((r for a, r in rows.items() if first and a.startswith(f"{first[0]}@")), None)
        print(f"  {change}: " + (f"started {secs(row['started']) + 1 - at:.0f} s after at most, on {row['node']}" if row else "not done yet"))

    same = collections.defaultdict(lambda: collections.defaultdict(list))
    for r in rows.values():
        if r["category"] == "solved" and float(r["solve_time"] or 0) >= 0.1:
            same[(r["problem_sha"], r["config_id"])][r["node"]].append(float(r["solve_time"]))
    ratio = collections.defaultdict(list)
    for nodes in same.values():
        if len(nodes) > 1:
            mid = statistics.median(x for xs in nodes.values() for x in xs)
            for node, xs in nodes.items():
                ratio[node].append(statistics.median(xs) / mid)
    print("\nsolve time of each node over the middle of all nodes', same problem and configuration (solves of 0.1 s or more):")
    for node, xs in sorted(ratio.items()):
        q = statistics.quantiles(xs, n=20) if len(xs) > 1 else [xs[0]] * 19
        print(f"  {node}: median {statistics.median(xs):.3f} (middle 90%: {q[0]:.3f} to {q[-1]:.3f}) over {len(xs)} configurations")
    return 0 if not missing else 1


if __name__ == "__main__":
    sys.exit((move if sys.argv[2:] == ["move"] else main)(sys.argv[1]))
