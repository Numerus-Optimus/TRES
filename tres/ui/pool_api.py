"""Mission Control's view of a pool: the /api/pool/* endpoints of tres.ui.serve.

Reads and writes the pool directory directly (plans: Mission Control, Phase 3). Changes to the
order go through tres.core.priority as operations (via="mission-control"), so they never undo
a change someone else made at the same moment. Stdlib only.
"""
from __future__ import annotations

import json
import re
import threading
from pathlib import Path

from tres.core.pool import LogArchive, Pool, PoolError, read_events, read_statuses
from tres.core.priority import (Priority, Ranking, op_clear, op_first, op_park, op_pause, op_stop,
                                op_unpark, op_unpause, validate_selector)
from tres.core.utils import REPO_ROOT

LIVE_RE = re.compile(r"^[A-Za-z0-9_.\[\]-]+/slot-\d{3}$")
READ_MAX = 256 * 1024
OPS = {"first", "park", "unpark", "pause", "unpause", "stop", "clear"}


class ApiFail(Exception):
    def __init__(self, status, msg):
        super().__init__(msg)
        self.status = status


class PoolApi:
    def __init__(self, root):
        self.pool = Pool(root)
        self.root = str(self.pool.root)
        self._work = None
        self._lock = threading.Lock()

    def work(self):
        with self._lock:
            if self._work is None:
                self._work = self.pool.work()
            else:
                self._work.load_requests()
                self._work.read_results()
            return self._work

    # ------------------------------------------------------------------ #
    def handle(self, method: str, sub: str, q: dict, body) -> tuple[int, dict]:
        try:
            if not self.pool.exists:
                raise ApiFail(404, f"{self.root} is not a pool (no pool.json)")
            fn = getattr(self, f"{method.lower()}_{sub.replace('-', '_')}", None)
            if fn is None:
                raise ApiFail(404, f"no endpoint {method} /api/pool/{sub}")
            return 200, (fn(q, body) if method == "POST" else fn(q))
        except ApiFail as e:
            return e.status, {"error": str(e)}
        except PoolError as e:
            return 409, {"error": str(e)}

    # ---- reading ----
    def get_status(self, q):
        w = self.work()
        errs: list = []
        cur = Priority(self.pool).current(errs)
        sts = read_statuses(self.pool)
        alive = [s for s in sts if s.get("state") != "exited" and not s.get("silent")]
        return {"pool": self.root, "name": self.pool.meta().get("name"), "attempts": len(w.attempts),
                "done": len(w.done), "pending": len(w.attempts) - len(w.done),
                "duplicates": sum(w.duplicates.values()), "runners": sts, "alive": len(alive),
                "priority": {k: cur.get(k) for k in ("version", "pause", "stop", "tiers", "park", "first", "by")},
                "priority_errors": errs, "cpu": self.pool.cpu(),
                "uno": {k: {"build": v["build"]} for k, v in self.pool.uno_bindings().items()},
                "tags": sorted({t for s in w.solves.values() for t in s["tags"]})}

    def get_events(self, q):
        return {"events": read_events(self.pool, q.get("since"))[-500:]}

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
        return {"current": Priority(self.pool).current(errs), "errors": errs}

    def get_history(self, q):
        return {"history": Priority(self.pool).history()[-200:]}

    def get_list(self, q):
        w = self.work()
        prio = Priority(self.pool)
        cur = prio.current()
        rk = Ranking(w, cur, self.pool.seed, prio.read_first(cur.get("first")))
        limit = min(int(q.get("limit") or 50), 500)
        out = []
        for a in rk.order(w.pending()):
            sid = w.attempts[a][0]
            s = w.solves[sid]
            out.append({"attempt": a, "problem": w.problems[s["problem"]]["name"],
                        "config": w.configs[s["config"]]["label"], "tier": rk.tier_name(a),
                        "parked": rk.parked(sid)})
            if len(out) >= limit:
                break
        return {"pending": out}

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
        v = Priority(self.pool).apply(fn, via="mission-control", change=change)
        return {"version": v["version"], "change": change}

    def post_add(self, q, body):
        from tres.core.problem_sets import load_problem_set
        from tres.core.search_space import all_configs
        body = body or {}
        spec = body.get("problem_set", "")
        sets_dir = (REPO_ROOT / "problems" / "sets").resolve()
        path = (REPO_ROOT / spec).resolve()
        if sets_dir not in path.parents or path.suffix != ".json":
            raise ApiFail(400, "problem_set must be one of problems/sets/*.json")
        tag = body.get("tag", "")
        if not re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", tag):
            raise ApiFail(400, "give a tag (letters, digits, . _ -)")
        cfgs = body.get("configs")
        if cfgs == "all":
            configs = [(None, c) for c in all_configs(include_deferred=True)]
        elif isinstance(cfgs, list) and cfgs and all(isinstance(c, dict) for c in cfgs):
            configs = [(None, c) for c in cfgs]
        else:
            raise ApiFail(400, 'configs must be "all" or a list of option objects')
        summary = self.pool.add_request(
            load_problem_set(path), configs, time_limit=float(body.get("time_limit", 20)),
            threads=int(body.get("threads", 1)), repeats=int(body.get("repeats", 1)),
            tags=[tag], again=bool(body.get("again")), by="mission-control")
        return summary
