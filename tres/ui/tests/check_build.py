"""Checks of Build's server side: python -m tres.ui.tests.run --only build_api

The problem library and the configuration space (tres/ui/library.py), choosing problems, expanding
configuration specs; the helper's dry run (counts and an estimate), adding work from a Build spec,
saved selections, and new pools (in a folder of new pools; shared with the group in a setgid one).
Problem files are this checkout's (problems/HS_model); without them the parts that need files are
skipped.
"""
from __future__ import annotations

import json
import math
import os
import stat
import tempfile
import threading
import time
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
    activity_checks(c)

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
    c("the configuration space: 240 combinations, 180 run on 2.9.3, four presets and the options each sets", sp["combinations"] == 240
      and sp["runnable"] == 180 and sorted(sp["presets"]) == sorted(sp["preset_options"]) == ["filterslp", "filtersqp", "funnelsqp", "ipopt"]
      and sp["preset_options"]["filtersqp"]["TR_radius"] == "10", (sp["combinations"], sp["runnable"]))
    e = library.expand_configs("all", "2.9.3")
    c('"all": the 180 runnable, the 60 deferred left out', e["counts"]["configs"] == 180 and e["counts"]["deferred"] == 60, e["counts"])
    e = library.expand_configs({"matrix": {"hessian_model": ["exact"], "globalization_mechanism": ["LS"]},
                                "fixed": "linear_solver=MA57"}, "2.9.3")
    c("(older shape) a matrix narrowed, a fixed option in every configuration", e["counts"]["configs"] == 24
      and all(x.get("linear_solver") == "MA57" for x in e["configs"]), e["counts"])
    for bad, why in (({"matrix": {"hessian_model": ["nope"]}}, "unknown value"), ({"presets": ["ipopt"]}, "no presets"),
                     ({"matrix": None, "presets": ["ipopt"]}, "no presets"), ({"options": {}, "list": [{"preset": "ipopt"}]}, "no presets"),
                     ({"options": {"TR_radius": [1]}, "product": False}, "always combines"),
                     ({"matrix": None}, "at least one"), ({"fixed": "noequals"}, "key=value")):
        try:
            library.expand_configs(bad, "2.9.3")
            c(f"refused: {why}", False)
        except library.LibraryError as ex:
            c(f"refused: {why}", why in str(ex), str(ex))
    e = library.expand_configs({"matrix": None, "list": [{"hessian_model": "bogus"}]}, "2.9.3")
    c("an invalid option value is reported, not requested", not e["configs"] and e["errors"], e)
    options_checks(c)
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
            po = library.preset_options()
            two = {"options": {}, "list": [po["ipopt"], po["filtersqp"]]}       # two presets, rebuilt from their options
            st, d = api("POST", "/api/pool/add", {"dry_run": True, "problems": {"set": "problems/sets/hs_model_all.json", "names": ["hs071", "hs001"]},
                                                  "configs": two})
            if have_hs:
                c("dry run: 2 problems × 2 configurations (presets rebuilt from their options) = 4 new solves, with an estimate", st == 200 and d["solves"] == 4 and d["new"] == 4
                  and not d["missing"] and d["estimate"]["solve_seconds"] > 0 and "pool's mean" in d["estimate"]["from"], d)
                st, d1 = api("POST", "/api/pool/add", {"problems": {"set": "problems/sets/hs_model_all.json", "names": ["hs071", "hs001"]},
                                                       "configs": two, "tag": "b1", "via": "agent"})
                st2, d2 = api("POST", "/api/pool/add", {"dry_run": True, "problems": {"set": "problems/sets/hs_model_all.json", "names": ["hs071", "hs001"]},
                                                        "configs": two})
                c("add from a Build spec; the same dry run then finds it all pending", st == 200 and d1["new_attempts"] == 4
                  and st2 == 200 and d2["new"] == 0 and d2["already_pending"] == 4, (d1, d2))
                st, d3 = api("POST", "/api/pool/add", {"dry_run": True, "problems": {"set": "problems/sets/hs_model_all.json", "names": ["hs071"]},
                                                       "configs": {"options": {}, "list": [po["ipopt"]]}, "again": True})
                c("…and again: a new round", st == 200 and d3["new"] == 1, d3)
                c("…the estimate says how long on this machine (runners here)", d3["estimate"].get("minutes_here") is not None, d3["estimate"])
                worked = {"options": {**{k: "all" for k in library.ingredients()}, "hessian_model": ["exact", "LBFGS", "LSR1", "identity"],
                                      "TR_radius": {"range": [1, 100], "n": 3, "scale": "log"}}}
                st, d4 = api("POST", "/api/pool/add", {"dry_run": True, "problems": {"set": "problems/sets/hs_model_all.json", "names": ["hs071"]},
                                                       "configs": worked})
                tr = next((x for x in d4.get("inactive", []) if x["option"] == "TR_radius"), {})
                c("a dry run says which options UNO would ignore (TR_radius: 288, 192 duplicates) and counts", st == 200
                  and tr.get("configs") == 288 and tr.get("duplicates") == 192 and d4["config_counts"]["configs"] == 432
                  and d4["configs"] == 432, (st, tr, d4.get("config_counts")))
                st, d6 = api("POST", "/api/pool/add", {"dry_run": True, "problems": {"set": "problems/sets/hs_model_all.json", "names": ["hs071"]},
                                                       "configs": {"matrix": None, "presets": ["ipopt"]}})
                c("Build runs no presets: a request naming one is refused, saying how to rebuild it", st == 400
                  and "preset_options" in d6.get("error", ""), (st, d6))
                t0 = time.time()
                st, d5 = api("POST", "/api/pool/add", {"dry_run": True, "problems": {"set": "problems/sets/cute_all.json"}, "time_limit": 60,
                                                       "configs": {"options": {**{k: "all" for k in library.ingredients()},
                                                                               "TR_radius": {"range": [1, 100], "n": 100}}}})
                n5 = 727 * 240 * 100
                c("no limit on the number of solves: 17 million are counted from the rows, not made one by one", st == 200 and d5["quick"]
                  and d5["new"] == n5 and d5["configs"] == 24000 and time.time() - t0 < 5, (st, d5, time.time() - t0))
                c("…with their worst case: every solve killed 10 s after its limit, 127 at once on a node", d5["worst"]["ask"]
                  and abs(d5["worst"]["node_hours"] - math.ceil(n5 / 127) * 70 / 3600) < 0.011, d5["worst"])
                worst_checks(c, api, pool, po)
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
                hs = "problems/HS_model/hs071.nl"
                cute = next((p["path"] for p in library.problems("problems/sets/cute_uno_subset.json") if p["here"]), None)
                hs_set = "problems/sets/hs_model_all.json"
                one = pb._work_args({"problems": {"paths": [hs], "set": hs_set}, "configs": [{"linear_solver": "MA57"}]})
                c("exact paths all in the set given: its figure is used for the estimate", one["set"] == hs_set
                  and len(one["files"]) == 1, one["set"])
                if cute:
                    mixed = pb._work_args({"problems": {"paths": [hs, cute], "set": hs_set}, "configs": [{"linear_solver": "MA57"}]})
                    st, dm = api("POST", "/api/pool/add", {"dry_run": True, "problems": {"paths": [hs, cute], "set": hs_set},
                                                           "configs": [{"linear_solver": "MA57"}]})
                    c("problems from two sets in one request: both chosen, the set's figure not used (not all are in it)",
                      len(mixed["files"]) == 2 and mixed["set"] is None and st == 200 and dm["solves"] == 2 and not dm["missing"],
                      (mixed["set"], st, dm.get("solves"), dm.get("missing")))
            st, d = api("POST", "/api/pool/add", {"dry_run": True, "problems": {"paths": fx_probs[:1] + ["problems/HS_model/nope.nl"]},
                                                  "configs": "all"})
            c("dry run lists problem files missing here", st == 400 or (st == 200 and "nope" in d["missing"]), d)
            st, d = api("POST", "/api/pool/add", {"problems": {"set": "problems/sets/hs_model_all.json", "names": ["hs071"]},
                                                  "configs": {"matrix": None}, "tag": "x"})
            c("add refuses no configuration", st == 400, d)
            if have_hs:
                st, d = api("POST", "/api/pool/add", {"problems": {"set": "problems/sets/hs_model_all.json", "names": ["hs071"]},
                                                      "configs": [{"linear_solver": "MA27"}], "via": "page"})
                st2, rq = api("GET", "/api/pool/requests")
                import re as _re
                c("add without a tag: the work is tagged build-<date>-<time>", st == 200 and _re.fullmatch(r"build-\d{8}-\d{4}", d.get("tag", ""))
                  and any(d["tag"] in (r.get("tags") or []) for r in rq.get("requests", [])), (st, d.get("tag")))
                st, d = api("POST", "/api/pool/add", {"problems": {"set": "problems/sets/hs_model_all.json", "names": ["hs071"]},
                                                      "configs": [{"linear_solver": "MA27"}], "tag": "bad tag!", "via": "page"})
                c("…a tag given is still checked", st == 400 and "letters, digits" in d.get("error", ""), (st, d))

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


