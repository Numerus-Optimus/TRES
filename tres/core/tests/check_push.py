"""Checks of `python -m tres.core.push`: python -m tres.ui.tests.run --only push

`push code` and `push problems` into a folder on this machine, through a stand-in for ssh
(TRES_PUSH_RSH / TRES_PUSH_SSH / TRES_PUSH_CHECK), so nothing leaves the machine: the files
arrive, and none is writable by the group or others there (the project's group may read the
code in project space, never change it), whatever this machine's umask. A second push into a
tree set up as in project space (folders 2750 with setgid, files 640) changes only what changed
and leaves every mode, setgid included, as it was (tres-lcrc found the first version cleared it).
"""
from __future__ import annotations

import contextlib
import io
import os
import stat
import tempfile
from pathlib import Path

from tres.core import push
from tres.core.utils import REPO_ROOT
from tres.ui.tests.common import Checks, main_for

STAND_IN = """#!/bin/sh
# a stand-in for ssh: skip the options and the host, run the command on this machine
while [ $# -gt 0 ]; do case "$1" in -o) shift 2;; -*) shift;; *) break;; esac; done
shift
exec sh -c "$*"
"""


def writable_by_others(root: Path) -> list[str]:
    bad = []
    for p in [root, *root.rglob("*")]:
        if not p.is_symlink() and stat.S_IMODE(p.stat().st_mode) & 0o022:
            bad.append(f"{oct(stat.S_IMODE(p.stat().st_mode))} {p.relative_to(root)}")
    return bad


def run(ctx) -> Checks:
    c = Checks("push")
    with tempfile.TemporaryDirectory(prefix="tres-push-") as tmp:
        tmp = Path(tmp)
        ssh = tmp / "ssh"
        ssh.write_text(STAND_IN)
        ssh.chmod(0o755)
        saved = {k: os.environ.get(k) for k in ("TRES_PUSH_RSH", "TRES_PUSH_SSH", "TRES_PUSH_CHECK")}
        os.environ.update(TRES_PUSH_RSH=str(ssh), TRES_PUSH_SSH=f"{ssh} {{host}}", TRES_PUSH_CHECK="true")
        try:
            dest = tmp / "project" / "tres" / "TRES"          # an absolute path, as in project space
            remote = push.Remote({"cluster_host": "standin", "cluster_checkout": str(dest)})
            remote.check()
            with contextlib.redirect_stdout(io.StringIO()):
                push.push_code(remote, yes=True, dry=False)
            c("push code: the tracked files and .git arrive at an absolute path",
              (dest / "tres/core/push.py").read_bytes() == (REPO_ROOT / "tres/core/push.py").read_bytes()
              and (dest / ".git/HEAD").is_file())
            c("push code: nothing there is writable by the group or others", not writable_by_others(dest),
              writable_by_others(dest)[:5])
            c("push code: the group may still read the code",
              stat.S_IMODE((dest / "tres/core/push.py").stat().st_mode) & 0o040)
            # as in project space: folders 2750 (setgid), files 640; one file changed there
            for d in [dest, *[x for x in dest.rglob("*") if x.is_dir() and not x.is_symlink()]]:
                d.chmod(0o2750)
            for f in dest.rglob("*"):
                if f.is_file() and not f.is_symlink():
                    f.chmod(0o640)
            changed = dest / "tres/core/push.py"
            changed.chmod(0o640)
            with open(changed, "a") as fh:
                fh.write("# changed there\n")
            with contextlib.redirect_stdout(io.StringIO()) as out:
                push.push_code(remote, yes=True, dry=False)
            dirs = [dest, dest / "tres", dest / "tres/core", dest / ".git"]
            c("push code again: the changed file is sent, and keeps its mode there (640)",
              changed.read_bytes() == (REPO_ROOT / "tres/core/push.py").read_bytes()
              and stat.S_IMODE(changed.stat().st_mode) == 0o640, oct(stat.S_IMODE(changed.stat().st_mode)))
            c("... and the folders keep 2750 with their setgid bit",
              all(stat.S_IMODE(d.stat().st_mode) == 0o2750 for d in dirs),
              [(str(d.relative_to(dest)), oct(stat.S_IMODE(d.stat().st_mode))) for d in dirs])
            c("... and only the real change is listed (no permission-only entries)",
              "code (tracked files): 1 file(s) to send" in out.getvalue(), out.getvalue()[:300])
            hs = sorted((REPO_ROOT / "problems/HS_model").glob("*.nl"))
            if hs:
                only = tmp / "only" / "TRES"
                r2 = push.Remote({"cluster_host": "standin", "cluster_checkout": str(only)})
                with contextlib.redirect_stdout(io.StringIO()):
                    n = push.push_problems(r2, yes=True, dry=False, only=[str(hs[0].relative_to(REPO_ROOT))])
                sent = [str(p.relative_to(only)) for p in only.rglob("*.nl")]
                c("push problems --only: just the files named", n == 1 and sent == [str(hs[0].relative_to(REPO_ROOT))], sent)
                try:
                    push.push_problems(r2, yes=True, dry=False, only=["tres/core/pool.py"])
                    c("--only refuses a file outside problems/", False)
                except push.PoolError:
                    c("--only refuses a file outside problems/", True)
                with contextlib.redirect_stdout(io.StringIO()):
                    push.push_problems(remote, yes=True, dry=False)
                c("push problems: the HS models arrive", (dest / "problems/HS_model" / hs[0].name).is_file())
                c("push problems: not writable by the group or others", not writable_by_others(dest / "problems"),
                  writable_by_others(dest / "problems")[:5])
            else:
                c("push problems: skipped (no problems/HS_model here)", True)
        finally:
            for k, v in saved.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v
    return c


if __name__ == "__main__":
    main_for(run)
