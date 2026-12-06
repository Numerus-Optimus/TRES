#!/usr/bin/env python3
"""Push files from this machine to the cluster with rsync, through the user's shared ssh
connection (plans/run_queue.md, decision Q17).

  python -m tres.core.push code [--delete]     tracked files + .git -> the cluster checkout
  python -m tres.core.push problems [--all-files]   benchmark .nl files + CUTE/summary.csv
  python -m tres.core.push work POOL           export-work here, rsync, import-work there
  python -m tres.core.push settings            the local settings file, mode 600 (explicit only)
  python -m tres.core.push uno-src [--meson TARBALL]   UNO build inputs (owner-only)
  python -m tres.core.push hsl PATH            the libHSL source (owner-only; licensed)
  every push: shows what would change and asks first; --yes skips the question,
  --dry-run only shows.

Where things go comes from the local settings (tres/ui/settings.py, cluster_* keys). Every
push first checks the connection (`ssh -O check HOST`) and runs ssh in batch mode, so it never
prompts for a login; if the connection is not open, it asks the user to open it in their own
terminal. Results never go: pools, reports and logs stay where they were made.

For tests, TRES_PUSH_RSH replaces rsync's remote shell, TRES_PUSH_SSH the remote command prefix
and TRES_PUSH_CHECK the connection check (each a command line; {host} is replaced). Stdlib only.
"""
from __future__ import annotations

import argparse
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from .pool import Pool, PoolError
from .utils import REPO_ROOT

OWNER_ONLY = "Du=rwx,Dgo=,Fu=rw,Fgo="
# code and problems: never writable by the group or others there, whatever this machine's umask
# (here 002 makes files 664): in project space the project's group may read them, not change them.
# --no-perms: files and folders already there keep their modes (a folder's setgid bit, which keeps
# new files in the project's group; 640 under the project's default ACL); --chmod then shapes only
# what is new (rsync applies it to the sender's modes, before the receiver's umask or default ACL).
NO_SHARED_WRITE = "go-w"
KEEP_MODES = ["--no-perms", f"--chmod={NO_SHARED_WRITE}"]


class Remote:
    def __init__(self, cfg: dict):
        self.host = cfg["cluster_host"]
        self.cfg = cfg
        self.rsh = os.environ.get("TRES_PUSH_RSH", "ssh -o BatchMode=yes")
        self.ssh = os.environ.get("TRES_PUSH_SSH", "ssh -o BatchMode=yes {host}").replace("{host}", self.host)
        self.check_cmd = os.environ.get("TRES_PUSH_CHECK", "ssh -O check {host}").replace("{host}", self.host)

    def check(self) -> None:
        r = subprocess.run(shlex.split(self.check_cmd), capture_output=True, text=True)
        if r.returncode != 0:
            raise PoolError(f"no open shared connection to {self.host!r}: please run "
                            f"`ssh {self.host}` in your own terminal and keep it open, then retry")

    def run(self, command: str, timeout: float = 300) -> subprocess.CompletedProcess:
        try:
            return subprocess.run(shlex.split(self.ssh) + [command], capture_output=True, text=True, timeout=timeout)
        except subprocess.TimeoutExpired:
            raise PoolError(f"ssh {self.host}: no answer in {timeout:g} s")

    def mkdir(self, path: str, private: bool = False, dry: bool = False) -> None:
        if dry:                               # a dry run changes nothing on the cluster
            r = self.run(f"test -d {shlex.quote(path)}")
            if r.returncode != 0:
                print(f"(would create {path} on {self.host})")
            return
        mode = "-m 700 " if private else f"-m {NO_SHARED_WRITE} "   # only the last folder; others stay
        r = self.run(f"mkdir -p {mode}{shlex.quote(path)}")
        if r.returncode != 0:
            raise PoolError(f"could not create {path} on {self.host}: {r.stderr.strip()}")

    def dest(self, path: str) -> str:
        return f"{self.host}:{path}"

    def rsync(self, args: list, *, dry: bool) -> tuple[int, list]:
        cmd = ["rsync", "-a", "--itemize-changes", "-e", self.rsh] + (["-n"] if dry else []) + args
        try:
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=3600)
        except subprocess.TimeoutExpired:
            raise PoolError("rsync took more than an hour; stopped")
        if r.returncode != 0:
            raise PoolError(f"rsync failed ({r.returncode}): {r.stderr.strip()[:500]}")
        changes = [ln for ln in r.stdout.splitlines() if ln and not ln.startswith(("cd", ".d"))]
        return r.returncode, changes