CANON = [("double", 1e-8, "1e-08"), ("double", "1e-3", "0.001"), ("double", 1e10, "10000000000"), ("double", "1E+16", "1e+16"),
         ("double", 0.0001, "0.0001"), ("double", "-0", "0"), ("double", "2.50", "2.5"), ("double", "inf", "inf"),
         ("integer", "7", "7"), ("integer", 2.5, "3"), ("integer", "-2.5", "-2"), ("boolean", True, "true")]
RANGES = [({"range": [1e-8, 1e-4], "n": 5, "scale": "log"}, "double", ["1e-08", "1e-07", "1e-06", "1e-05", "0.0001"]),
          ({"range": [0.1, 0.9], "n": 3, "scale": "linear"}, "double", ["0.1", "0.5", "0.9"]),
          ({"range": [1, 3], "n": 5}, "integer", ["1", "2", "3"]), ({"range": [5, 5], "n": 1}, "double", ["5"])]


def worst_checks(c, api, pool, po) -> None:
    """Work that could take over 100 node hours is added only once a person accepts the figure."""
    from tres.ui.pool_api import PoolApi
    here = PoolApi(pool.root)
    w = here._worst(255, {"time_limit": 20.0, "threads": 1})
    c("the worst case: 255 solves on 127 cores are three rounds of 30 s", w["node_hours"] == 0.03 and not w["ask"] and w["at_once"] == 127, w)
    c("…with 4 threads, 31 at once", here._worst(32, {"time_limit": 20.0, "threads": 4})["node_hours"] == 0.02)
    c("…exactly 100 node hours: no question; more: one", not here._worst(1, {"time_limit": 359_990.0, "threads": 1})["ask"]
      and here._worst(1, {"time_limit": 359_991.0, "threads": 1})["ask"])
    far = PoolApi(pool.root, pbs={"account": "a", "cores": 10, "node_hour_cap": 5, "node_hour_cap_total": 50})
    w = far._worst(11, {"time_limit": 1790.0, "threads": 1})
    c("…on a cluster: the cores of the pool's jobs, and the job limits", w["node_hours"] == 1.0 and w["caps"] == {"pool": 5, "all": 50}, w)

    long = {"problems": {"set": "problems/sets/hs_model_all.json", "names": ["hs071"]}, "configs": {"options": {}, "list": [po["ipopt"]]},
            "time_limit": 400_000, "tag": "long"}
    n = len(pool.request_files())
    st, d = api("POST", "/api/pool/add", {**long, "dry_run": True})
    w = d["worst"]
    st, d = api("POST", "/api/pool/add", {**long, "via": "page"})
    c("over 100 node hours: not added, and the answer says how many", st == 409 and d["worst"] == w and w["node_hours"] == 111.12
      and "111.12 node hours" in d["error"], (st, d))
    st2, d2 = api("POST", "/api/pool/add", {**long, "via": "agent", "accept_node_hours": 1e9})
    c("…the agent cannot accept for the user", st2 == 409 and "only the user" in d2["error"], (st2, d2))
    got = [api("POST", "/api/pool/add", {**long, "via": "page", "accept_node_hours": x})[0] for x in (111.11, True, "111.12", None)]
    c("…nor does accepting less, or something that is no number; nothing was added", got == [409] * 4 and len(pool.request_files()) == n, got)
    st, d = api("POST", "/api/pool/add", {**long, "via": "page", "accept_node_hours": w["node_hours"]})
    c("…a person who accepts the figure adds it", st == 200 and d["new_attempts"] == 1 and len(pool.request_files()) == n + 1, (st, d))
    st, d = api("POST", "/api/pool/add", {**long, "via": "agent"})
    c("…what is already waiting does not count again", st == 200 and d["new_attempts"] == 0, (st, d))


