"""Reports: rankings over a selection of a pool's finished solves (plans/run_queue.md, "Reports").

  python -m tres.core.pool report POOL --name NAME [selectors] [--split] [--cutoff S]
      [--repeats min|median|first] [--round latest|first|all|STAMP] [--as-of STAMP]
      [--time-source solve|cpu|wall] [--publish]

A configuration is its full option set. Every selected solve must share the UNO build, time
limit, thread count and CPU model (the comparability check); otherwise the report refuses and
lists the groups, or `--split` writes one ranking per group. Reports show both the `solve` and
`cpu` totals; ties are broken by `--time-source` (default solve). Each report goes to a new
dated folder reports/<name>/<stamp>/; `--publish` copies it into results/<name>_<stamp>/ (the
only part of a pool that goes into git).

A pool with over 300,000 solves is ranked from its database of finished solves (tres.core.index) instead of
from its rows in memory: each solve's latest round, of repeats the first, no cutoff. ranking.md lists the best
1,000 configurations, summary.csv all of them. Stdlib only.
"""
from __future__ import annotations

import csv
import itertools
import json
import shutil
from array import array
from pathlib import Path

from . import bits
from .classify import TIME_SOURCES
from .index import CATS, Index
from .pool import Pool, PoolError, iso, make_dir, open_pool_file, round_stamp, write_atomic
from .priority import Matcher
from .run_batch import _ABBR, summarize
from .search_space import effective_ingredients, ingredients
from .utils import REPO_ROOT
from .work import BY_HAND

SHOWN = 1_000                 # configurations in the ranking of a very large pool


def _time(row: dict, source: str):
    from .solving import num
    if source == "solve":
        return num(row.get("solve_time"))
    if source == "wall":
        return num(row.get("wall_time"))
    cpu = num(row.get("cpu_time"))
    return cpu if cpu is not None else num(row.get("proc_cpu_time"))


