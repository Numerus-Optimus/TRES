"""Command line of the solve pool: `python -m tres.core.pool <command> POOL ...`.

  init POOL --uno-bin PATH [--label L] [--seed N]
  uno POOL [--add PATH [--label L]]
  add POOL --problems SET.json|FILE.nl... (--all | --configs FILE.json) --tag NAME
      [--option K=V]... [--time-limit 20] [--threads 1] [--repeats 1] [--uno LABEL]
      [--include-deferred] [--again] [--dry-run]
  run POOL [--cores N] [--poll 5] [--idle-exit 0] [--pause-limit 900] [--max-solves N]
      [--pin none] [--claim-ahead 5] [--stale-after 600] [--claim-margin 600] [--quiet]
  status POOL [--json] | events POOL [--since TIME] | running POOL
  tail POOL SLOT|ATTEMPT|PROBLEM:CONFIG [-f] | log POOL ATTEMPT
  list POOL [selectors] [--limit 50]
  first POOL [selectors] [--name N] | park POOL [selectors] | unpark POOL [selectors|--all]
  edit POOL [--first JSON] [--park JSON] [--unpark JSON] [--pause] [--unpause] [--clear]
  pause POOL | unpause POOL | stop POOL | clear POOL | drain POOL --job JOBID
  stage POOL [selectors] | unstage POOL [selectors] | --all [--top]      (the Queue board's Stage)
  move POOL [selectors] --top|--bottom|--before SOLVE|--after SOLVE        (the Queue's manual order)
  rerun POOL [selectors] [--stage] [--top|--before SOLVE|--after SOLVE]   (finished solves, exactly)
  clear-runners POOL   (status files of runners that left before TRES took them out itself)
  trash POOL | restore DIR   (delete a pool: its folder moves to .trash beside it; bring it back)
  priority show|history|edit POOL
  order export POOL [--out FILE] | order import POOL FILE | order prune POOL [--keep 20]
  report POOL --name NAME [selectors] [--split] [--cutoff S] [--repeats min|median|first]
      [--round latest|first|all|STAMP] [--as-of STAMP] [--time-source solve|cpu|wall] [--publish]
  export-work POOL OUT.tar.gz | import-work POOL BUNDLE [--order all|plan|keep] [--check]
  import POOL RUN_DIR

Selectors: --solves ID.. --tags T.. --names P.. --problem-set SET.json --min-vars N --max-vars N
  --min-cons N --max-cons N --configs ID.. --labels L.. --preset P.. --where K=V.. --threads N
  --time-limit-is S --uno-is LABEL.
"""
from __future__ import annotations

import argparse
import csv
import itertools
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from .pool import LogArchive, Pool, PoolError, clear_exited, read_events, read_statuses, shown, write_atomic
from .priority import (Priority, Ranking, chain, op_clear, op_first, op_park, op_pause, op_set_first,
                       op_stop, op_unpark, op_unpause, selector_from_args)
from .uno_runner import DEFAULT_TIME_LIMIT


# --------------------------------------------------------------------------- #
# Argument helpers
# --------------------------------------------------------------------------- #
def _kv(items) -> dict:
    out = {}
    for item in items or []:
        if "=" not in item:
            raise PoolError(f"expected KEY=VALUE, got {item!r}")
        k, v = item.split("=", 1)
        out[k.strip()] = v.strip()
    return out


def add_selector_args(p):
    g = p.add_argument_group("selectors")
    g.add_argument("--solves", nargs="+")
    g.add_argument("--tags", nargs="+")
    g.add_argument("--names", nargs="+", help="problem names")
    g.add_argument("--problem-set")
    for k in ("min-vars", "max-vars", "min-cons", "max-cons"):
        g.add_argument(f"--{k}", type=int)
    g.add_argument("--configs", nargs="+", help="config ids")
    g.add_argument("--labels", nargs="+", help="config labels")
    g.add_argument("--preset", nargs="+")
    g.add_argument("--where", nargs="+", metavar="K=V", help="option values (preset filled in)")
    g.add_argument("--threads-is", dest="sel_threads", nargs="+")
    g.add_argument("--time-limit-is", dest="sel_time_limit", nargs="+")
    g.add_argument("--uno-is", dest="sel_uno", nargs="+")