def options_checks(c: Checks) -> None:
    """Any UNO option in Build (plans/build_options.md): values, ranges, what is settable, the
    product, presets rebuilt from their options, the options UNO would ignore, constraints, the caps."""
    import time
    from tres.core.pool import config_id
    from tres.core.search_space import all_configs
    meta = {"double": {"kind": "double"}, "integer": {"kind": "integer"}, "boolean": {"kind": "boolean", "values": ["true", "false"]}}
    got = [library.canon_value("x", meta[k], v) for k, v, _ in CANON]
    c("values written one way (the page writes them the same)", got == [w for _, _, w in CANON], list(zip(got, CANON)))
    notes: list = []
    got = [library.range_points("x", meta[k], spec, notes) for spec, k, _ in RANGES]
    c("ranges: log and linear points, ends exact; integers rounded and deduplicated (said)", got == [w for _, _, w in RANGES]
      and any("distinct integers" in n for n in notes), (got, notes))
    ids = lambda cs: {config_id(x) for x in cs}
    dflt = library.expand_configs(library.defaults()["configs"], "2.9.3")
    c("the default (six ingredients, every value): 180, the same configurations (ids) as before", dflt["counts"]["configs"] == 180
      and ids(dflt["configs"]) == ids(library.expand_configs("all", "2.9.3")["configs"]) == ids(all_configs(include_deferred=False)))
    ings = {k: "all" for k in library.ingredients()}
    ings["hessian_model"] = ["exact", "LBFGS", "LSR1", "identity"]
    spec = {"options": {**ings, "TR_radius": {"range": [1, 100], "n": 3, "scale": "log"}}}
    e = library.expand_configs(spec, "2.9.3")
    tr = next((x for x in e["inactive"] if x["option"] == "TR_radius"), {})
    c("TR_radius over 1, 10, 100 with four Hessians: 432 configurations (144 deferred); UNO ignores TR_radius in 288 "
      "(a line search), 192 of them duplicates", e["counts"]["configs"] == 432 and e["counts"]["deferred"] == 144
      and tr.get("configs") == 288 and tr.get("duplicates") == 192 and tr.get("reason") == "not read" and tr.get("decision") == "keep",
      (e["counts"], tr))
    m = library.expand_configs({**spec, "inactive": {"TR_radius": "merge"}}, "2.9.3")
    legacy = ids(library.expand_configs({"matrix": {"hessian_model": ["exact", "LBFGS", "LSR1", "identity"]}}, "2.9.3")["configs"])
    ls = [x for x in m["configs"] if x.get("globalization_mechanism") == "LS"]
    c("…merged: 240, and the line-search ones are today's configurations (their ids)", m["counts"]["configs"] == 240
      and m["counts"]["merged"] == 192 and ls and ids(ls) <= legacy, m["counts"])
    for bad, why in (({"options": {"TR_radius": {"range": [0, 1], "n": 3, "scale": "log"}}}, "both ends > 0"),
                     ({"options": {"TR_radius": {"range": [1, 2], "n": 0}}}, "points"),
                     ({"options": {"TR_radius": {"range": [1, 2], "n": 101}}}, "points"),
                     ({"options": {"TR_radius": ["abc"]}}, "not a number"),
                     ({"options": {"logger": ["INFO"]}}, "not varied"), ({"options": {"time_limit": [5]}}, "not varied"),
                     ({"options": {"nope_option": [1]}}, "unknown UNO option"),
                     ({"options": {"hessian_model": ["nope"]}}, "unknown value"),
                     ({"options": {}, "matrix": "all"}, "not both")):
        try:
            library.expand_configs(bad, "2.9.3")
            c(f"refused: {why}", False)
        except library.LibraryError as ex:
            c(f"refused: {why}", why in str(ex), str(ex))
    specs = [{"options": {**ings, "hessian_model": ["exact", "LBFGS"], "TR_radius": {"range": [1, 100], "n": 3, "scale": "log"}}, "inactive": inactive,
              "list": [{"hessian_model": "exact"}, {"hessian_model": "exact"}], "include_deferred": dfr}
             for inactive in ({}, {"TR_radius": "merge"}) for dfr in (True, False)] + [{"options": {"globalization_mechanism": "all", "TR_radius": [-1, 1]}}]
    specs += [{"options": {"inertia_correction_strategy": "all", "hessian_model": "all", n: [1, 2, 3]}, "inactive": {n: "merge"}}
              for n in ("regularization_initial_value", "quasi_newton_memory_size") if n in library.space()["options"]]

    def ids_of(cs):
        return sorted({json.dumps(x, sort_keys=True) for x in cs})
    diff = [x for x in specs if ids_of(library.expand_configs(x, "2.9.3")["configs"]) != ids_of(library.stream_configs(x, "2.9.3"))]
    c("configurations made one by one (very large work) are those made all at once", not diff and len(specs) > 4, diff[:1])
    e = library.expand_configs({"options": {"globalization_mechanism": "all", "TR_radius": [-1]}}, "2.9.3")
    c("TR_radius = -1: refused with a trust region (UNO's rule), kept with a line search", len(e["configs"]) == 1
      and e["configs"][0]["globalization_mechanism"] == "LS" and any("TR_radius=-1" in x and "refused" in x for x in e["errors"]),
      (e["configs"], e["errors"]))
    e = library.expand_configs({"options": {"max_iterations": [-1]}}, "2.9.3")
    c("max_iterations = -1: refused (unsigned)", not e["configs"] and e["errors"], e["errors"])
    e = library.expand_configs({"options": {"TR_radius": [1, 10]}}, "2.9.3")
    c("TR_radius alone: two configurations; with no ingredients UNO picks its preset, so nothing counts as ignored",
      e["counts"]["configs"] == 2 and not e["inactive"], e)
    from tres.core.search_space import match_preset
    po = library.preset_options("2.9.3")
    one = library.expand_configs({"options": {k: [v] for k, v in po["filtersqp"].items()}}, "2.9.3")
    each = library.expand_configs({"options": {}, "list": [po[k] for k in sorted(po)]}, "2.9.3")
    c("a preset rebuilt from its options: one configuration as rows, each preset as a list item, named as the preset it is",
      one["counts"]["configs"] == 1 and match_preset(one["configs"][0]) == "filtersqp" and not one["errors"]
      and [match_preset(x) for x in each["configs"]] == sorted(po) and "barrier_function" not in po["ipopt"],
      (one["counts"], [match_preset(x) for x in each["configs"]]))
    t0 = time.time()
    e = library.expand_configs({"options": {**{k: "all" for k in library.ingredients()}, "TR_radius": {"range": [0.1, 100], "n": 8, "scale": "log"},
                                            "LS_backtracking_ratio": {"range": [0.2, 0.8], "n": 5}}}, "2.9.3")
    dt = time.time() - t0
    c("9,600 combinations (7,200 run), checked and analysed, in under 3 s", e["counts"]["asked"] == 9600
      and e["counts"]["configs"] == 7200 and dt < 3, (e["counts"], dt))
    from tres.core.pool import config_label
    from tres.core.search_space import validate_config
    six = all_configs(include_deferred=False)[0]
    c("labels: today's stay (six ingredients, a preset, a preset with options); six plus an option reads k=v, not an id",
      config_label(six).count(".") >= 3 and config_label({"preset": "ipopt"}) == "ipopt"
      and config_label({"preset": "ipopt", "linear_solver": "MA57"}) == "ipopt linear_solver=MA57"
      and config_label({**six, "TR_radius": "1"}) == f"{config_label(six)} TR_radius=1", config_label({**six, "TR_radius": "1"}))
    c("validation: a numeric option must be a number, an integer one whole", validate_config({"TR_radius": "abc"}, "2.9.3")
      and validate_config({"max_iterations": "2.5"}, "2.9.3") and not validate_config({"TR_radius": "1e-3", "max_iterations": "10"}, "2.9.3"))
    rows = library.space()["options"]
    off = {k for k, v in rows.items() if not v["settable"]}
    c("every option listed (140); not varied: output, the preset, free text, time_limit, single-valued, not in 2.9.3",
      len(rows) == 140 and {"logger", "preset", "option_file", "time_limit", "barrier_function", "filter_type"} <= off
      and rows["TR_radius"]["settable"] and rows["hessian_model"]["kind"] == "ingredient", sorted(off))


