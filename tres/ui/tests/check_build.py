"""Checks of Build's server side: python -m tres.ui.tests.run --only build_api

The problem library and the configuration space (tres/ui/library.py), choosing problems, expanding
configuration specs; the helper's dry run (counts and an estimate), adding work from a Build spec,
saved selections, and new pools (in a folder of new pools; shared with the group in a setgid one).
Problem files are this checkout's (problems/HS_model); without them the parts that need files are
skipped.
"""
from __future__ import annotations

import os
import stat
import tempfile
import threading
from pathlib import Path

from tres.core.tests.fixtures import make_fixture_pool
from tres.ui import library, serve
from tres.ui.tests.check_mission import call
from tres.ui.tests.common import Checks, free_port, main_for

REPO = Path(__file__).resolve().parents[3]
HS = REPO / "problems" / "HS_model"


def run(ctx) -> Checks:
    c = Checks("build_api")
    have_hs = (HS / "hs071.nl").is_file()

    # ---- the library ----
    sets = {s["name"]: s for s in library.problem_sets()}
    c("problem sets: hs_model_all, cute_uno_subset, cute_all", {"hs_model_all", "cute_uno_subset", "cute_all"} <= set(sets), sorted(sets))
    hs = library.problems("problems/sets/hs_model_all.json")
    h71 = next((p for p in hs if p["name"] == "hs071"), {})
    c("a set's problems, with sizes and what CUTE says", len(hs) == 121 and h71.get("n") == 4 and h71.get("m") == 2
      and h71.get("path") == "problems/HS_model/hs071.nl", h71)
    for bad in ("../../etc/passwd", "problems/sets/../../x.json", "problems/HS_model/hs071.nl"):
        try:
            library.problems(bad)
            c(f"a set must be one of problems/sets/*.json ({bad})", False)
        except library.LibraryError:
            c(f"a set must be one of problems/sets/*.json ({bad})", True)
    sp = library.space()
    c("the configuration space: 240 combinations, 180 run on 2.9.3, four presets", sp["combinations"] == 240
      and sp["runnable"] == 180 and sorted(sp["presets"]) == ["filterslp", "filtersqp", "funnelsqp", "ipopt"], (sp["combinations"], sp["runnable"]))
    e = library.expand_configs("all", "2.9.3")
    c('"all": the 180 runnable, the 60 deferred left out', e["counts"]["configs"] == 180 and e["counts"]["deferred"] == 60, e["counts"])
    e = library.expand_configs({"matrix": {"hessian_model": ["exact"], "globalization_mechanism": ["LS"]}, "presets": ["ipopt"],
                                "fixed": "linear_solver=MA57"}, "2.9.3")
    c("a matrix narrowed, a preset, a fixed option in every configuration", e["counts"]["configs"] == 25
      and all(x.get("linear_solver") == "MA57" for x in e["configs"]) and {"preset": "ipopt", "linear_solver": "MA57"} in e["configs"], e["counts"])
    for bad, why in (({"matrix": {"hessian_model": ["nope"]}}, "unknown value"), ({"presets": ["nope"]}, "unknown preset"),
                     ({"matrix": None}, "at least one"), ({"fixed": "noequals"}, "key=value")):
        try:
            library.expand_configs(bad, "2.9.3")
            c(f"refused: {why}", False)
        except library.LibraryError as ex:
            c(f"refused: {why}", why in str(ex), str(ex))
    e = library.expand_configs({"matrix": None, "list": [{"preset": "ipopt", "hessian_model": "bogus"}]}, "2.9.3")
    c("an invalid option value is reported, not requested", not e["configs"] and e["errors"], e)
    chosen = library.choose({"set": "problems/sets/hs_model_all.json", "names": ["hs071", "hs001"]})
    c("choose by names", sorted(p.name for p in chosen) == ["hs001.nl", "hs071.nl"])
    c("choose by filters", all(library.problems("problems/sets/hs_model_all.json")[0] for _ in [0])
      and len(library.choose({"set": "problems/sets/hs_model_all.json", "filters": {"constrained": False}})) < 121)
    for bad in ({"paths": ["../../etc/passwd"]}, {"paths": ["problems/x.txt"]}, {"set": "problems/sets/hs_model_all.json", "names": ["nope"]}):
        try:
            library.choose(bad)
            c(f"choose refuses {bad}", False)
        except library.LibraryError:
            c(f"choose refuses {bad}", True)

    # ---- the helper: dry run, add, selections, new pools ----
    with tempfile.TemporaryDirectory(prefix="tres-build-") as tmp:
        tmp = Path(tmp)
        pool = make_fixture_pool(tmp / "fx")
        newdir = tmp / "new-pools"
        newdir.mkdir()
        port = free_port()
        cfg = serve.Config(token="tok-b", port=port, uno=serve.UnoRepo(None, None), llm=serve.ModelApi(None, None),
                           quiet=True, llm_disabled=True, pool=str(pool.root), pool_roots=[], new_pools_dir=str(newdir))
        httpd = serve.make_server(cfg)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        import http.client
        conn = lambda: http.client.HTTPConnection("127.0.0.1", port, timeout=30)
        api = lambda m, p, b=None: call(conn, f"127.0.0.1:{port}", "tok-b", m, p, b)
        try:
            st, d = api("GET", "/api/library/space")
            c("GET /api/library/space, with the defaults", st == 200 and d["runnable"] == 180 and d["defaults"]["problems"]["set"], st)
            st, d = api("GET", "/api/library/problems?set=problems/sets/hs_model_all.json")
            c("GET /api/library/problems", st == 200 and len(d["problems"]) == 121)
            st, d = api("GET", "/api/library/problems?set=../x.json")
            c("…refuses a bad set", st == 400, d)
            fx_probs = sorted(str(p) for p in (tmp / "fx" / "probs").glob("*.nl"))
            st, d = api("POST", "/api/pool/add", {"dry_run": True, "problems": {"set": "problems/sets/hs_model_all.json", "names": ["hs071", "hs001"]},
                                                  "configs": {"matrix": None, "presets": ["ipopt", "filtersqp"]}})
            if have_hs:
                c("dry run: 2 problems × 2 presets = 4 new solves, with an estimate", st == 200 and d["solves"] == 4 and d["new"] == 4
                  and not d["missing"] and d["estimate"]["solve_seconds"] > 0 and "pool's mean" in d["estimate"]["from"], d)
                st, d1 = api("POST", "/api/pool/add", {"problems": {"set": "problems/sets/hs_model_all.json", "names": ["hs071", "hs001"]},
                                                       "configs": {"matrix": None, "presets": ["ipopt", "filtersqp"]}, "tag": "b1", "via": "agent"})
                st2, d2 = api("POST", "/api/pool/add", {"dry_run": True, "problems": {"set": "problems/sets/hs_model_all.json", "names": ["hs071", "hs001"]},
                                                        "configs": {"matrix": None, "presets": ["ipopt", "filtersqp"]}})
                c("add from a Build spec; the same dry run then finds it all pending", st == 200 and d1["new_attempts"] == 4
                  and st2 == 200 and d2["new"] == 0 and d2["already_pending"] == 4, (d1, d2))
                st, d3 = api("POST", "/api/pool/add", {"dry_run": True, "problems": {"set": "problems/sets/hs_model_all.json", "names": ["hs071"]},
                                                       "configs": {"matrix": None, "presets": ["ipopt"]}, "again": True})
                c("…and again: a new round", st == 200 and d3["new"] == 1, d3)
                c("…the estimate says how long on this machine (runners here)", d3["estimate"].get("minutes_here") is not None, d3["estimate"])
                st, _ = api("POST", "/api/pool/priority", {"op": "park", "selector": {"tags": ["b1"]}, "via": "page"})
                st2, ov = api("GET", "/api/pool/overview")
                st3, ps = api("GET", "/api/pools")
                mine = next((x for x in ps["pools"] if x["path"] == str(pool.root)), {})
                c("parked attempts counted: the status and the pool list (live, not a runner's last snapshot)", st == st2 == st3 == 200
                  and ov["status"]["parked"] == 4 and ov["status"]["pending"] + 4 + ov["status"]["done"] == ov["status"]["attempts"] and mine.get("parked") == 4
                  and mine.get("pending") == ov["status"]["pending"] and mine.get("shared") is False, (ov["status"].get("parked"), mine))
                from tres.ui.pool_api import PoolApi
                pb = PoolApi(str(pool.root), {"account": "x", "queue": "debug"})
                pb.work()
                est = pb._estimate(10, "problems/sets/hs_model_all.json", 10.0)
                c("…on a PBS machine the estimate gives no minutes on its login node (jobs only)", "minutes_here" not in est
                  and est["solve_seconds"] > 0, est)
            st, d = api("POST", "/api/pool/add", {"dry_run": True, "problems": {"paths": fx_probs[:1] + ["problems/HS_model/nope.nl"]},
                                                  "configs": "all"})
            c("dry run lists problem files missing here", st == 400 or (st == 200 and "nope" in d["missing"]), d)
            st, d = api("POST", "/api/pool/add", {"problems": {"set": "problems/sets/hs_model_all.json", "names": ["hs071"]},
                                                  "configs": {"matrix": None}, "tag": "x"})
            c("add refuses no configuration", st == 400, d)

            # saved selections
            spec = {"problems": {"set": "problems/sets/hs_model_all.json", "paths": None}, "configs": {"matrix": "all"},
                    "settings": {"time_limit": 5, "tag": "saved"}}
            st, d = api("POST", "/api/selections", {"name": "mine", "spec": spec})
            st2, l = api("GET", "/api/selections")
            st3, one = api("GET", "/api/selections?name=mine")
            f = Path(os.environ["TRES_SELECTIONS_DIR"]) / "mine.json"
            c("a selection saved, listed and read back (mode 600, in the selections folder)", st == st2 == st3 == 200
              and [x["name"] for x in l["selections"]] == ["mine"] and one["spec"] == spec and stat.S_IMODE(f.stat().st_mode) == 0o600,
              (st, l, one))
            st, d = api("POST", "/api/selections", {"name": "../x", "spec": spec})
            c("…a bad name is refused", st == 400)
            st, d = api("POST", "/api/selections/delete", {"name": "mine"})
            st2, l = api("GET", "/api/selections")
            c("…and deleted", st == 200 and not l["selections"])

            # new pools
            st, d = api("POST", "/api/pools", {"name": "fresh"})
            st2, ps = api("GET", "/api/pools")
            c("a new pool, in the folder of new pools, listed", st == 200 and (newdir / "fresh" / "pool.json").is_file()
              and d["key"] in [x["key"] for x in ps["pools"]] and d["machine"] == "local", (st, d))
            st, d = api("POST", "/api/pools", {"name": "fresh"})
            c("…a name already there is refused", st == 409, d)
            st, d = api("POST", "/api/pools", {"name": "../out"})
            c("…and a bad name", st == 400, d)
            os.chmod(newdir, 0o2770)
            st, d = api("POST", "/api/pools", {"name": "shared"})
            c("in a setgid folder (a project directory) a new pool is shared with the group", st == 200 and d["shared"]
              and stat.S_IMODE((newdir / "shared" / "pool.json").stat().st_mode) == 0o660, d)
        finally:
            httpd.shutdown()
            httpd.server_close()
        cfg2 = serve.Config(token="t", port=free_port(), uno=serve.UnoRepo(None, None), llm=serve.ModelApi(None, None),
                            quiet=True, llm_disabled=True, pool_roots=[])
        from tres.ui.pool_api import ApiFail
        try:
            cfg2.pools.create({"name": "x"})
            c("a helper with no folder for new pools refuses to make one", False)
        except ApiFail as ex:
            c("a helper with no folder for new pools refuses to make one", ex.status == 409, str(ex))
    return c


if __name__ == "__main__":
    main_for(run)