def selector(args) -> dict:
    settings = {}
    if getattr(args, "sel_threads", None):
        settings["threads"] = args.sel_threads
    if getattr(args, "sel_time_limit", None):
        settings["time_limit"] = args.sel_time_limit
    if getattr(args, "sel_uno", None):
        settings["uno"] = args.sel_uno
    return selector_from_args(
        solves=args.solves, tags=args.tags, problems=args.names, problem_set=args.problem_set,
        configs=args.configs, labels=args.labels, preset=args.preset,
        where=_kv(args.where) if args.where else None, settings=settings or None,
        min_vars=args.min_vars, max_vars=args.max_vars, min_cons=args.min_cons,
        max_cons=args.max_cons)


def _problems(items) -> list:
    from .problem_sets import load_problem_set
    out = []
    for item in items:
        if item.endswith(".json"):
            out += load_problem_set(item)
        else:
            out.append(Path(item))
    return out


def _configs(args) -> list:
    from .run_batch import load_configs
    from .search_space import all_configs
    if args.all:
        return [(None, c) for c in all_configs(include_deferred=True)]
    return load_configs(args.configs_file)


def _dur(seconds) -> str:
    seconds = int(seconds)
    return f"{seconds} s" if seconds < 120 else f"{seconds // 60} min" if seconds < 7200 else f"{seconds / 3600:.1f} h"


def _alive(pool: Pool) -> list:
    return [s for s in read_statuses(pool) if s.get("state") != "exited" and not s.get("silent")]


# --------------------------------------------------------------------------- #
# Commands
# --------------------------------------------------------------------------- #
def cmd_init(a):
    pool = Pool.init(a.pool, uno_bin=a.uno_bin, label=a.label, seed=a.seed, share=a.share)
    print(f"pool {pool.root} (seed {pool.seed}; {'shared with its group' if pool.shared else 'private'}); UNO: "
          + ", ".join(f"{k} -> {v['bin']} ({v['build']})" for k, v in pool.uno_bindings().items()))


def cmd_share(a):
    pool = Pool(a.pool).require()
    share = "private" if a.private else "group"
    n = pool.set_share(share)
    print(f"{pool.root}: {'shared with its group (files 660, folders 2770)' if share == 'group' else 'private (files 600, folders 700)'}; "
          f"changed {n['folders']} folders and {n['files']} files ({n['already']} were already so)"
          + (f"; {n['not_mine']} belong to someone else and were left as they are (they can run this too)"
             if n["not_mine"] else ""))


def cmd_uno(a):
    pool = Pool(a.pool).require()
    if a.add:
        rec = pool.add_uno(a.add, a.label)
        print(f"linked UNO {rec['label']} -> {rec['bin']} ({rec['build']})")
    for k, v in pool.uno_bindings().items():
        print(f"{k}\t{v['build']}\t{v['bin']}")


def cmd_add(a):
    pool = Pool(a.pool).require()
    configs = _configs(a)
    summary = pool.add_request(_problems(a.problems), configs, uno_label=a.uno,
                               time_limit=a.time_limit, threads=a.threads, repeats=a.repeats,
                               tags=a.tag, again=a.again, include_deferred=a.include_deferred,
                               fixed_options=_kv(a.option), check_only=a.dry_run,
                               by="pool add " + " ".join(sys.argv[2:])[:300])
    for w in summary["warnings"]:
        print(f"warning: {w}")
    if summary["skipped_deferred"]:
        print(f"{len(summary['skipped_deferred'])} deferred configs skipped (--include-deferred to add them)")
    if a.dry_run:
        print(f"would request {summary['solves']} solves")
        return
    print(f"request {summary['id']}: {summary['solves']} solves, "
          f"{summary['new_attempts']} new attempts to run")
    if not _alive(pool):
        print("note: no runner is alive for this pool; start one (a job with `pool run`) to solve them")