def activity_checks(c: Checks) -> None:
    """When UNO ignores an option (tres/core/activity.py): the evaluator, presets, constraints."""
    import subprocess
    import sys
    from tres.core import activity, build_option_catalog
    r = subprocess.run([sys.executable, "-c", "import tres.core.activity, sys; print('tres.core.uno_runner' in sys.modules)"],
                       cwd=REPO, capture_output=True, text=True)
    c("activity: importing it runs nothing of UNO's (no uno_runner)", r.stdout.strip() == "False", (r.stdout, r.stderr[-200:]))
    c("activity: one evaluator, shared with the catalogue's builder", build_option_catalog.evaluate is activity.evaluate)
    A = activity.Activity()
    c("activity: TR_radius is not read under ipopt (line search), is read with a trust region, depends on the problem "
      "with no ingredients (UNO picks ipopt or filtersqp)",
      A.status("TR_radius", {"preset": "ipopt"}) == (False, "not read")
      and A.status("TR_radius", {"globalization_mechanism": "TR"}) == (True, None) and A.status("TR_radius", {}) == (None, None))
    c("activity: the three options whose own value decides their effect",
      sorted(o for o in A.options if A.self_ref(o)) == ["filter_ubd_raise_factor", "linear_system_scaling_delayed_pivots_threshold",
                                                        "roundoff_feasibility_factor"])
    by = {x.id: x for x in A.constraints}
    c("activity: constraints read as comparisons; prose ones listed unchecked", by["c_tr_radius_pos"].chains == [("TR_radius", ">", 0.0)]
      and by["c_ls_ratio"].chains == [(0.0, "<", "LS_backtracking_ratio"), ("LS_backtracking_ratio", "<", 1.0)]
      and "c_ir_steps" in A.unchecked and "max_iterations" in {o for o, _, _ in by["c_unsigned"].chains}, A.unchecked)
    c("activity: TR_radius = -1 breaks UNO's rule with a trust region; with a line search the rule does not apply",
      A.check(by["c_tr_radius_pos"], {"globalization_mechanism": "TR", "TR_radius": "-1"}) == (False, True)
      and A.check(by["c_tr_radius_pos"], {"globalization_mechanism": "LS", "TR_radius": "-1"})[1] is False)


if __name__ == "__main__":
    main_for(run)
