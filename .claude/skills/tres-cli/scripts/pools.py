#!/usr/bin/env python3
"""This machine's pools, as Mission Control finds and counts them: one block each. Changes nothing.

  pools.py              every pool Mission Control shows (this checkout's pools/ and the registry)
  pools.py POOL...      these pools' folders
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[4]))          # the checkout

from tres.core.pool import Pool, pool_key                                       # noqa: E402
from tres.core.tally import Tally                                     # noqa: E402
from tres.ui import settings                                          # noqa: E402
from tres.ui.pool_api import PoolIndex                                # noqa: E402
from tres.ui.serve import pool_folders                                # noqa: E402


def main(argv) -> int:
    if any(a.startswith("-") for a in argv):
        print(__doc__.strip())
        return 0
    missing = [a for a in argv if not Path(a, "pool.json").is_file()]
    if missing:
        print(f"not a pool (no pool.json): {', '.join(missing)}", file=sys.stderr)
        return 2
    found = {pool_key(a): str(Path(a).resolve()) for a in argv} if argv else \
        PoolIndex(settings.pool_dir(), roots=pool_folders([], None, settings.pools_dirs())[0]).paths()
    for key, path in found.items():
        try:
            s, t = PoolIndex.summary(key, path), Tally(Pool(path)).read()
        except Exception as e:                                        # one unreadable pool does not hide the others
            print(f"{path}\n  cannot be read: {e}")
            continue
        marks = [m for m, on in (("PAUSED", t["pause"]), ("STOPPED", t["stop"])) if on]
        if s["sent"]:
            marks.append(f"SENT to {s['sent']['machine']}")
        state = f"{s['alive']} runner(s) working" if s["alive"] else "never run" if s["state"] == "not run yet" else "no runner now"
        print(f"{s['name']}: {state}" + "".join(f", {m}" for m in marks))
        print(f"  {t['finished']} of {t['solves']} solves done ({t['problems']} problems, {t['configs']} configurations); "
              f"{t['to_run'] - t['staged']} in the Queue, {t['staged']} in Stage")
        if t["finished"]:
            print("  " + ", ".join(f"{n} {k}" for k, n in t["outcomes"].items() if n))
        print(f"  {path}")
    if not found:
        print("no pools on this machine")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