def cmd_run(a):
    from .dispatch import Runner
    claim_opts = {k: getattr(a, k) for k in ("stale_after", "claim_margin")}
    runner = Runner(Pool(a.pool), cores=a.cores, poll=a.poll, idle_exit=a.idle_exit,
                    pause_limit=a.pause_limit, max_solves=a.max_solves, pin=a.pin != "none",
                    shared=a.shared, claim_opts=claim_opts, claim_ahead=a.claim_ahead, verbose=not a.quiet)
    return runner.run()


def cmd_status(a):
    pool = Pool(a.pool).require()
    sts = shown(read_statuses(pool))                  # runners that left (exited, or killed here) are gone
    prio = Priority(pool)
    errs: list = []
    cur = prio.current(errs)
    if a.json:
        print(json.dumps({"pool": str(pool.root), "runners": sts, "priority": cur,
                          "priority_errors": errs, "cpu": pool.cpu(),
                          "uno": pool.uno_bindings()}, indent=1, default=str))
        return
    work = pool.work(bits=True)
    print(f"pool {pool.root}: {work.n_attempts} attempts, {work.n_done} done, "
          f"{work.n_attempts - work.n_done} not done; order version {cur.get('version')}"
          + (" PAUSED" if cur.get("pause") else "") + (" STOP" if cur.get("stop") else ""))
    for e in errs:
        print(f"  order error: {e}")
    for s in sts:
        c = s.get("counts", {})
        age = s.get("age_s")
        if s.get("silent"):
            print(f"  {s['runner']}: not updating for {_dur(age or 0)}, probably gone "
                  f"(last state {s['state']}, {len(s.get('running', []))} running then)")
            continue
        print(f"  {s['runner']}: {s['state']}"
              f", {len(s.get('running', []))}/{s.get('cores')} running, {c.get('done')} done, "
              f"{c.get('pending')} pending, {c.get('parked')} parked, {s.get('rate_per_min')}/min"
              + (f", ~{_dur(s['eta_s'])} left" if s.get("eta_s") else ""))
        for name, n in (c.get("pending_by_tier") or {}).items():
            print(f"      {name}: {n}")
        for k, v in (s.get("blocked") or {}).items():
            print(f"      blocked: {v}")


def cmd_clear_runners(a):
    out = clear_exited(Pool(a.pool).require(), via="cli")
    print(f"tidied {len(out)} status file(s) of runners that left" + (f": {', '.join(out)}" if out else "")
          + " (moved to status.d/cleared/)")


def cmd_trash(a):
    from .trash import trash_pool
    if Path(a.pool).is_symlink():
        raise PoolError(f"{a.pool} is a link: remove the link yourself, or name the pool's own folder")
    out = trash_pool(Pool(a.pool), via="cli")
    print(f"{out['name']} moved to {out['path']} (nothing erased); to bring it back:\n"
          f"  python -m tres.core.pool restore {out['path']}")


def cmd_restore(a):
    from .trash import restore_pool
    print(f"back at {restore_pool(a.pool, via='cli').root}")


def _summary(res: dict) -> str:
    sk = {k: len(v) for k, v in (res.get("skipped") or res.get("refused") or {}).items() if v}
    return (f"; skipped {', '.join(f'{n} {k}' for k, n in sk.items())}" if sk else "") + (
        f"; order version {res['version']}" if res.get("version") else "")


def _board_solves(a, pool, work, column):
    from .board import select
    sel = selector(a)
    if not sel:
        raise PoolError("say which solves (--solves, --tags, --names, ...)")
    return select(pool, work, sel, column)


def cmd_stage(a):
    from .board import move
    pool = Pool(a.pool).require()
    work = pool.work(bits=True)
    res = move(pool, work, _board_solves(a, pool, work, "queue"), to="stage", via="cli")
    print(f"{res['moved']} solve(s) held in Stage{_summary(res)}")


