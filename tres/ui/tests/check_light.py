"""Mission Control's weight on a big pool: python -m tres.ui.tests.run --only light

The helper (python -m tres.ui.serve) runs as its own process on the synthetic pool of
tres/core/tests/synth_pool.py (130,860 attempts, 100,000 done) and answers what the page asks on
every refresh. Its CPU time comes from /proc/<pid>/stat and its peak memory from VmHWM, so the
numbers are the helper's alone. The budget (plans/frontend.md, "Light enough for a login node"):

  warm refresh   median of 10, with 240 new results appended before each   <= 0.1 s CPU
  peak memory    VmHWM                                                     <= 500 MB
  cold start     the first refresh (reads every request and result)        <= COLD_S
  rerank         the first refresh after a new version of the order        <= RERANK_S
  pool list      /api/pools, whose boxes count every pool (tres.core.tally):
    cold         the first one (reads every request and result)            <= POOLS_COLD_S
    warm         median of 10, with 240 new results appended before each   <= WARM_S
  board          the Queue board (plans/queue_board.md), its first page of each column:
    warm         median of 10, with 240 new results appended before each   <= BOARD_WARM_S
    move to top  one solve to the top, then the board again (a rerank)     <= MOVE_S
    to the end   one solve to the bottom: the whole Queue becomes the
                 manual order (its first list file <= FIRST_MB)            <= END_S
    hold all     every solve of the Queue into Stage, then the board        <= HOLD_S
  (running solves again is not measured here: the synthetic problems have no files to run.)

    python -m tres.ui.tests.check_light          # also prints the numbers
    python -m tres.ui.tests.check_light --pool DIR   # the same refreshes on an existing pool,
                                                     # read-only (nothing appended, no new order)

The helper listens on a Unix socket in a private folder (never a TCP port: on a cluster's login
node any user could reach one). TRES_SYNTH_CACHE moves the synthetic pool (e.g. to /tmp there).
"""
from __future__ import annotations

import argparse
import http.client
import json
import os
import socket
import statistics
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from tres.core.pool import Work, pool_key
from tres.core.priority import Priority, op_first, op_park, op_unpark
from tres.core.tests import synth_pool
from tres.ui.tests.common import Checks, main_for

REPO = Path(__file__).resolve().parents[3]
WARM_S, MEMORY_MB, COLD_S, RERANK_S, POOLS_COLD_S = 0.1, 500, 6.0, 1.5, 1.5
BOARD_WARM_S, MOVE_S, END_S, HOLD_S, FIRST_MB = 0.1, 1.5, 3.0, 3.0, 2.5
TICK_ROWS, TICKS = 240, 10
CLK = os.sysconf("SC_CLK_TCK")


def cpu_s(pid: int) -> float:
    fields = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
    return (int(fields[11]) + int(fields[12])) / CLK      # utime, stime


def peak_mb(pid: int) -> float:
    for line in Path(f"/proc/{pid}/status").read_text().splitlines():
        if line.startswith("VmHWM:"):
            return int(line.split()[1]) / 1024
    return float("nan")


class _UnixConn(http.client.HTTPConnection):
    def __init__(self, path, **kw):
        super().__init__("localhost", **kw)
        self._path = str(path)

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(self._path)


