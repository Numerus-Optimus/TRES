"""The Queue board (plans/queue_board.md): a pool's solves in three columns, and moving them.

  Stage      solves held back (parked: held in Stage, or matched by a park rule), not run
  Queue      the solves to run, in the order runners take them (running ones included)
  Completed  solves with no attempt left to run (newest first)

The Queue's manual order is the order's first list (one solve id per line, run before every
tier): a drop of solves X at an anchor rewrites it as the Queue's solves up to the anchor, then
X, then the rest of the manual zone (the leading run already in the list), so the anchor lands
right after X and the earlier manual order is kept. Stage is the order's stage list (held and
released solves; tres.core.priority). Every move is one operation on the order, recomputed from
the version it lands on (Priority.apply), so two people moving at once both keep their moves.
Running a finished solve again publishes its place (or its hold) first, then writes the request
(Pool.rerun), so no runner can start it elsewhere in between.

Shared by Mission Control's helper and the command line; the runners never import it. Stdlib
only.
"""
from __future__ import annotations

from .pool import Pool, PoolError, read_statuses, shown
from .priority import Priority, Ranking, read_stage_file, stage_ref, with_stage

POSITIONS = ("top", "bottom", "natural")


class AnchorGone(PoolError):
    """None of the solves a drop was anchored to is in the Queue any more."""


def ranking(pool: Pool, work, cur: dict | None = None) -> Ranking:
    prio = Priority(pool)
    cur = prio.current() if cur is None else cur
    return Ranking(work, cur, pool.seed, prio.read_first(cur.get("first")))


def solve_lists(work, rk: Ranking) -> tuple[list[str], list[str]]:
    """The pending solves in rank order, one entry each (its first pending attempt): the Queue
    (runnable) and Stage (parked)."""
    queue, stage, seen = [], [], set()
    for a in rk.order(work.pending()):
        sid = work.attempts[a][0]
        if sid in seen:
            continue
        seen.add(sid)
        (stage if rk.parked(sid) else queue).append(sid)
    return queue, stage


def pending_solves(work) -> set:
    return {work.attempts[a][0] for a in work.attempts if a not in work.done}


def completed(work) -> list[tuple[str, str]]:
    """(finished, solve) for every solve with no attempt left to run, oldest first."""
    pend = pending_solves(work)
    last: dict = {}
    for a, d in work.done.items():
        sid = work.attempts.get(a, (None,))[0]
        if sid is None or sid in pend:
            continue
        t = (d.finished if hasattr(d, "finished") else d.get("finished")) or ""
        if t > last.get(sid, ""):
            last[sid] = t
    return sorted((t, sid) for sid, t in last.items())


def running_solves(pool: Pool) -> dict:
    """solve -> runner, for the solves running now (runners still there)."""
    out = {}
    for st in shown(read_statuses(pool)):
        if st.get("silent"):
            continue
        for r in st.get("running", []):
            out[str(r.get("attempt", "")).split("@")[0]] = st.get("runner")
    return out


def place(queue: list[str], first_ids: list[str], xs: list[str], *, position: str | None = None,
          before=(), after=()) -> list[str]:
    """The new first list for solves `xs` dropped into `queue` (rank order) at the top, the
    bottom, before the first `before` solve still there, or after the first `after` one."""
    xs = list(dict.fromkeys(xs))
    xset = set(xs)
    qx = [s for s in queue if s not in xset]
    in_first = set(first_ids)
    m = 0
    while m < len(qx) and qx[m] in in_first:        # the manual zone: always a prefix of the Queue
        m += 1
    if position == "top":
        idx = 0
    elif position == "bottom":
        idx = len(qx)
    else:
        pos = {s: i for i, s in enumerate(qx)}
        idx = next((pos[b] for b in before if b in pos), None)
        if idx is None:
            idx = next((pos[a] + 1 for a in after if a in pos), None)
        if idx is None:
            raise AnchorGone("the solves this was dropped next to have left the Queue (done or started): drop it again")
    return qx[:idx] + xs + qx[idx:max(idx, m)]


def op_move(pool: Pool, work, xs: list[str], *, to: str, position: str | None = None, before=(), after=(),
            rerun: bool = False, info: dict | None = None):
    """The order operation for a move: recomputed from whichever version it is applied to."""
    prio = Priority(pool)
    xs = list(dict.fromkeys(xs))
    xset = set(xs)

    def op(cur):
        first = prio.read_first(cur.get("first"))
        rk = Ranking(work, cur, pool.seed, first)
        held, released = set(rk.held), set(rk.released)
        if to == "stage":
            held |= xset
            released -= xset
            new_first = [s for s in first if s not in xset]
        else:
            ruled = {s for s in xs if s in work.solves and any(rk.matcher.matches(p, s) for p in rk.park)}
            held -= xset
            released |= ruled                           # run although a park rule matches them
            if position == "natural":
                new_first = [s for s in first if s not in xset]
            else:
                queue, _ = solve_lists(work, rk)
                new_first = place(queue, first, xs, position=position, before=before, after=after)
        keep = pending_solves(work) | (xset if rerun else set())
        new_first = [s for s in new_first if s in keep and s not in held]
        released &= keep | xset                          # forget releases of solves that are done
        cur["first"] = prio.store_first(new_first) if new_first else None
        with_stage(cur, prio.store_stage(held, released))
        if info is not None:
            info.update(first=len(new_first), held=len(held))
        return cur
    return op