def cmd_unstage(a):
    from .board import HAND_MAX, move, ranking, release_all
    pool = Pool(a.pool).require()
    work = pool.work(bits=True)
    if a.all:
        rk = ranking(pool, work)
        if rk.counts()["held"] > HAND_MAX and not a.top:     # very much: Stage is emptied as a whole
            n, v = rk.counts()["held"], release_all(pool, via="cli")
            print(f"{n} solve(s) back in the Queue; order version {v['version']}")
            return
        sids = list(rk.stage())
    else:
        sids = _board_solves(a, pool, work, "stage")
    res = move(pool, work, sids, to="queue", position="top" if a.top else "natural", via="cli")
    print(f"{res['moved']} solve(s) back in the Queue{' at the top' if a.top else ''}{_summary(res)}")


def _where(a) -> dict:
    if getattr(a, "before", None):
        return {"before": [a.before]}
    if getattr(a, "after", None):
        return {"after": [a.after]}
    return {"position": "bottom" if getattr(a, "bottom", False) else "top"}


def cmd_move(a):
    from .board import move
    pool = Pool(a.pool).require()
    work = pool.work(bits=True)
    res = move(pool, work, _board_solves(a, pool, work, None), to="queue", via="cli", **_where(a))
    print(f"{res['moved']} solve(s) moved: {res['change']}{_summary(res)}")


def cmd_rerun(a):
    from .board import rerun
    pool = Pool(a.pool).require()
    work = pool.work(bits=True)
    res = rerun(pool, work, _board_solves(a, pool, work, "completed"), to="stage" if a.stage else "queue",
                via="cli", **_where(a))
    print(f"{res['solves']} solve(s) to run again, in {len(res['requests'])} request(s)"
          f"{' (held in Stage)' if a.stage else ''}{_summary(res)}")


def cmd_events(a):
    for e in read_events(Pool(a.pool).require(), a.since):
        extra = {k: v for k, v in e.items() if k not in ("time", "node", "job", "event")}
        print(f"{e['time']} {e['node']}.{e['job']} {e['event']} {json.dumps(extra) if extra else ''}")


def cmd_running(a):
    silent = []
    for s in read_statuses(Pool(a.pool).require()):
        if s.get("silent"):
            silent.append(s["runner"])
            continue
        for r in s.get("running", []):
            print(f"{s['runner']}/slot-{r['slots'][0]:03d}\t{r['attempt']}\t{r['problem']}\t"
                  f"{r['config']}\t{r['tier']}\t{r['started']}")
    if silent:
        print(f"(left out: {', '.join(silent)}, not updating, probably gone)", file=sys.stderr)


def _live_files(pool: Pool):
    return sorted(pool.path("live.d").glob("*/slot-*.log"))


def cmd_tail(a):
    pool = Pool(a.pool).require()
    target = a.target
    match = None
    for f in _live_files(pool):
        rel = f"{f.parent.name}/{f.stem}"
        try:
            head = f.open().readline()
        except OSError:
            continue
        if target == rel or target in head or (":" in target and all(
                part in head for part in target.split(":", 1))):
            match = f
            if target == rel:
                break
    if match is None:
        found = LogArchive.find(pool, target)
        if found:
            print(found[-1][2], end="")
            return
        raise PoolError(f"no running or archived solve matches {target!r}")
    try:
        _follow(match, a.follow)
    except BrokenPipeError:                   # e.g. piped into head
        os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())


def _follow(match, follow):
    with open(match) as fh:
        while True:
            line = fh.readline()
            if line:
                print(line, end="", flush=True)
                if line.startswith("# --- ") and follow:
                    return
                continue
            if not follow:
                return
            time.sleep(0.5)


def cmd_log(a):
    found = LogArchive.find(Pool(a.pool).require(), a.attempt)
    if not found:
        raise PoolError(f"no archived output for {a.attempt!r}")
    for att, status, text in found:
        print(f"# {att} ({status})")
        print(text, end="")


