"""Checks of `python -m tres.core.push`: python -m tres.ui.tests.run --only push

`push code` and `push problems` into a folder on this machine, through a stand-in for ssh
(TRES_PUSH_RSH / TRES_PUSH_SSH / TRES_PUSH_CHECK), so nothing leaves the machine: the files
arrive, and none is writable by the group or others there (the project's group may read the
code in project space, never change it), whatever this machine's umask.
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
            hs = sorted((REPO_ROOT / "problems/HS_model").glob("*.nl"))
            if hs:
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
