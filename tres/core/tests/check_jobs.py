"""Checks of PBS jobs for a pool (tres/core/jobs.py): python -m tres.ui.tests.run --only jobs

Against the fake PBS (tres/core/tests/fake_pbs.py: qsub, qstat, qdel, with walltimes scaled
down): limits as versions (people only), the PBS account required, slots under concurrent
submitters, the node-hour caps, slots closed with their node hours when jobs end, a chain of jobs
working through a pool (each runner submits its successor waiting for it; the last one, finding
nothing left, deletes its queued successor), a requeued job not chaining twice, stop now and drain
(each deleting the queued successor). Jobs run the real scripts/lcrc/pool_job.pbs with the fake
UNO. HOME is a temporary folder (the cross-pool lock lives in ~/.tres).
"""
from __future__ import annotations

import json
import os
import tempfile
import threading
import time
from pathlib import Path

from tres.core.jobs import Jobs, qstat_fields
from tres.core.pool import Pool, PoolError, read_events
from tres.core.priority import Priority, op_pause
from tres.core.tests import fake_pbs
from tres.core.tests.check_pool import CFGS, fake_bin, make_problems, wait_for
from tres.ui.tests.common import Checks, main_for

SCALE = 0.01                  # one walltime second = 0.01 s here: 00:10:00 lasts 6 s


def events(pool, name):
    return [e for e in read_events(pool) if e["event"] == name]


def run(ctx) -> Checks:
    c = Checks("jobs")
    with tempfile.TemporaryDirectory(prefix="tres-jobs-") as tmp:
        tmp = Path(tmp)
        env = fake_pbs.install(tmp / "pbs")
        saved = {k: os.environ.get(k) for k in [*env, "FAKE_PBS_SCALE", "HOME", "FAKE_UNO_SLEEP", "FAKE_PBS_MAX_RUN",
                                                "FAKE_PBS_KILL_DELAY"]}
        os.environ.update(env)
        os.environ.update(FAKE_PBS_SCALE=str(SCALE), HOME=str(tmp / "home"), FAKE_PBS_MAX_RUN="6",
                          FAKE_PBS_KILL_DELAY="5")          # real seconds: time for the runner to leave cleanly
        (tmp / "home").mkdir()
        stop = threading.Event()
        from tres.ui import serve, settings
        from tres.ui.pool_api import machine_label
        real = settings.local_settings
        try:
            settings.local_settings = lambda: {}                 # a collaborator: no settings of their own
            got = serve.pbs_settings()
            os.environ["TRES_QSUB"] = str(tmp / "no-such-qsub")
            none = serve.pbs_settings()
            names = [machine_label(got), machine_label(none)]
            settings.local_settings = lambda: {"machine_label": "My cluster"}
            names.append(machine_label(got))
        finally:
            settings.local_settings = real
            os.environ["TRES_QSUB"] = env["TRES_QSUB"]
        c("a helper with no pbs settings where qsub runs is a PBS machine (no runners on a login node); else not",
          got == {"detected": env["TRES_QSUB"]} and none is None, (got, none))
        c("the page names a PBS machine after the cluster, not the login node; machine_label in the settings decides",
          names == ["Improv", "workstation", "My cluster"], names)

        def ticker():                                   # the fake scheduler's clock
            while not stop.is_set():
                try:
                    fake_pbs.tick(tmp / "pbs")
                except Exception:
                    pass
                time.sleep(0.1)
        threading.Thread(target=ticker, daemon=True).start()
        try:
            checks(c, tmp)
            api_checks(c, tmp)
        finally:
            stop.set()
            for j in fake_pbs.jobs_of(tmp / "pbs").values():     # nothing left running
                if j.get("state") in ("R", "E") and j.get("pid"):
                    try:
                        os.killpg(j["pid"], 9)
                    except OSError:
                        pass
            for k, v in saved.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v
    return c


def make_pool(tmp: Path, name: str, problems: int = 0) -> Pool:
    pool = Pool.init(tmp / name, uno_bin=fake_bin(tmp / f"bin-{name}"), seed=7)
    if problems:
        pool.add_request(make_problems(tmp / f"probs-{name}", [f"{name}{i}" for i in range(problems)]), CFGS, tags=["j"])
    return pool