def cmd_list(a):
    pool = Pool(a.pool).require()
    work = pool.work(bits=True)
    prio = Priority(pool)
    cur = prio.current()
    rk = Ranking(work, cur, pool.seed, prio.read_first(cur.get("first")))
    sel = selector(a)

    def pending():                           # the Queue, in order, then Stage
        for parked in (False, True):
            for tier, slot, n in rk._walk(parked):
                if not sel or rk.matcher.mask(sel, slot) >> n & 1:
                    for r in sorted(slot.rounds_of(n), key=lambda r: r.name):
                        if not r.is_done(n):
                            yield tier, slot, n, r
    for tier, slot, n, r in itertools.islice(pending(), a.limit or None):
        sid = work.sid(slot, n)
        why = rk.parked_by(sid)
        mark = "" if why is None else "  (in Stage)" if why == "held" else f"  (parked: {why[6:]})"
        print(f"{sid}@{r.name}\t{work.problems[slot.sha]['name']}\t{work.configs.at(n)['label']}\t{rk._tier_name(tier)}{mark}")


def _noted(change: str, a) -> str:
    return f"{change} ({a.note})" if getattr(a, "note", None) else change


def _apply(pool, op, change, via="cli"):
    v = Priority(pool).apply(op, via=via, change=change)
    print(f"order version {v['version']}: {change}")
    return v


def cmd_first(a):
    pool = Pool(a.pool).require()
    sel = selector(a)
    if not sel:
        raise PoolError("give a selector (e.g. --tags, --names, --labels, --solves)")
    _apply(pool, op_first(sel, a.name), _noted(f"first {json.dumps(sel)}", a))


def cmd_park(a):
    pool = Pool(a.pool).require()
    sel = selector(a)
    if not sel:
        raise PoolError("give a selector")
    _apply(pool, op_park(sel), _noted(f"park {json.dumps(sel)}", a))


def cmd_unpark(a):
    pool = Pool(a.pool).require()
    sel = None if a.all else selector(a)
    if sel is not None and not sel:
        raise PoolError("give a selector, or --all")
    _apply(pool, op_unpark(sel), _noted(f"unpark {json.dumps(sel) if sel else 'all'}", a))


def cmd_edit(a):
    pool = Pool(a.pool).require()
    ops, desc = [], []
    for s in a.unpark or []:
        ops.append(op_unpark(json.loads(s)))
        desc.append(f"unpark {s}")
    for s in a.park or []:
        ops.append(op_park(json.loads(s)))
        desc.append(f"park {s}")
    for s in reversed(a.first or []):
        ops.append(op_first(json.loads(s)))
        desc.append(f"first {s}")
    if a.clear:
        ops.insert(0, op_clear)
        desc.insert(0, "clear")
    if a.pause:
        ops.append(op_pause)
        desc.append("pause")
    if a.unpause:
        ops.append(op_unpause)
        desc.append("unpause")
    if not ops:
        raise PoolError("nothing to edit")
    _apply(pool, chain(*ops), "; ".join(desc))


def cmd_simple(op, change):
    def run(a):
        _apply(Pool(a.pool).require(), op, change)
    return run


def cmd_drain(a):
    pool = Pool(a.pool).require()
    write_atomic(pool.path("drain.d", a.job), "drain requested\n")
    print(f"runner(s) of job {a.job} will finish the solves they run and exit")


def cmd_priority(a):
    pool = Pool(a.pool).require()
    prio = Priority(pool)
    if a.action == "show":
        errs: list = []
        print(json.dumps(prio.current(errs), indent=1))
        for e in errs:
            print(f"error: {e}", file=sys.stderr)
    elif a.action == "history":
        for h in prio.history():
            print(f"{h['version']:>6}  {h.get('time')}  {h.get('via')}  {h.get('user')}  "
                  f"{h.get('change')}{'' if h.get('valid') else '  (invalid)'}")
    else:
        cur = prio.current()
        body = {k: cur[k] for k in ("pause", "stop", "first", "tiers", "park")}
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as fh:
            fh.write(json.dumps(body, indent=1) + "\n")
            tmp = fh.name
        subprocess.run([os.environ.get("EDITOR", "vi"), tmp])
        new = json.loads(Path(tmp).read_text())
        os.unlink(tmp)
        v = prio.replace(new, based_on=cur["version"], via="priority edit", change="hand edit")
        print(f"order version {v['version']} written")