def _confirm(what: str, changes: list, yes: bool, dry: bool) -> bool:
    print(f"{what}: {len(changes)} file(s) to send")
    for ln in changes[:15]:
        print(f"  {ln}")
    if len(changes) > 15:
        print(f"  ... {len(changes) - 15} more")
    if dry or not changes:
        return False
    if yes:
        return True
    if not sys.stdin.isatty():
        raise PoolError("not a terminal: add --yes to send, or --dry-run to only look")
    return input("send? [y/N] ").strip().lower() in ("y", "yes")


def _push(remote: Remote, what: str, args: list, *, yes: bool, dry: bool) -> int:
    try:
        _, changes = remote.rsync(args, dry=True)
    except PoolError:
        if not dry:
            raise
        print(f"{what}: the destination does not exist yet; everything would be sent")
        return 0
    if not _confirm(what, changes, yes, dry):
        return 0
    remote.rsync(args, dry=False)
    print(f"{what}: sent")
    return len(changes)


def push_code(remote: Remote, *, yes, dry, delete=False) -> None:
    files = subprocess.run(["git", "-C", str(REPO_ROOT), "ls-files", "-z"],
                           capture_output=True, check=True).stdout
    dest = remote.cfg["cluster_checkout"].rstrip("/")
    remote.mkdir(dest, dry=dry)
    with tempfile.NamedTemporaryFile("wb", delete=False) as fh:
        fh.write(files)
        lst = fh.name
    try:
        extra = ["--delete"] if delete else []
        _push(remote, "code (tracked files)", ["--from0", f"--files-from={lst}", *KEEP_MODES]
              + extra + [f"{REPO_ROOT}/", remote.dest(dest + "/")], yes=yes, dry=dry)
        _push(remote, "code (.git)", KEEP_MODES + extra
              + [f"{REPO_ROOT}/.git/", remote.dest(dest + "/.git/")], yes=yes, dry=dry)
    finally:
        os.unlink(lst)


def push_problems(remote: Remote, *, yes, dry, all_files=False, only=None) -> int:
    """The problems' .nl files (and CUTE's summary); `only`: just these repo-relative files under
    problems/ (Build's "push the missing ones"). Returns how many files were sent."""
    dest = remote.cfg["cluster_checkout"].rstrip("/")
    remote.mkdir(dest + "/problems", dry=dry)
    if only is not None:
        root = REPO_ROOT / "problems"
        rel = []
        for x in only:                        # by name, not resolved: problems/ may hold links
            f = Path(os.path.normpath(REPO_ROOT / str(x)))
            if root not in f.parents or f.suffix != ".nl" or not f.is_file():
                raise PoolError(f"not a problem file here: {x}")
            rel.append(str(f.relative_to(REPO_ROOT)))
    elif all_files:
        rel = ["problems/CUTE", "problems/HS_model"]
    else:
        rel = ["problems/CUTE/summary.csv"]
        for d in sorted((REPO_ROOT / "problems/CUTE").iterdir()):
            f = d / f"{d.name}.nl"
            if d.is_dir() and f.is_file():
                rel.append(str(f.relative_to(REPO_ROOT)))
        rel += [str(f.relative_to(REPO_ROOT)) for f in sorted((REPO_ROOT / "problems/HS_model").glob("*.nl"))]
    with tempfile.NamedTemporaryFile("w", delete=False) as fh:
        fh.write("\n".join(rel) + "\n")
        lst = fh.name
    try:
        args = ([f"--files-from={lst}", "-r"] if all_files and only is None else [f"--files-from={lst}"]) + KEEP_MODES
        return _push(remote, "problems", args + [f"{REPO_ROOT}/", remote.dest(dest + "/")], yes=yes, dry=dry)
    finally:
        os.unlink(lst)


def push_settings(remote: Remote, *, yes, dry) -> None:
    from tres.ui.settings import LOCAL_FILE
    if not LOCAL_FILE.is_file():
        raise PoolError(f"no local settings file ({LOCAL_FILE})")
    dest = remote.cfg["cluster_checkout"].rstrip("/") + "/tres/ui/"
    _push(remote, "settings (mode 600)", ["--chmod=F600", str(LOCAL_FILE), remote.dest(dest)],
          yes=yes, dry=dry)


