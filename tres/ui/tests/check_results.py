"""Checks of the Results tab's numbers (tres/ui/results.py and its endpoints): python -m tres.ui.tests.run --only results_api

The live aggregates agree with what tres.core.report writes (per configuration: done, solved,
reliability, cumulative cpu time), on a pool run with the fake UNO; the endpoints answer (groups,
ranking, common problems, grid, reliability against time with its front, compare, a cell's attempt and its log); a new result
moves the numbers without reading the results again.
"""
from __future__ import annotations

import csv
import http.client
import tempfile
import threading
from pathlib import Path

from tres.core.pool import Pool, pool_key
from tres.core.report import build_report
from tres.core.tests.check_pool import CFGS, cli, fake_bin, make_problems
from tres.ui import results as results_mod
from tres.ui import serve
from tres.ui.tests.check_mission import call
from tres.ui.tests.common import Checks, free_port, main_for


def run(ctx) -> Checks:
    c = Checks("results_api")
    with tempfile.TemporaryDirectory(prefix="tres-results-") as tmp:
        tmp = Path(tmp)
        pool = Pool.init(tmp / "p", uno_bin=fake_bin(tmp / "bin"), seed=2)
        pool.add_request(make_problems(tmp / "probs", ["ra", "rb", "rc", "rfail", "re"]), CFGS, tags=["r"])
        cli("run", pool.root, "--cores", 2, "--poll", 0.2, "--quiet")
        rep = build_report(pool, "chk", {}, time_source="cpu")      # ranked by cpu time, as the live ranking below
        with open(Path(rep["report"]) / "summary.csv") as fh:
            want = {r["label"]: r for r in csv.DictReader(fh)}
        port = free_port()
        cfg = serve.Config(token="tr", port=port, uno=serve.UnoRepo(None, None), llm=serve.ModelApi(None, None), quiet=True,
                           llm_disabled=True, pool=str(pool.root), pool_roots=[])
        httpd = serve.make_server(cfg)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        conn = lambda: http.client.HTTPConnection("127.0.0.1", port, timeout=60)
        api = lambda m, p, b=None: call(conn, f"127.0.0.1:{port}", "tr", m, p, b)
        try:
            st, g = api("GET", "/api/pool/results-groups")
            c("one comparability group, all 15 solves", st == 200 and len(g["groups"]) == 1 and g["groups"][0]["solves"] == 15, g)
            gk = g["groups"][0]["key"]
            st, rk = api("GET", f"/api/pool/results-ranking?time_source=cpu")
            got = {r["label"]: r for r in rk["rows"]}
            agree = all(abs(float(want[l]["reliability"]) - got[l]["reliability"]) < 1e-9 and int(want[l]["n_solved"]) == got[l]["n_solved"]
                        and abs(float(want[l]["cum_cpu_time"]) - got[l]["cum_time"]) < 1e-3 for l in want)
            c("the live ranking agrees with tres.core.report (solved, reliability, cpu time)", st == 200 and set(got) == set(want) and agree,
              [(l, want[l]["n_solved"], got.get(l, {}).get("n_solved"), want[l]["cum_cpu_time"], got.get(l, {}).get("cum_time")) for l in want])
            c("…and ranks as it does", [r["label"] for r in rk["rows"]] == [r["label"] for r in sorted(want.values(), key=lambda r: int(r["rank"]))], rk["rows"])
            st, gr = api("GET", "/api/pool/results-grid")
            c("the grid: configurations × problems, one letter per cell", st == 200 and len(gr["rows"]) == 3 and len(gr["problems"]) == 5
              and all(len(r) == 5 for r in gr["rows"]) and set("".join(gr["rows"])) <= set("sutic-")
              and all(r[gr["problems"].index("rfail")] != "s" for r in gr["rows"]), gr)
            ids = [r["config_id"] for r in rk["rows"]]
            st, pa = api("GET", "/api/pool/results-pareto?time_source=cpu")
            pts = {p["config_id"]: p for p in pa.get("points", [])}
            c("reliability against time: a point per configuration, as the ranking says, with its options", st == 200 and set(pts) == set(ids)
              and all(pts[r["config_id"]]["reliability"] == r["reliability"] and abs(pts[r["config_id"]]["cum_time"] - r["cum_time"]) < 1e-9 for r in rk["rows"])
              and all(p["options"].get("preset") for p in pts.values()) and pa["not_finished"] == 0 and pa["problems"] == 5, pa)
            beaten = lambda p: any(q["reliability"] >= p["reliability"] and q["cum_time"] <= p["cum_time"]
                                   and (q["reliability"] > p["reliability"] or q["cum_time"] < p["cum_time"]) for q in pts.values())
            c("…on the front exactly those no other beats (and that solve something), the front first", all(p["front"] == (not beaten(p) and p["reliability"] > 0) for p in pts.values())
              and pa["front"] == sum(p["front"] for p in pts.values()) >= 1 and [p["front"] for p in pa["points"]] == sorted((p["front"] for p in pa["points"]), reverse=True),
              [(p["label"], p["reliability"], p["cum_time"], p["front"]) for p in pts.values()])
            st, pc = api("GET", "/api/pool/results-pareto?common=1&time_source=solve")
            c("…over the common problems, by another time source", st == 200 and pc["common"] and len(pc["points"]) == 3 and pc["time_source"] == "solve", pc)
            st, cp = api("GET", f"/api/pool/results-compare?a={ids[0]}&b={ids[1]}")
            s = cp["summary"]
            c("compare: the four counts cover every problem", st == 200 and s["both"] + s["a_only"] + s["b_only"] + s["neither"] == 5, cp)
            st, cell = api("GET", f"/api/pool/results-cell?config={ids[0]}&problem=ra")
            st2, lg = api("GET", f"/api/pool/log?attempt={cell.get('attempt', '')}")
            c("a cell's attempt, and its log", st == 200 and st2 == 200 and "Optimization status" in lg["logs"][0]["text"], (cell, st2))
            f = next(iter(pool.path("results.d").glob("*.csv")))
            with open(f, newline="") as fh:
                row = next(r for r in csv.DictReader(fh))
            newer = pool.path("results.d", "zz.1.csv")
            with open(newer, "w", newline="") as fh:
                w = csv.DictWriter(fh, fieldnames=list(row))
                w.writeheader()
                w.writerow({**row, "round": "29990101_000000", "attempt": row["solve"] + "@29990101_000000", "rewritten": "globalization_strategy;hessian_model"})
            st, rr = api("GET", "/api/pool/results-ranking")
            c("a solve whose strategies UNO rewrote is counted as such", st == 200 and [r["n_rewritten"] for r in rr["rows"] if r["config_id"] == row["config_id"]] == [1], rr["rows"])
            newer.unlink()
            saved, results_mod.LIMIT = results_mod.LIMIT, 2
            results_mod.Results.ranking.__defaults__ = (False, 2)
            st, few = api("GET", "/api/pool/results-ranking?time_source=wall")
            st2, gf = api("GET", "/api/pool/results-grid?time_source=wall")
            results_mod.LIMIT = saved
            results_mod.Results.ranking.__defaults__ = (False, saved)
            c("of very many configurations, the best and how many there are", st == st2 == 200 and len(few["rows"]) == 2 and few["configs"] == 3
              and len(gf["rows"]) == 2 and gf["n_configs"] == 3 and [x["config_id"] for x in gf["configs"]] == [x["config_id"] for x in few["rows"]], (few, gf))
            st, d = api("GET", "/api/pool/results-ranking?time_source=bogus")
            c("a bad time source is refused", st == 400, d)
            pool.add_request(make_problems(tmp / "probs2", ["rz"]), CFGS[:1], tags=["r2"])
            cli("run", pool.root, "--cores", 1, "--poll", 0.2, "--quiet")
            st, rk2 = api("GET", "/api/pool/results-ranking")
            first = next(r for r in rk2["rows"] if r["config_id"] == CFGS_ID(pool, 0))
            c("a new result moves the numbers (read from where the last look stopped)", st == 200 and first["n_done"] == 6, first)
            c("…and the other configurations are no longer complete (ranked after)", rk2["rows"][0]["config_id"] == first["config_id"]
              or not rk2["rows"][-1]["complete"], [(r["label"], r["n_done"], r["complete"]) for r in rk2["rows"]])
            st, pa2 = api("GET", "/api/pool/results-pareto")
            st2, pc2 = api("GET", "/api/pool/results-pareto?common=1")
            c("…so against time only the one that finished every problem has a point, or all three over the problems all finished",
              st == st2 == 200 and [p["config_id"] for p in pa2["points"]] == [first["config_id"]] and pa2["not_finished"] == 2
              and len(pc2["points"]) == 3 and pc2["problems"] == 5, (pa2, pc2["problems"]))
        finally:
            httpd.shutdown()
            httpd.server_close()
    return c


def CFGS_ID(pool, i):
    from tres.core.pool import config_id
    return config_id(CFGS[i][1])


if __name__ == "__main__":
    main_for(run)