def cmd_order(a):
    pool = Pool(a.pool).require()
    prio = Priority(pool)
    if a.action == "prune":
        out = prio.prune_files(keep_versions=a.keep)
        print(f"pruned {len(out)} list file(s) no recent version names (versions older than the newest "
              f"{a.keep} can no longer be restored)")
        return
    if a.action == "export":
        work = pool.work(bits=True)
        cur = prio.current()
        rk = Ranking(work, cur, pool.seed, prio.read_first(cur.get("first")))
        fh, n = open(a.out, "w", newline="") if a.out else sys.stdout, 0
        fh.write(f"# based_on={cur['version']}\n")
        w = csv.writer(fh)
        w.writerow(["solve", "attempt", "problem", "config", "tier"])
        for tier, slot, k in rk._walk(False):
            sid, r = work.sid(slot, k), min((r for r in slot.rounds_of(k) if not r.is_done(k)), key=lambda r: r.name)
            w.writerow([sid, f"{sid}@{r.name}", work.problems[slot.sha]["name"], work.configs.at(k)["label"], rk._tier_name(tier)])
            n += 1
        if a.out:
            fh.close()
            print(f"order of {n} solves written to {a.out} (based on version {cur['version']})")
    else:
        text = Path(a.file).read_text()
        based_on = None
        lines = []
        for line in text.splitlines():
            if line.startswith("# based_on="):
                based_on = int(line.split("=", 1)[1])
            elif not line.startswith("#"):
                lines.append(line)
        rows = list(csv.reader(lines))
        if not rows or "solve" not in rows[0]:
            raise PoolError("the file needs a header with a 'solve' column")
        col = rows[0].index("solve")
        ids = [r[col] for r in rows[1:] if r]
        from .board import BY_RULE, HAND_MAX
        if len(ids) > HAND_MAX:
            raise PoolError(f"{len(ids):,} solves are too many to place by hand, at most {HAND_MAX:,} (the file may list just the first ones); {BY_RULE}")
        rel = prio.store_first(ids)
        cur = prio.current()
        new = {k: cur[k] for k in ("pause", "stop", "pause_since", "tiers", "park")}
        new["first"] = rel
        v = prio.replace(new, based_on=based_on, via="order import",
                         change=f"order of {len(ids)} solves imported")
        print(f"order version {v['version']}: {len(ids)} solves first, in the file's order")


def cmd_report(a):
    from .report import build_report
    pool = Pool(a.pool).require()
    sel = selector(a)
    reuse = not sel and not a.all_solves
    res = build_report(pool, a.name, sel or None, split=a.split, cutoff=a.cutoff,
                       repeats=a.repeats, round_mode=a.round, as_of=a.as_of,
                       time_source=a.time_source, publish=a.publish,
                       reuse=reuse and pool.path("reports", a.name).is_dir())
    print(f"report: {res['report']}/ranking.md")
    for g in res["groups"]:
        print(f"  {g['configs']} configs, {g['common_problems']} problems finished by all; "
              f"top: {', '.join(g['top'])}")
    if res.get("published"):
        print(f"published: {res['published']}")


def cmd_export(a):
    res = Pool(a.pool).export_work(a.out)
    print(f"{res['requests']} requests and the current order written to {res['bundle']}")


def cmd_import_work(a):
    res = Pool(a.pool).import_work(a.bundle, order=a.order, check=a.check)
    if a.check:
        print(json.dumps(res, indent=1))
        return
    print(f"{res['requests']} requests added ({res['already']} already here); order "
          + {"copied": "imported", "kept": "kept", "none": "none in the bundle"}[res["order"]])


def cmd_import(a):
    res = Pool(a.pool).import_run(a.run_dir)
    print(f"imported {res.get('imported_rows', 0)} solves from {a.run_dir} (request {res['id']})")


