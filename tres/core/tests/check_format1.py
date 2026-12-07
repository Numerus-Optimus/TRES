"""Pools made before 2026-12-07 (format 1: a solve's id is one hash) go on working:
python -m tres.ui.tests.run --only format1

The pool's and the pool list's checks again, on pools of that format; and their bundles.
"""
from __future__ import annotations

import os
import tempfile
from pathlib import Path

from tres.core import board
from tres.core.pool import Pool, PoolError
from tres.core.priority import Priority
from tres.core.tests import check_pool
from tres.core.tests.check_pool import CFGS, fake_bin, make_problems
from tres.ui.tests import check_pools
from tres.ui.tests.common import Checks, main_for


def run(ctx) -> Checks:
    c = Checks("format1")
    saved = os.environ.get("TRES_POOL_FORMAT")
    os.environ["TRES_POOL_FORMAT"] = "1"
    try:
        for mod in (check_pool, check_pools):
            c.results += mod.run(ctx).results
        bundles(c)
    finally:
        if saved is None:
            os.environ.pop("TRES_POOL_FORMAT")
        else:
            os.environ["TRES_POOL_FORMAT"] = saved
    return c


def bundles(c) -> None:
    with tempfile.TemporaryDirectory(prefix="tres-format1-") as tmp:
        tmp = Path(tmp)
        binp, probs = fake_bin(tmp / "bin"), make_problems(tmp / "pr", ["a", "b"])
        old = Pool.init(tmp / "old", uno_bin=binp, seed=1)
        old.add_request(probs, CFGS, tags=["t"])
        w = old.work()
        held = sorted(w.solves)[:2]
        board.move(old, w, held, to="stage", via="check")
        old.export_work(tmp / "old.tar.gz")
        os.environ["TRES_POOL_FORMAT"] = "2"
        new = Pool.init(tmp / "new", uno_bin=binp, seed=2)
        was = new.format
        new.import_work(tmp / "old.tar.gz", order="plan")
        w = new.work()
        rk = board.ranking(new, w)
        c("an old pool's work in a new, empty pool: it takes the old format, so what was in Stage still is", (old.format, was, new.format) == (1, 2, 1)
          and sorted(board.solve_lists(w, rk)[1]) == held, (old.format, was, new.format))
        third = Pool.init(tmp / "third", uno_bin=binp, seed=3)
        third.add_request(probs[:1], CFGS, tags=["t"])
        try:
            third.import_work(tmp / "old.tar.gz", order="plan")
            msg = None
        except PoolError as e:
            msg = str(e)
        rep = third.import_work(tmp / "old.tar.gz", order="keep")
        c("... in one that has work of its own: refused with its order, taken without", msg and "another format" in msg and rep["requests"] == 1
          and third.format == 2 and not Priority(third).current()["park"], (msg, rep))
        s1, s2 = next(iter(old.work().solves)), next(iter(third.work().solves))
        c("ids: 16 digits in old pools, 24 in new ones, of which the last 12 are the configuration's", len(s1) == 16 and len(s2) == 24
          and s2[12:] == third.work().solve(s2)["config"], (s1, s2))


if __name__ == "__main__":
    main_for(run)