def limits(jobs: Jobs, **kw) -> dict:
    base = {"account": "acct", "queue": "debug", "select": "1:ncpus=4", "cores": 2, "walltime": "00:10:00",
            "max_jobs": 2, "node_hour_cap": 5.0, "total_cap": 50.0}
    return jobs.limits.set({**base, **kw}, via="page", change="for the check")


def checks(c: Checks, tmp: Path) -> None:
    # ---- limits ----
    empty = make_pool(tmp, "empty")
    j0 = Jobs(empty, defaults={"account": "acct"})
    c("limits start from the machine's defaults (version 0)", j0.limits.current()["version"] == 0
      and j0.limits.current()["account"] == "acct" and j0.limits.current()["max_jobs"] == 4)
    try:
        j0.limits.set({"max_jobs": 3}, via="agent")
        c("the agent cannot change the limits", False)
    except PoolError as e:
        c("the agent cannot change the limits", "people only" in str(e), str(e))
    for bad in ({"max_jobs": 99}, {"walltime": "100:00:00"}, {"nope": 1}, {"select": "rm -rf"}):
        try:
            j0.limits.set(bad, via="page")
            c(f"refused: {bad}", False)
        except PoolError:
            c(f"refused: {bad}", True)
    v = limits(j0)
    c("a person's change is a new version, with who and how", v["version"] == 1 and v["by"]["via"] == "page"
      and j0.limits.history()[-1]["via"] == "page")
    noacct = make_pool(tmp, "noacct")
    try:
        Jobs(noacct).submit(via="page")
        c("no PBS account: no submission", False)
    except PoolError as e:
        c("no PBS account: no submission", "account" in str(e), str(e))

    # ---- slots under concurrent submitters; caps ----
    out, errs = [], []
    os.environ["FAKE_PBS_MAX_RUN"] = "0"              # the jobs stay queued: their slots stay taken

    def sub():
        try:
            out.append(Jobs(empty).submit(via="page"))
        except PoolError as e:
            errs.append(str(e))
    ts = [threading.Thread(target=sub) for _ in range(4)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    slots = Jobs(empty).slots()
    c("four submitters at once, at most 2 jobs: two submitted, two refused", len(out) == 2 and len(errs) == 2
      and sorted(s["slot"] for s in slots) == ["slot-1", "slot-2"] and all(s.get("job") for s in slots), (out, errs))
    st = qstat_fields(fake_pbs_qstat(out[0]["job"]))
    c("the job as PBS has it: account, queue, walltime, the pool's runner", st.get("Account_Name") == "acct"
      and st.get("queue") == "debug" and st.get("Resource_List.walltime") == "00:10:00", st)
    c("…and the pool's events say who submitted it", len(events(empty, "job-submitted")) == 2
      and all(e["via"] == "page" for e in events(empty, "job-submitted")))
    for x in out:
        import subprocess
        subprocess.run([os.environ["TRES_QDEL"], x["job"]], capture_output=True)
    os.environ["FAKE_PBS_MAX_RUN"] = "6"
    ok = wait_for(lambda: not Jobs(empty).refresh(), 30, 0.3)
    ended = Jobs(empty).ended()
    c("jobs that end close their slots, with their node hours (qstat -x; none: never started)", ok and len(ended) == 2
      and all(e["from"].startswith("qstat -x") and e["node_hours"] == 0 for e in ended), ended)
    limits(j0, node_hour_cap=0.05)
    try:
        Jobs(empty).submit(via="page")
        c("the pool's node-hour cap refuses a job that would pass it", False)
    except PoolError as e:
        c("the pool's node-hour cap refuses a job that would pass it", "node-hour cap" in str(e), str(e))
    limits(j0, node_hour_cap=5.0, total_cap=0.1)
    try:
        Jobs(empty).submit(via="page")
        c("the total cap across pools too", False)
    except PoolError as e:
        c("the total cap across pools too", "total node-hour cap" in str(e), str(e))

    # ---- a chain working through a pool ----
    os.environ["FAKE_UNO_SLEEP"] = "0.25"
    chain = make_pool(tmp, "chain", problems=6)                     # 18 solves of 1 to 3 s, 2 at a time
    jc = Jobs(chain)
    limits(jc, chain=True, max_jobs=1, node_hour_cap=20.0)
    first = jc.submit(via="page")
    done = wait_for(lambda: len(chain.work().done) == 18 and not Jobs(chain).refresh(), 120, 0.5)
    subs = events(chain, "job-submitted")
    c("a chain of jobs did all the work: each runner queued its successor", done and len(subs) >= 3
      and subs[0]["via"] == "page" and all(e["via"] == "chain" for e in subs[1:]), (len(chain.work().done), [e.get("via") for e in subs]))
    c("…each successor waited for its predecessor (afterany)", all(e.get("after") for e in subs[1:]), subs[1:])
    c("…the last runner, finding nothing left, deleted its queued successor", len(events(chain, "job-successor-cancelled")) == 1,
      events(chain, "job-successor-cancelled"))
    c("…and the ended jobs hold their node hours", len(jc.ended()) == len(subs) and sum(e["node_hours"] for e in jc.ended()) > 0,
      [(e["job"], e["node_hours"], e["from"]) for e in jc.ended()])
    c("a requeued job (same id) does not chain twice", jc.chain(first["job"], work_left=True) is None)
    outs = sorted(f.name for f in chain.path("log.d").glob("tres-chain-1.o*"))
    c("each job writes its own output file in the pool (<name>.o<number>), not one per slot", len(outs) >= len(subs) - 1, outs)
    fj = fake_pbs.jobs_of(tmp / "pbs")
    c("no email from the jobs (-m n), private pool: the default umask", all(fj[e["job"].split(".")[0]].get("mail") == "n" for e in subs)
      and all(fj[e["job"].split(".")[0]].get("umask") == 0o022 for e in subs), [(e["job"], fj[e["job"].split(".")[0]].get("umask")) for e in subs])
    c("ended jobs say so", all(e.get("state") == "ended" for e in jc.ended()))

    # ---- stop now; drain ----
    os.environ["FAKE_UNO_SLEEP"] = "0.5"
    for how in ("now", "drain"):
        p = make_pool(tmp, f"stop{how}", problems=4)
        jp = Jobs(p)
        limits(jp, chain=True, max_jobs=1, walltime="00:30:00")
        j = jp.submit(via="page")["job"]
        has_next = wait_for(lambda: any(isinstance(s.get("next"), dict) for s in Jobs(p).slots()), 30, 0.2)
        nxt = next(s["next"]["job"] for s in Jobs(p).slots() if isinstance(s.get("next"), dict)) if has_next else None
        r = jp.stop(j, how, via="page")
        gone = wait_for(lambda: not Jobs(p).refresh(), 60, 0.3)
        states = {k: v["state"] for k, v in fake_pbs.jobs_of(tmp / "pbs").items()}
        c(f"stop {how}: the queued successor is deleted, the job ends, its slot closes", has_next and gone
          and states.get(nxt.split(".")[0]) == "F" and not fake_pbs.jobs_of(tmp / "pbs")[nxt.split(".")[0]].get("start"),
          (r, has_next, gone, nxt, states))
        exited = [e for e in events(p, "exited")]
        if how == "drain":
            c("drain: the runner finished its solves and left (drain)", (p.path("drain.d", j.split(".")[0])).is_file()
              and any(e.get("reason") == "drain" for e in exited), exited)
        else:
            c("now: PBS stopped the runner (SIGTERM)", any(e.get("reason") == "sigterm" for e in exited), exited)
    # a shared pool (a setgid folder): its jobs' output is group-writable too
    os.environ["FAKE_PBS_MAX_RUN"] = "0"
    proj = tmp / "project"
    proj.mkdir()
    os.chmod(proj, 0o2770)
    sp = Pool.init(proj / "shared", uno_bin=fake_bin(tmp / "bin-shared"), seed=8)
    jsp = Jobs(sp)
    limits(jsp, max_jobs=1)
    sj = jsp.submit(via="page")["job"]
    c("a shared pool's jobs are submitted with umask 007 (output 660)", fake_pbs.jobs_of(tmp / "pbs")[sj.split(".")[0]].get("umask") == 0o007)
    jsp.stop(sj, "now", via="page")
    os.environ["FAKE_PBS_MAX_RUN"] = "6"
    # a paused pool: the runner does not chain
    p = make_pool(tmp, "paused", problems=2)
    Priority(p).apply(op_pause, via="check", change="pause")
    jp = Jobs(p)
    limits(jp, chain=True, max_jobs=1)
    jp.submit(via="page")
    ok = wait_for(lambda: events(p, "job-chain-skipped"), 30, 0.2)
    c("a paused pool: its runner does not chain, and says why", ok and "paused" in events(p, "job-chain-skipped")[0]["reason"],
      events(p, "job-chain-skipped"))
    # only work held in Stage: no chain (it would loop, each job leaving at once), and the runner says why it left
    from tres.core import board
    p = make_pool(tmp, "staged", problems=2)
    board.move(p, p.work(), list(p.work().solves), to="stage", via="check")
    jp = Jobs(p)
    limits(jp, chain=True, max_jobs=1)
    jp.submit(via="page")
    ok = wait_for(lambda: events(p, "exited"), 30, 0.2)
    skipped = events(p, "job-chain-skipped")
    c("only work in Stage: the runner does not chain (no work left), and leaves saying so", ok
      and skipped and skipped[0]["reason"] == "no work left" and "in Stage" in events(p, "exited")[0].get("reason", "")
      and not p.work().done, (skipped, events(p, "exited")))


def api_checks(c: Checks, tmp: Path) -> None:
    """The helper's endpoints: jobs on a machine with PBS settings, runners on one without."""
    import http.client
    import threading as _t
    from tres.ui import serve
    from tres.ui.tests.check_mission import call
    from tres.ui.tests.common import free_port

    def helper(pool, pbs):
        port = free_port()
        cfg = serve.Config(token="tj", port=port, uno=serve.UnoRepo(None, None), llm=serve.ModelApi(None, None), quiet=True,
                           llm_disabled=True, pool=str(pool.root), pool_roots=[], pbs=pbs)
        httpd = serve.make_server(cfg)
        _t.Thread(target=httpd.serve_forever, daemon=True).start()
        conn = lambda: http.client.HTTPConnection("127.0.0.1", port, timeout=60)
        return (lambda m, path, b=None: call(conn, f"127.0.0.1:{port}", "tj", m, path, b)), httpd

    pbs = {"account": "acct", "queue": "debug", "select": "1:ncpus=4", "cores": 2, "walltime": "00:10:00", "max_jobs": 2,
           "node_hour_cap": 5, "node_hour_cap_total": 50}
    pool = make_pool(tmp, "api", problems=2)
    api, httpd = helper(pool, pbs)
    os.environ["FAKE_PBS_MAX_RUN"] = "0"
    try:
        st, d = api("GET", "/api/pool/jobs")
        c("GET jobs on a PBS machine: the limits from its settings (version 0)", st == 200 and d["pbs"] and not d["runners_here"]
          and d["limits"]["account"] == "acct" and d["limits"]["version"] == 0 and d["limits"]["total_cap"] == 50, d)
        st, d = api("POST", "/api/pool/jobs-limits", {"changes": {"max_jobs": 1}, "via": "agent"})
        c("the agent's change of the limits: 403", st == 403, d)
        st, d = api("POST", "/api/pool/jobs-limits", {"changes": {"chain": False, "max_jobs": 1}, "via": "page"})
        c("a person's: a new version", st == 200 and d["limits"]["version"] == 1 and d["limits"]["max_jobs"] == 1, d)
        st, d = api("POST", "/api/pool/jobs-submit", {"count": 1, "via": "agent"})
        st2, j = api("GET", "/api/pool/jobs")
        c("submit (the agent may, within the limits): the job, queued, in the list", st == 200 and len(d["submitted"]) == 1
          and d["submitted"][0]["via"] == "agent" and j["live"] and j["live"][0]["pbs_state"] == "Q", (d, j))
        st, d2 = api("POST", "/api/pool/jobs-submit", {"count": 1, "via": "page"})
        c("…a second one is refused (at most 1 at once now)", st == 409 and "at most 1" in d2["error"], d2)
        st, d3 = api("POST", "/api/pool/jobs-stop", {"job": d["submitted"][0]["job"], "how": "now", "via": "page"})
        ok = wait_for(lambda: not api("GET", "/api/pool/jobs")[1]["live"], 20, 0.3)
        c("stop now: deleted, and its slot closes", st == 200 and ok, d3)
        api("POST", "/api/pool/jobs-limits", {"changes": {"max_jobs": 2}, "via": "page"})
        st, d4 = api("POST", "/api/pool/jobs-submit", {"count": 3, "via": "agent"})
        c("three asked, two allowed at once: two submitted, the third refused (the two stand), with the node hours",
          st == 200 and len(d4["submitted"]) == 2 and len(d4["refused"]) == 1 and "at most 2" in d4["refused"][0]
          and d4["usage"]["live_node_hours"] > 0 and d4["node_hour_cap"] is not None and d4["walltime"], d4)
        for x in d4.get("submitted", []):
            api("POST", "/api/pool/jobs-stop", {"job": x["job"], "how": "now", "via": "page"})
        ok = wait_for(lambda: not api("GET", "/api/pool/jobs")[1]["live"], 20, 0.3)
        c("…and both stopped", ok)
        st, d = api("POST", "/api/pool/runner-start", {"cores": 1})
        c("no runner on a PBS machine (its login node): 409", st == 409 and "PBS jobs" in d["error"], d)
    finally:
        os.environ["FAKE_PBS_MAX_RUN"] = "6"
        httpd.shutdown()
        httpd.server_close()

    os.environ["FAKE_UNO_SLEEP"] = "0.5"
    here = make_pool(tmp, "here", problems=4)
    api, httpd = helper(here, None)
    try:
        st, d = api("GET", "/api/pool/jobs")
        c("GET jobs without PBS settings: runners here", st == 200 and not d["pbs"] and d["runners_here"], d)
        st, d = api("POST", "/api/pool/jobs-submit", {"count": 1})
        c("…and no submission", st == 409, d)
        st, r = api("POST", "/api/pool/runner-start", {"cores": 1, "via": "page"})
        ok = wait_for(lambda: any(x["runner"] == r.get("runner") and x["state"] == "running"
                                  for x in api("GET", "/api/pool/status")[1]["runners"]), 20, 0.2)
        c("start a runner here: it runs", st == 200 and ok, r)
        st, d = api("POST", "/api/pool/runner-stop", {"runner": r["runner"], "via": "page"})
        ok = wait_for(lambda: not any(x["runner"] == r["runner"] for x in api("GET", "/api/pool/status")[1]["runners"]), 30, 0.2)
        c("stop it (checked to be this pool's runner here): it exits and is gone from the runners", st == 200 and ok
          and any(e.get("reason") == "sigterm" for e in events(here, "exited")), d)
        st, r2 = api("POST", "/api/pool/runner-start", {"cores": 1, "via": "agent"})
        wait_for(lambda: any(x["runner"] == r2.get("runner") and x["state"] == "running"
                             for x in api("GET", "/api/pool/status")[1]["runners"]), 20, 0.2)
        st, d = api("POST", "/api/pool/runner-drain", {"runner": r2["runner"], "via": "agent"})
        ok = wait_for(lambda: not any(x["runner"] == r2["runner"] for x in api("GET", "/api/pool/status")[1]["runners"]), 30, 0.2)
        c("drain another: it finishes its solves and leaves (gone from the runners)", st == 200 and ok
          and any(e.get("reason") == "drain" for e in events(here, "exited")), d)
        st, d = api("POST", "/api/pool/runner-stop", {"runner": "nobody.pid1"})
        c("a runner that is not there: 404", st == 404, d)
        starts = events(here, "runner-start")
        c("who started them, and how, is in the pool's events", [e["via"] for e in starts] == ["page", "agent"], starts)
    finally:
        httpd.shutdown()
        httpd.server_close()


def fake_pbs_qstat(job: str) -> str:
    import subprocess
    return subprocess.run([os.environ["TRES_QSTAT"], "-f", job], capture_output=True, text=True).stdout


if __name__ == "__main__":
    main_for(run)