# --------------------------------------------------------------------------- #
def build_parser():
    ap = argparse.ArgumentParser(allow_abbrev=False, prog="python -m tres.core.pool",
                                 description="A pool of independent UNO solves.")
    sub = ap.add_subparsers(dest="cmd", required=True)

    def p(name, fn, help_=None):
        sp = sub.add_parser(name, help=help_, allow_abbrev=False)
        sp.add_argument("pool")
        sp.set_defaults(fn=fn)
        return sp

    sp = p("init", cmd_init, "create a pool")
    sp.add_argument("--uno-bin", required=True)
    sp.add_argument("--label")
    sp.add_argument("--seed", type=int)
    sp.add_argument("--share", choices=["group", "private"],
                    help="group: anyone in the folder's group may read and change the pool (files 660, "
                         "folders 2770); default: group in a setgid folder (a project directory), else private")
    sp = p("share", cmd_share, "share the pool with its group (or --private): every file and folder you own in it")
    sp.add_argument("--private", action="store_true", help="make it private again (files 600, folders 700)")
    sp = p("uno", cmd_uno, "list or link UNO binaries")
    sp.add_argument("--add")
    sp.add_argument("--label")
    sp = p("add", cmd_add, "request solves")
    sp.add_argument("--problems", nargs="+", required=True)
    g = sp.add_mutually_exclusive_group(required=True)
    g.add_argument("--all", action="store_true")
    g.add_argument("--configs", dest="configs_file")
    sp.add_argument("--option", action="append", default=[], metavar="K=V")
    sp.add_argument("--time-limit", type=float, default=DEFAULT_TIME_LIMIT)
    sp.add_argument("--threads", type=int, default=1)
    sp.add_argument("--repeats", type=int, default=1)
    sp.add_argument("--uno")
    sp.add_argument("--include-deferred", action="store_true")
    sp.add_argument("--again", action="store_true")
    sp.add_argument("--tag", action="append", required=True)
    sp.add_argument("--dry-run", action="store_true")
    sp = p("run", cmd_run, "run solves on this machine")
    sp.add_argument("--cores", type=int)
    sp.add_argument("--poll", type=float, default=5.0)
    sp.add_argument("--idle-exit", type=float, default=0.0)
    sp.add_argument("--pause-limit", type=float, default=900.0)
    sp.add_argument("--max-solves", type=int)
    sp.add_argument("--pin", default="cores", choices=["cores", "none"])
    sp.add_argument("--shared", action="store_true",
                    help="accepted for the job scripts; runners always share a pool through claims")
    sp.add_argument("--claim-ahead", type=float, default=5.0,
                    help="seconds of work to take beyond the free cores, while plenty is left (default 5)")
    sp.add_argument("--stale-after", type=float, default=600.0)
    sp.add_argument("--claim-margin", type=float, default=600.0)
    for old in ("--lease-refresh", "--idle-after"):
        sp.add_argument(old, type=float, help=argparse.SUPPRESS)      # of the claims of whole problems: ignored
    sp.add_argument("--quiet", action="store_true")
    sp = p("status", cmd_status)
    sp.add_argument("--json", action="store_true")
    sp = p("events", cmd_events)
    sp.add_argument("--since")
    p("running", cmd_running)
    sp = p("tail", cmd_tail)
    sp.add_argument("target")
    sp.add_argument("-f", "--follow", action="store_true")
    sp = p("log", cmd_log)
    sp.add_argument("attempt")
    sp = p("list", cmd_list)
    add_selector_args(sp)
    sp.add_argument("--limit", type=int, default=50)
    note = "why, for the order's history"
    sp = p("first", cmd_first)
    add_selector_args(sp)
    sp.add_argument("--name", help="the tier's name, shown next to its solves")
    sp.add_argument("--note", help=note)
    sp = p("park", cmd_park)
    add_selector_args(sp)
    sp.add_argument("--note", help=note)
    sp = p("unpark", cmd_unpark)
    add_selector_args(sp)
    sp.add_argument("--all", action="store_true")
    sp.add_argument("--note", help=note)
    sp = p("edit", cmd_edit)
    sp.add_argument("--first", action="append")
    sp.add_argument("--park", action="append")
    sp.add_argument("--unpark", action="append")
    sp.add_argument("--pause", action="store_true")
    sp.add_argument("--unpause", action="store_true")
    sp.add_argument("--clear", action="store_true")
    p("pause", cmd_simple(op_pause, "pause"))
    p("unpause", cmd_simple(op_unpause, "unpause"))
    p("stop", cmd_simple(op_stop, "stop"))
    p("clear", cmd_simple(op_clear, "clear"))
    sp = p("drain", cmd_drain)
    sp.add_argument("--job", required=True)
    sp = p("stage", cmd_stage, "hold solves in Stage (the Queue board): they are not run until moved back")
    add_selector_args(sp)
    sp = p("unstage", cmd_unstage, "back from Stage into the Queue (their place in the order, or --top)")
    add_selector_args(sp)
    sp.add_argument("--all", action="store_true")
    sp.add_argument("--top", action="store_true")
    for name, fn, help_ in (("move", cmd_move, "place solves in the Queue's manual order"),
                            ("rerun", cmd_rerun, "run finished solves again, exactly (a new round)")):
        sp = p(name, fn, help_)
        add_selector_args(sp)
        g = sp.add_mutually_exclusive_group()
        g.add_argument("--top", action="store_true")
        if name == "move":
            g.add_argument("--bottom", action="store_true")
        g.add_argument("--before", metavar="SOLVE")
        g.add_argument("--after", metavar="SOLVE")
        if name == "rerun":
            sp.add_argument("--stage", action="store_true", help="hold them in Stage")
    p("clear-runners", cmd_clear_runners, "tidy status.d/: files of runners that left (older TRES) or were killed here")
    p("trash", cmd_trash, "delete a pool: move its folder to .trash beside it (refused while a runner or job uses it)")
    p("restore", cmd_restore, "bring a pool back from the trash (its folder in .trash)")
    sp = sub.add_parser("priority", allow_abbrev=False)
    sp.add_argument("action", choices=["show", "history", "edit"])
    sp.add_argument("pool")
    sp.set_defaults(fn=cmd_priority)
    sp = sub.add_parser("order", allow_abbrev=False)
    sp.add_argument("action", choices=["export", "import", "prune"])
    sp.add_argument("pool")
    sp.add_argument("file", nargs="?")
    sp.add_argument("--out")
    sp.add_argument("--keep", type=int, default=20, help="prune: the newest versions whose lists stay")
    sp.set_defaults(fn=cmd_order)
    sp = p("report", cmd_report)
    sp.add_argument("--name", required=True)
    add_selector_args(sp)
    sp.add_argument("--all-solves", action="store_true", help="rank every finished solve")
    sp.add_argument("--split", action="store_true")
    sp.add_argument("--cutoff", type=float)
    sp.add_argument("--repeats", default="min", choices=["min", "median", "first"])
    sp.add_argument("--round", default="latest")
    sp.add_argument("--as-of")
    sp.add_argument("--time-source", default="solve", choices=["solve", "cpu", "wall"])
    sp.add_argument("--publish", action="store_true")
    sp = p("export-work", cmd_export)
    sp.add_argument("out")
    sp = p("import-work", cmd_import_work)
    sp.add_argument("bundle")
    sp.add_argument("--order", choices=["all", "plan", "keep"], default="all",
                    help="all: the bundle's order as it is (default); plan: its tiers, park and first lists, "
                         "never its pause or stop; keep: this pool's order stays")
    sp.add_argument("--check", action="store_true", help="only say what would happen (JSON); write nothing")
    sp = p("import", cmd_import)
    sp.add_argument("run_dir")
    return ap


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    try:
        rc = args.fn(args)
        return int(rc or 0)
    except PoolError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    except BrokenPipeError:
        return 0