def _describe(work, xs: list[str]) -> str:
    if len(xs) == 1 and xs[0] in work.solves:
        s = work.solves[xs[0]]
        return f"{work.problems[s['problem']]['name']} × {work.configs[s['config']]['label']}"
    return f"{len(xs)} solves"


def move(pool: Pool, work, xs: list[str], *, to: str, position: str | None = None, before=(), after=(),
         via: str = "cli", running: dict | None = None) -> dict:
    """Move pending solves into the Queue (at a position; "natural" = their place in the order)
    or into Stage. Running, finished and unknown solves are skipped and counted."""
    if to not in ("queue", "stage"):
        raise PoolError("to is queue or stage")
    if to == "queue" and position not in POSITIONS and not before and not after:
        raise PoolError("say where: top, bottom, natural, or before/after a solve")
    running = running_solves(pool) if running is None else running
    pend = pending_solves(work)
    skipped = {"running": [], "done": [], "unknown": []}
    ok = []
    for sid in dict.fromkeys(xs):
        if sid not in work.solves:
            skipped["unknown"].append(sid)
        elif sid in running:
            skipped["running"].append(sid)
        elif sid not in pend:
            skipped["done"].append(sid)
        else:
            ok.append(sid)
    if not ok:
        return {"version": None, "moved": 0, "skipped": skipped, "change": None}
    what = _describe(work, ok)
    where = ("the top of the Queue" if position == "top" else "the bottom of the Queue" if position == "bottom"
             else "its place in the order" if position == "natural" else "a place in the Queue")
    change = f"stage {what}" if to == "stage" else f"move {what} to {where}"
    info: dict = {}
    v = Priority(pool).apply(op_move(pool, work, ok, to=to, position=position, before=before, after=after, info=info),
                             via=via, change=change)
    return {"version": v["version"], "moved": len(ok), "skipped": skipped, "change": change, **info}


def rerun(pool: Pool, work, xs: list[str], *, to: str = "queue", position: str | None = "top", before=(), after=(),
          via: str = "cli") -> dict:
    """Run finished solves again, each exactly, placed in the Queue (default: the top) or held in
    Stage. The place or hold is published before the requests are written."""
    if to not in ("queue", "stage"):
        raise PoolError("to is queue or stage")
    work.load_requests()                         # results: the caller's Work is up to date (the helper reads its own)
    pend = pending_solves(work)
    ok = [s for s in dict.fromkeys(xs) if s in work.solves and s not in pend]
    version, change = None, None
    if ok:
        what = _describe(work, ok)
        change = (f"run {what} again, in Stage" if to == "stage" else
                  f"run {what} again, at {'the top of the Queue' if position == 'top' else 'a place in the Queue'}")
        try:
            v = Priority(pool).apply(op_move(pool, work, ok, to=to, position=position, before=before, after=after,
                                             rerun=True), via=via, change=change)
        except AnchorGone:
            v = Priority(pool).apply(op_move(pool, work, ok, to=to, position="top", rerun=True), via=via, change=change)
        version = v["version"]
    out = pool.rerun(list(dict.fromkeys(xs)), work=work, via=via)
    return {**out, "version": version, "change": change}


def hold(pool: Pool, sids, *, via: str, change: str) -> dict:
    """Hold solves in Stage (they may not exist yet: a request about to be written)."""
    sids = set(sids)
    prio = Priority(pool)

    def op(cur):
        held, released = read_stage_file(pool, stage_ref(cur))
        with_stage(cur, prio.store_stage(set(held) | sids, set(released) - sids))
        return cur
    return prio.apply(op, via=via, change=change)


def select(pool: Pool, work, sel: dict, column: str | None = None) -> list[str]:
    """The solves a selector matches, in a column (stage, queue, completed) or anywhere."""
    from .priority import validate_selector
    errs = validate_selector(sel)
    if errs:
        raise PoolError("; ".join(errs))
    rk = ranking(pool, work)
    if column in ("queue", "stage"):
        q, st = solve_lists(work, rk)
        pool_ids = q if column == "queue" else st
    elif column == "completed":
        pool_ids = [sid for _, sid in reversed(completed(work))]
    else:
        pool_ids = list(work.solves)
    return [sid for sid in pool_ids if rk.matcher.matches(sel, sid)]