def push_uno_src(remote: Remote, *, yes, dry, meson=None) -> None:
    from tres.ui.settings import uno_src
    src = Path(uno_src() or "")
    if not (src / ".git").exists():
        raise PoolError(f"no UNO clone found (uno_src setting): {src}")
    meson = Path(meson or remote.cfg.get("meson_tarball") or "")
    if not meson.is_file():
        raise PoolError("give the meson source tarball (--meson meson-1.10.1.tar.gz, or the "
                        "meson_tarball setting)")
    stage = Path(tempfile.mkdtemp(prefix="tres-uno-src-"))
    try:
        for sub, repo in (("uno", src), ("asl", src / "dependencies" / "asl-ampl")):
            (stage / sub).mkdir()
            arch = subprocess.run(["git", "-C", str(repo), "archive", "HEAD"], capture_output=True,
                                  check=True).stdout
            subprocess.run(["tar", "x", "-C", str(stage / sub)], input=arch, check=True)
            desc = subprocess.run(["git", "-C", str(repo), "describe", "--tags", "--long", "--always"],
                                  capture_output=True, text=True).stdout.strip()
            head = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"],
                                  capture_output=True, text=True).stdout.strip()
            (stage / sub / "COMMIT").write_text(f"{desc} ({head})\n")   # an archive has no .git
        (stage / "uno-deps").mkdir()
        for t in ("UnoUtils.tar.gz", "BQPD.tar.gz"):
            shutil.copy2(src / "dependencies" / t, stage / "uno-deps" / t)
        shutil.copy2(meson, stage / meson.name)
        dest = remote.cfg["cluster_src"].rstrip("/")
        remote.mkdir(dest, private=True, dry=dry)
        _push(remote, "UNO build inputs (owner-only)", [f"--chmod={OWNER_ONLY}", f"{stage}/",
              remote.dest(dest + "/")], yes=yes, dry=dry)
    finally:
        shutil.rmtree(stage, ignore_errors=True)


def push_hsl(remote: Remote, path, *, yes, dry) -> None:
    path = Path(path)
    if not (path / "meson.build").is_file():
        raise PoolError(f"{path} does not look like the libHSL source (no meson.build)")
    dest = remote.cfg["cluster_src"].rstrip("/")
    remote.mkdir(dest, private=True, dry=dry)
    _push(remote, "libHSL source (owner-only)", [f"--chmod={OWNER_ONLY}", "--exclude=builddir*",
          f"{path}/", remote.dest(dest + "/libHSL/")], yes=yes, dry=dry)


def push_work(remote: Remote, pool_dir, *, yes, dry) -> None:
    cfg = remote.cfg
    if not cfg.get("cluster_pool"):
        raise PoolError("set cluster_pool (the pool on the cluster) in the local settings")
    pool = Pool(pool_dir).require()
    tmp = Path(tempfile.mkdtemp(prefix="tres-work-"))
    try:
        bundle = tmp / f"work-{pool.meta()['name']}.tar.gz"
        pool.export_work(bundle)
        incoming = ".tres/incoming"
        remote.mkdir(incoming, private=True, dry=dry)
        n = _push(remote, "work bundle", [str(bundle), remote.dest(incoming + "/")], yes=yes, dry=dry)
        if dry or not n:
            return
        cmd = (f"cd {shlex.quote(cfg['cluster_checkout'])} && {cfg['cluster_python']} -m "
               f"tres.core.pool import-work {shlex.quote(cfg['cluster_pool'])} "
               f"\"$HOME/{incoming}/{bundle.name}\"")   # after cd: relative to home, not the checkout
        r = remote.run(cmd)
        print(r.stdout.strip())
        if r.returncode != 0:
            raise PoolError(f"import-work on {remote.host} failed: {r.stderr.strip()[:800]}")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def main(argv=None) -> int:
    from tres.ui.settings import cluster_settings
    ap = argparse.ArgumentParser(allow_abbrev=False, prog="python -m tres.core.push", description=__doc__.split("\n\n")[0])
    ap.add_argument("what", choices=["code", "problems", "work", "settings", "uno-src", "hsl"])
    ap.add_argument("arg", nargs="?", help="POOL for work, PATH for hsl")
    ap.add_argument("--yes", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--delete", action="store_true")
    ap.add_argument("--all-files", action="store_true")
    ap.add_argument("--only", nargs="+", metavar="FILE", help="problems: only these files (repo-relative, under problems/)")
    ap.add_argument("--meson")
    a = ap.parse_args(argv)
    try:
        remote = Remote(cluster_settings())
        remote.check()
        if a.what == "code":
            push_code(remote, yes=a.yes, dry=a.dry_run, delete=a.delete)
        elif a.what == "problems":
            push_problems(remote, yes=a.yes, dry=a.dry_run, all_files=a.all_files, only=a.only)
        elif a.what == "settings":
            push_settings(remote, yes=a.yes, dry=a.dry_run)
        elif a.what == "uno-src":
            push_uno_src(remote, yes=a.yes, dry=a.dry_run, meson=a.meson)
        elif a.what == "hsl":
            if not a.arg:
                raise PoolError("give the libHSL source folder")
            push_hsl(remote, a.arg, yes=a.yes, dry=a.dry_run)
        else:
            if not a.arg:
                raise PoolError("give the local pool to push the work of")
            push_work(remote, a.arg, yes=a.yes, dry=a.dry_run)
    except (PoolError, subprocess.CalledProcessError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