def _combine(rows: list[dict], mode: str, source: str) -> dict:
    if len(rows) == 1 or mode == "first":
        return rows[0]
    timed = [(_time(r, source), i) for i, r in enumerate(rows)]
    known = sorted((t, i) for t, i in timed if t is not None)
    if not known:
        return rows[0]
    if mode == "min":
        return rows[known[0][1]]
    if mode == "median":
        return rows[known[len(known) // 2][1]]
    raise PoolError(f"unknown --repeats mode {mode!r}")


def select_rows(work, sel: dict | None, *, round_mode: str = "latest", as_of: str | None = None,
                repeats: str = "min", source: str = "solve") -> tuple[list[dict], dict]:
    """The rows a report ranks, one per (problem, config, settings), and some counts."""
    matcher = Matcher(work)
    counts = {"solves_selected": 0, "rows_used": 0, "duplicates": 0, "not_done": 0}
    groups: dict = {}
    for sid, s in work.solves.items():
        if sel and not matcher.matches(sel, sid):
            continue
        counts["solves_selected"] += 1
        rounds = [r for r in sorted(s["rounds"]) if not as_of or r <= as_of]
        rows = [(r, work.done[f"{sid}@{r}"]) for r in rounds if f"{sid}@{r}" in work.done]
        counts["duplicates"] += sum(work.duplicates.get(f"{sid}@{r}", 0) for r in rounds)
        if not rows:
            counts["not_done"] += 1
            continue
        if round_mode == "latest":
            picked = [rows[-1][1]]
        elif round_mode == "first":
            picked = [rows[0][1]]
        elif round_mode == "all":
            picked = [r for _, r in rows]
        else:
            picked = [r for rnd, r in rows if rnd == round_mode]
            if not picked:
                counts["not_done"] += 1
                continue
        key = (s["problem"], s["config"], s["settings"])
        groups.setdefault(key, []).extend(picked)
    out = []
    for key, rows in groups.items():
        out.append(_combine(rows, repeats, source))
    counts["rows_used"] = len(out)
    return out, counts


class _Sums:
    """A group's results summed per configuration, by its number: what `summarize` works out from rows."""

    def __init__(self, work):
        size = work.configs.size
        self.work, self.problems = work, {}                      # problem -> how many configurations have a result
        self.n, self.rewritten = array("I", bytes(4 * size)), array("I", bytes(4 * size))
        self.cats = [array("I", bytes(4 * size)) for _ in CATS]
        self.times = {s: array("d", bytes(8 * size)) for s in TIME_SOURCES}

    def __len__(self) -> int:
        return sum(self.problems.values())

    def add(self, n: int, sha: str, cat: int, rewritten: int, *times) -> None:
        self.n[n] += 1
        self.cats[cat][n] += 1
        self.rewritten[n] += rewritten
        for s, t in zip(TIME_SOURCES, times):
            self.times[s][n] += t
        self.problems[sha] = self.problems.get(sha, 0) + 1

    def ranked(self, source: str) -> list:
        """The configurations' numbers, the best first."""
        p, t = len(self.problems), self.times[source]
        return sorted((n for n, k in enumerate(self.n) if k), key=lambda n: (self.n[n] != p, -self.cats[0][n] / self.n[n], t[n]))

    def rows(self, order):
        """Their rows, as `summarize` gives them."""
        for rank, n in enumerate(order, 1):
            c, k = self.work.configs.at(n), self.n[n]
            eff, other = effective_ingredients(c["options"]), {x: v for x, v in c["options"].items() if x not in ingredients()}
            yield {"config_id": self.work.configs.cid(n), "label": c["label"], "preset_match": c.get("preset_match", ""), **{x: eff.get(x, "") for x in ingredients()},
                   "other_options": json.dumps(other, sort_keys=True) if other else "", "n_problems": len(self.problems), "n_done": k,
                   "complete": k == len(self.problems), "n_solved": self.cats[0][n], "reliability": self.cats[0][n] / k,
                   **{f"cum_{s}_time": self.times[s][n] for s in TIME_SOURCES}, **{f"n_{x}": self.cats[i][n] for i, x in enumerate(CATS) if i},
                   "n_rewritten": self.rewritten[n], "deferred": "", "rank": rank}


def _large(pool: Pool, work, sel: dict | None) -> tuple[dict, dict]:
    """comparability group -> _Sums of the selection's finished solves, and the counts."""
    index, matcher = Index(pool), Matcher(work)
    index.sync()
    groups: dict = {}
    counts = {"solves_selected": sum(bits.count(s.all.value & (matcher.mask(sel, s) if sel else -1)) for s in work.slots.values()),
              "rows_used": 0, "duplicates": sum(work.duplicates.values()), "not_done": 0}
    met: dict = {}                                               # (group, problem) -> configurations met (of repeats the first counts)
    solves = 0
    for no, key, sha, skey, repeat in index.q("SELECT s.no, g.key, s.sha, s.skey, s.repeat FROM slot s JOIN grp g ON g.no=s.grp ORDER BY s.grp, s.sha, s.repeat"):
        slot = work.slots.get((sha, skey, repeat))
        want = bits.Mask(0 if slot is None else slot.all.value & (matcher.mask(sel, slot) if sel else -1))
        if not want.count:
            continue
        build, tl, threads, cpu = key.split("|", 3)
        sums = groups.setdefault((build, float(tl), threads, cpu), None) or _Sums(work)
        groups[(build, float(tl), threads, cpu)] = sums
        had, now = met.get((key, sha), bits.NONE), []
        for cid, *cell in index.db.execute("SELECT cid, cat, rewritten, cpu, solve, wall FROM solve WHERE slot=?", (no,)):
            n = work.configs.number(f"{cid:012x}")
            if n is None or n not in want:
                continue
            solves += 1
            if n not in had:
                sums.add(n, sha, *cell)
                now.append(n)
        met[(key, sha)] = bits.Mask(had.value | bits.pack(now)) if len(index.siblings(index.q1("SELECT grp FROM slot WHERE no=?", (no,))[0], sha)) > 1 else bits.NONE
    index.close()
    groups = {k: g for k, g in groups.items() if len(g)}
    counts["rows_used"], counts["not_done"] = sum(map(len, groups.values())), counts["solves_selected"] - solves
    return groups, counts


def _comparability_key(row: dict) -> tuple:
    return (row.get("uno_build"), float(row.get("time_limit") or 0), str(row.get("threads")),
            row.get("cpu_model"))


def _apply_cutoff(rows, cutoff: float, source: str) -> list[dict]:
    out = []
    for r in rows:
        r = dict(r)
        t = _time(r, source)
        if t is not None and t > cutoff and r.get("category") == "solved":
            r["category"] = "timeout"
            r["timed_out"] = "1"
        out.append(r)
    return out


def _rank(rows, work, time_limit: float, source: str) -> list[dict]:
    cids = sorted({r["config_id"] for r in rows})
    problems = sorted({r["problem_sha"] for r in rows})
    meta = {"problem_set": {"n_problems": len(problems)}, "time_limit": time_limit,
            "configs": [{"id": c, "label": work.configs[c]["label"],
                         "options": work.configs[c]["options"],
                         "preset_match": work.configs[c].get("preset_match", ""),
                         "deferred": None} for c in cids]}
    return summarize(meta, rows, source)


def _common(rows) -> list[dict]:
    by_cfg: dict = {}
    for r in rows:
        by_cfg.setdefault(r["config_id"], set()).add(r["problem_sha"])
    if not by_cfg:
        return []
    common = set.intersection(*by_cfg.values())
    return [r for r in rows if r["problem_sha"] in common]


def _table(ranked: list[dict], source: str) -> list[str]:
    cols = (["Rank", "Label", "Preset"] + [_ABBR[k] for k in ingredients()]
            + ["Other options", "Solved", "Reliability", "Cum solve time (s)", "Cum cpu time (s)",
               "Unsolved / timeout / invalid / crash", "Rewritten"])
    out = ["| " + " | ".join(cols) + " |", "|" + "---|" * len(cols)]
    for r in ranked:
        if not r["n_done"]:
            continue
        out.append("| " + " | ".join(str(x) for x in [
            r["rank"], f"`{r['label']}`", r["preset_match"],
            *[f"`{r[k]}`" if r[k] else "—" for k in ingredients()],
            f"`{r['other_options']}`" if r["other_options"] else "",
            f"{r['n_solved']}/{r['n_done']}", f"{r['reliability']:.4f}",
            f"{r['cum_solve_time']:.3f}", f"{r['cum_cpu_time']:.3f}",
            f"{r['n_unsolved']} / {r['n_timeout']} / {r['n_invalid']} / {r['n_crash']}",
            r["n_rewritten"]]) + " |")
    return out


def _write_summary(path: Path, ranked) -> None:
    ranked = iter(ranked)
    first = next(ranked, None)
    if first is None:
        write_atomic(path, "")
        return
    fields = list(first)
    with open_pool_file(path, "w", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=fields)
        w.writeheader()
        for r in itertools.chain([first], ranked):
            w.writerow({k: ("" if r[k] is None else (f"{r[k]:.6f}" if isinstance(r[k], float) else r[k]))
                        for k in fields})


def build_report(pool: Pool, name: str, sel: dict | None = None, *, split: bool = False,
                 cutoff: float | None = None, repeats: str = "min", round_mode: str = "latest",
                 as_of: str | None = None, time_source: str = "solve", publish: bool = False,
                 reuse: bool = False) -> dict:
    pool.require()
    if time_source not in TIME_SOURCES:
        raise PoolError(f"--time-source must be one of {TIME_SOURCES}")
    rdir = pool.path("reports", name)
    if reuse:
        stamps = sorted(p for p in rdir.glob("*/selection.json")) if rdir.is_dir() else []
        if not stamps:
            raise PoolError(f"no earlier report named {name!r} to refresh; give a selection")
        saved = json.loads(stamps[-1].read_text())
        sel = saved.get("selection")
        o = saved.get("options", {})
        split, cutoff, repeats = o.get("split", split), o.get("cutoff", cutoff), o.get("repeats", repeats)
        round_mode, as_of, time_source = o.get("round", round_mode), o.get("as_of", as_of), o.get("time_source", time_source)
    work = pool.work(bits=True, read_results=False)
    large = work.n_solves > BY_HAND
    if large:
        if round_mode != "latest" or as_of or cutoff or (repeats != "first" and any(k[2] for k in work.slots)):
            raise PoolError(f"a pool with over {BY_HAND:,} solves is ranked by each solve's latest round, without --round, --as-of "
                            "or --cutoff, and of repeats by the first (--repeats first)")
        work.read_results()
        groups, counts = _large(pool, work, sel)
    else:
        work = pool.work()
        rows, counts = select_rows(work, sel, round_mode=round_mode, as_of=as_of, repeats=repeats,
                                   source=time_source)
        groups = {}
        for r in rows:
            groups.setdefault(_comparability_key(r), []).append(r)
    if not groups:
        raise PoolError("the selection has no finished solves yet")
    if len(groups) > 1 and not split:
        lines = [f"UNO build {k[0]}, time limit {k[1]:g} s, threads {k[2]}, CPU {k[3]}: "
                 f"{len(v)} solves" for k, v in groups.items()]
        raise PoolError("the selection mixes solves measured differently; narrow it or use "
                        "--split:\n  " + "\n  ".join(lines))
    stamp = round_stamp()
    out = rdir / stamp
    n = 1
    while out.exists():
        out = rdir / f"{stamp}_{n}"
        n += 1
    make_dir(out)
    md = [f"# Report: {name}", "",
          f"- **Pool** `{pool.meta()['name']}`; generated {iso()}",
          f"- **Selection** `{json.dumps(sel or {}, sort_keys=True)}`",
          f"- **Rounds** {round_mode}" + (f", as of {as_of}" if as_of else "")
          + f"; repeats combined by {repeats}" + (f"; cutoff {cutoff:g} s" if cutoff else ""),
          f"- **Counts** {counts['solves_selected']} solves selected, {counts['rows_used']} ranked, "
          f"{counts['not_done']} not finished yet, {counts['duplicates']} duplicate rows ignored",
          "",
          "Ranked by **reliability** (Success + Feasible KKT point), then cumulative "
          f"**{time_source}** time (a timeout counts the full time limit). Both the `solve` time "
          "(UNO's own) and the `cpu` time (the whole process: start-up and model reading included) "
          "are shown. Abbreviations: " + ", ".join(f"{a} = `{k}`" for k, a in _ABBR.items()) + "."]
    result = {"report": str(out), "groups": []}
    for gi, (key, grows) in enumerate(sorted(groups.items(), key=lambda kv: str(kv[0])), 1):
        tl = key[1]
        if large:
            suffix = "" if len(groups) == 1 else f"_{gi}"
            order = grows.ranked(time_source)
            _write_summary(out / f"summary{suffix}.csv", grows.rows(order))
            best = list(grows.rows(order[:SHOWN]))
            md += ["", f"## UNO build `{key[0]}`, time limit {key[1]:g} s, threads {key[2]}, CPU {key[3]}",
                   "", f"{len(grows.problems)} problems, {len(order)} configurations"
                   + (f"; the best {SHOWN:,} (all of them: summary{suffix}.csv)." if len(order) > SHOWN else "."), ""]
            md += _table(best, time_source)
            result["groups"].append({"key": list(key), "configs": len(order), "common_problems": sum(n == len(order) for n in grows.problems.values()),
                                     "top": [r["label"] for r in best[:3]]})
            continue
        if cutoff:
            grows = _apply_cutoff(grows, float(cutoff), time_source)
            tl = float(cutoff)
        ranked = _rank(grows, work, tl, time_source)
        common_rows = _common(grows)
        n_common = len({r["problem_sha"] for r in common_rows})
        ranked_common = _rank(common_rows, work, tl, time_source) if common_rows else []
        suffix = "" if len(groups) == 1 else f"_{gi}"
        _write_summary(out / f"summary{suffix}.csv", ranked)
        _write_summary(out / f"summary_common{suffix}.csv", ranked_common)
        md += ["", f"## UNO build `{key[0]}`, time limit {key[1]:g} s, threads {key[2]}, CPU {key[3]}",
               "", f"{len({r['problem_sha'] for r in grows})} problems, "
               f"{len({r['config_id'] for r in grows})} configurations.", ""]
        md += _table(ranked, time_source)
        md += ["", f"### On the {n_common} problems every configuration has finished", ""]
        md += _table(ranked_common, time_source) if ranked_common else ["(none yet)"]
        result["groups"].append({"key": list(key), "configs": len(ranked), "common_problems": n_common,
                                 "top": [r["label"] for r in ranked[:3]]})
    write_atomic(out / "ranking.md", "\n".join(md) + "\n")
    write_atomic(out / "selection.json", json.dumps(
        {"name": name, "selection": sel, "generated": iso(), "counts": counts,
         "options": {"split": split, "cutoff": cutoff, "repeats": repeats, "round": round_mode,
                     "as_of": as_of, "time_source": time_source}}, indent=1) + "\n")
    if publish:
        dest = REPO_ROOT / "results" / f"{name}_{out.name}"
        shutil.copytree(out, dest)
        result["published"] = str(dest)
    return result