class Helper:
    """python -m tres.ui.serve on a Unix socket in a private temporary folder, as its own process."""

    def __init__(self, pool_root: Path, env: dict):
        self.port = 8899                                   # the Host it answers to (no TCP port opened)
        self._dir = tempfile.mkdtemp(prefix="tres-light-sock-")
        self.sock = Path(self._dir) / "mc.sock"
        self.proc = subprocess.Popen(
            [sys.executable, "-m", "tres.ui.serve", "--no-llm", "--quiet", "--socket", str(self.sock),
             "--public-port", str(self.port), "--idle-exit", "600", "--pool", str(pool_root)],
            cwd=REPO, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        self.token = None
        t0 = time.time()
        while time.time() - t0 < 60 and self.token is None:
            line = self.proc.stdout.readline()
            if "token=" in line:
                self.token = line.split("token=", 1)[1].split()[0]
            elif not line and self.proc.poll() is not None:
                break
        if self.token is None:
            raise RuntimeError("the helper did not start")

    def post(self, path: str, body: dict):
        data = json.dumps(body).encode()
        c = _UnixConn(self.sock, timeout=120)
        c.request("POST", path, body=data, headers={"Host": f"127.0.0.1:{self.port}", "X-TRES-Token": self.token,
                                                   "Content-Type": "application/json"})
        r = c.getresponse()
        out = r.read()
        c.close()
        return r.status, json.loads(out)

    def get(self, path: str):
        c = _UnixConn(self.sock, timeout=120)
        c.request("GET", path, headers={"Host": f"127.0.0.1:{self.port}", "X-TRES-Token": self.token})
        r = c.getresponse()
        body = r.read()
        c.close()
        return r.status, json.loads(body)

    def stop(self):
        self.proc.terminate()
        try:
            self.proc.wait(10)
        except subprocess.TimeoutExpired:
            self.proc.kill()
        import shutil
        shutil.rmtree(self._dir, ignore_errors=True)


def refresh(h: Helper, key: str, since: str | None) -> tuple[float, dict]:
    """What the page asks on one refresh; returns (CPU seconds the helper spent, the overview)."""
    c0 = cpu_s(h.proc.pid)
    q = f"/api/pool/overview?pool={key}&limit=15" + (f"&since={since}" if since else "")
    st, d = h.get(q)
    if st != 200:
        raise RuntimeError(f"overview: {st} {d}")
    return cpu_s(h.proc.pid) - c0, d


def pool_list(h: Helper, key: str) -> tuple[float, dict]:
    """The pool list, as the page asks on every refresh; returns (CPU seconds, this pool's entry)."""
    c0 = cpu_s(h.proc.pid)
    st, d = h.get("/api/pools")
    if st != 200:
        raise RuntimeError(f"pools: {st} {d}")
    return cpu_s(h.proc.pid) - c0, next(x for x in d["pools"] if x["key"] == key)


def measure() -> dict:
    pool = synth_pool.build()
    synth_pool.reset(pool)
    key = pool_key(pool.root)
    with tempfile.TemporaryDirectory(prefix="tres-light-") as reg:
        env = {**os.environ, "TRES_POOL_REGISTRY": reg, "TRES_HUB_NO_REMOTE": "1"}
        h = Helper(pool.root, env)
        try:
            pools_cold, x = pool_list(h, key)
            first = dict(x["tally"])
            cold, d = refresh(h, key, None)
            since = (d.get("events") or [{}])[-1].get("time")
            pools_warm = []
            work = Work(pool, read_results=False)
            pending = [a for a in sorted(work.attempts)]
            done_now = set(Work(pool).done)
            todo = [a for a in pending if a not in done_now]
            warm = []
            for i in range(TICKS):
                synth_pool.append_results(pool, work, todo[i * TICK_ROWS:(i + 1) * TICK_ROWS])
                t, d = refresh(h, key, since)
                warm.append(t)
                t, x = pool_list(h, key)
                pools_warm.append(t)
            Priority(pool).apply(op_first({"tags": ["small"]}, "small first"), via="check", change="first small")
            rerank, d2 = refresh(h, key, since)
            Priority(pool).apply(op_park({"tags": ["small"]}), via="check", change="park small")
            pools_park, px = pool_list(h, key)
            pools_park2, _ = pool_list(h, key)
            Priority(pool).apply(op_unpark(None), via="check", change="unpark")
            refresh(h, key, since)
            out = {"cold_s": cold, "warm_s": warm, "warm_median_s": statistics.median(warm), "rerank_s": rerank,
                   "done_after": d2["status"]["done"], "next_after": [x["tier"] for x in d2["next"][:3]],
                   "pools_cold_s": pools_cold, "pools_warm_median_s": statistics.median(pools_warm),
                   "tally_first": first, "tally_after": x["tally"], "tally_park": px["tally"], "pools_park_s": pools_park,
                   "pools_park2_s": pools_park2}
            out.update(measure_board(h, pool, key, work, todo[TICKS * TICK_ROWS:]))
            out["peak_mb"] = peak_mb(h.proc.pid)
        finally:
            h.stop()
            synth_pool.reset(pool)
    return out


def measure_board(h: Helper, pool, key: str, work, todo: list) -> dict:
    """The Queue board on the big pool: warm pages, a move to the top, one to the end (the whole
    Queue materialized as the manual order), every Queue solve held in Stage."""
    def cpu(f):
        c0 = cpu_s(h.proc.pid)
        r = f()
        return cpu_s(h.proc.pid) - c0, r
    board = f"/api/pool/board?pool={key}&limit=100"
    cold, (st, b) = cpu(lambda: h.get(board))
    if st != 200:
        raise RuntimeError(f"board: {st} {b}")
    warm = []
    for i in range(TICKS):
        synth_pool.append_results(pool, work, todo[i * TICK_ROWS:(i + 1) * TICK_ROWS])
        t, (st, b) = cpu(lambda: h.get(board))
        warm.append(t)
    queue_ids = [x["solve"] for x in b["columns"]["queue"]["cards"]]
    last = queue_ids[-1]
    move, _ = cpu(lambda: (h.post(f"/api/pool/board-move?pool={key}", {"solves": [last], "to": "queue", "position": "top",
                                                                         "via": "check"}), h.get(board)))
    _, (st, b2) = cpu(lambda: h.get(board))
    end, (res, _) = cpu(lambda: (h.post(f"/api/pool/board-move?pool={key}", {"solves": [queue_ids[1]], "to": "queue",
                                                                             "position": "bottom", "via": "check"}), h.get(board)))
    cur = Priority(pool).current()
    first_mb = pool.path("priority.d", cur["first"]).stat().st_size / 1e6 if cur.get("first") else 0.0
    queue_n = b2["counts"]["queue"]
    hold, (resh, b3) = cpu(lambda: (h.post(f"/api/pool/board-move?pool={key}", {"select": {"column": "queue"}, "to": "stage",
                                                                                "via": "check"}), h.get(board)[1]))
    return {"board_cold_s": cold, "board_warm_median_s": statistics.median(warm), "board_warm_s": warm,
            "move_s": move, "moved_first": b2["columns"]["queue"]["cards"][0]["solve"] == last,
            "end_s": end, "first_mb": first_mb, "end_moved": res[1].get("moved"), "queue_n": queue_n,
            "hold_s": hold, "held": resh[1].get("moved"), "stage_after": b3["counts"]["stage"]}


def measure_existing(root: Path) -> dict:
    """The same refreshes on an existing pool, read-only: cold, 10 warm (whatever runners add
    meanwhile), peak memory."""
    key = pool_key(Path(root))
    with tempfile.TemporaryDirectory(prefix="tres-light-") as reg:
        env = {**os.environ, "TRES_POOL_REGISTRY": reg, "TRES_HUB_NO_REMOTE": "1"}
        h = Helper(Path(root), env)
        try:
            cold, d = refresh(h, key, None)
            warm = []
            for _ in range(TICKS):
                time.sleep(1)
                warm.append(refresh(h, key, None)[0])
            return {"pool": str(root), "attempts": d["status"]["attempts"], "done": d["status"]["done"],
                    "cold_s": cold, "warm_median_s": statistics.median(warm), "warm_max_s": max(warm),
                    "peak_mb": peak_mb(h.proc.pid)}
        finally:
            h.stop()


def run(ctx) -> Checks:
    c = Checks("light")
    m = measure()
    c(f"warm refresh: median CPU <= {WARM_S} s (with {TICK_ROWS} new results each)", m["warm_median_s"] <= WARM_S,
      f"{m['warm_median_s']:.3f} s; all {[round(x, 3) for x in m['warm_s']]}")
    c(f"peak memory <= {MEMORY_MB} MB", m["peak_mb"] <= MEMORY_MB, f"{m['peak_mb']:.0f} MB")
    c(f"cold start <= {COLD_S} s CPU", m["cold_s"] <= COLD_S, f"{m['cold_s']:.2f} s")
    c(f"rerank (a new order version) <= {RERANK_S} s CPU", m["rerank_s"] <= RERANK_S, f"{m['rerank_s']:.2f} s")
    c(f"the pool list, cold <= {POOLS_COLD_S} s CPU, with the pool counted", m["pools_cold_s"] <= POOLS_COLD_S
      and (m["tally_first"]["solves"], m["tally_first"]["finished"], m["tally_first"]["to_run"]) == (130_860, 100_000, 30_860),
      f"{m['pools_cold_s']:.2f} s, {m['tally_first']}")
    c(f"the pool list, warm: median CPU <= {WARM_S} s (with {TICK_ROWS} new results each)", m["pools_warm_median_s"] <= WARM_S
      and m["tally_after"]["finished"] == 100_000 + TICKS * TICK_ROWS, f"{m['pools_warm_median_s']:.3f} s, {m['tally_after']}")
    c(f"the pool list after a park rule (which solves it matches) <= {RERANK_S} s CPU, then <= {WARM_S} s", m["pools_park_s"] <= RERANK_S
      and m["pools_park2_s"] <= WARM_S and 0 < m["tally_park"]["staged"] < m["tally_park"]["to_run"],
      f"{m['pools_park_s']:.2f} s, {m['pools_park2_s']:.3f} s, {m['tally_park']}")
    c(f"board, warm: median CPU <= {BOARD_WARM_S} s (with {TICK_ROWS} new results each)", m["board_warm_median_s"] <= BOARD_WARM_S,
      f"{m['board_warm_median_s']:.3f} s; all {[round(x, 3) for x in m['board_warm_s']]}; cold {m['board_cold_s']:.2f} s")
    c(f"board: a move to the top, then the board again, <= {MOVE_S} s CPU", m["move_s"] <= MOVE_S and m["moved_first"],
      f"{m['move_s']:.2f} s")
    c(f"board: a move to the end of {m['queue_n']:,} solves <= {END_S} s CPU, its list <= {FIRST_MB} MB",
      m["end_s"] <= END_S and m["first_mb"] <= FIRST_MB and m["end_moved"] == 1, f"{m['end_s']:.2f} s, {m['first_mb']:.2f} MB")
    c(f"board: every Queue solve held in Stage <= {HOLD_S} s CPU", m["hold_s"] <= HOLD_S and m["held"] == m["stage_after"] > 0,
      f"{m['hold_s']:.2f} s, {m['held']} held, Stage {m['stage_after']}")
    c("the refreshes see the new results and the new order",
      m["done_after"] == 100_000 + TICKS * TICK_ROWS and m["next_after"] and set(m["next_after"]) == {"small first"},
      (m["done_after"], m["next_after"]))
    ctx_print = ctx.get("print") if isinstance(ctx, dict) else None
    if ctx_print or __name__ == "__main__":
        print(json.dumps({k: (round(v, 3) if isinstance(v, float) else v) for k, v in m.items() if k not in ("warm_s", "board_warm_s")}))
    return c


if __name__ == "__main__":
    ap = argparse.ArgumentParser(allow_abbrev=False)
    ap.add_argument("--pool", help="measure this existing pool, read-only, instead of the checks")
    a = ap.parse_args()
    if a.pool:
        print(json.dumps({k: (round(v, 3) if isinstance(v, float) else v) for k, v in measure_existing(Path(a.pool)).items()}))
    else:
        main_for(run)
