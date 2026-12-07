"""UNO on the machine's own disk, for a runner.

Where UNO lies on a disk that machines share, loading it and its libraries for every solve limits how many can start:
on Improv (GPFS, 2026-12-07) about 325 a second on a whole machine, and 2,300 or more from its own disk. So a runner
copies UNO (the program, and the libraries beside it) into a folder of the machine's own disk that only its user can read,
runs that, and deletes it as it leaves; what a killed one left, the next runner there deletes.

A copy must be the same UNO: it is used only if it has the same contents, loads the same libraries (those beside it
copied too, any other from the same place) and says the same of what it can do; otherwise the original is run as ever.

$TRES_LOCAL_UNO: 0 = never copy, 1 = always (default: from a shared disk); $TRES_LOCAL_DIR: where to. Stdlib only.
"""
from __future__ import annotations

import filecmp
import os
import re
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

from .uno_runner import uno_build_id
from .utils import filesystem

SHARED_DISKS = {"gpfs", "nfs", "nfs4", "lustre", "beegfs", "ceph", "cifs", "smb3", "panfs", "afs", "wekafs", "pvfs2", "orangefs", "9p"}
NAME = re.compile(r"tres-uno-(\d+)-(\d+)-\w+")
ROOM = 200 << 20          # bytes that must stay free


def shared(path) -> bool:
    """Whether a path is on a disk that machines share."""
    kind = filesystem(Path(path).resolve())
    return kind in SHARED_DISKS or kind.startswith("fuse.")


def places() -> list[Path]:
    """Folders of this machine's own, the best first."""
    given = os.environ.get("TRES_LOCAL_DIR")
    tries = [given] if given else [os.environ.get("TMPDIR") if os.environ.get("PBS_JOBID") else None, "/tmp", "/var/tmp", "/dev/shm"]
    out: list[Path] = []
    for x in tries:
        d = Path(x) if x else None
        if d is not None and d.is_dir() and os.access(d, os.W_OK | os.X_OK) and not shared(d) and d not in out:
            out.append(d)
    return out


def _born(pid: int) -> str | None:
    """When a process started (its own clock): with its id, which process that is."""
    try:
        return Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[19]
    except (OSError, IndexError):
        return None


def tidy(d: Path) -> int:
    """Delete the copies in a folder whose runner has gone (this user's); how many."""
    n = 0
    for x in d.glob("tres-uno-*"):
        m = NAME.fullmatch(x.name)
        try:
            if m and x.lstat().st_uid == os.getuid() and x.is_dir() and not x.is_symlink() and _born(int(m[1])) != m[2]:
                shutil.rmtree(x, ignore_errors=True)
                n += 1
        except OSError:
            continue
    return n


def _run(*argv) -> str:
    return subprocess.run(list(map(str, argv)), capture_output=True, text=True, timeout=60).stdout


def libraries(binary) -> dict:
    """The libraries a program loads: name -> the file (None: not found)."""
    out = {}
    for line in _run("ldd", binary).splitlines():
        m = re.match(r"\s*(\S+) => (?:(/\S+)|not found)", line)
        if m:
            out[m[1]] = os.path.realpath(m[2]) if m[2] else None
    return out


def _copy(src: Path, to: Path) -> list:
    """The program and the libraries beside it; the files copied, as (original, copy)."""
    files = [(src, to / "bin" / src.name)]
    if src.parent.name == "bin":
        for name in ("lib", "lib64", "deps"):
            d = src.parent.parent / name
            files += [(f, to / name / f.name) for f in sorted(d.iterdir()) if ".so" in f.name and f.is_file()] if d.is_dir() else []
    for a, b in files:
        b.parent.mkdir(exist_ok=True)
        if a.is_symlink() and "/" not in os.readlink(a):
            os.symlink(os.readlink(a), b)                # libx.so -> libx.so.1, beside it
        else:
            shutil.copy(a, b)
    return files


def differs(src: Path, copy: Path, files: list, build: str) -> str | None:
    """Why a copy of UNO is not the same UNO."""
    for a, b in files:
        if not filecmp.cmp(a, b, shallow=False):
            return f"{a.name} was not copied whole"
    if uno_build_id(str(copy)) != build:
        return "it does not run there"
    here, there = libraries(src), libraries(copy)
    beside = {os.path.realpath(a): os.path.realpath(b) for a, b in files}
    if not here or set(here) != set(there):
        return "its libraries cannot be compared"
    for name, f in here.items():
        if f is None or there[name] not in (f, beside.get(f)):
            return f"it would load another {name}"
    if _run(src, "--strategies") != _run(copy, "--strategies"):
        return "it says it can do other things"
    return None


class LocalUno:
    """A runner's copies of UNO."""

    def __init__(self):
        self.dir: Path | None = None
        self._n = 0                                      # copies made in it
        self._good = 0                                   # copies in use

    def bring(self, binary: str, build: str) -> tuple[str | None, dict | None]:
        """(the program of a copy of this UNO, or None: run the original; what to say of it, if it was tried)."""
        want = os.environ.get("TRES_LOCAL_UNO", "")
        src = Path(binary).resolve()
        if want == "0" or (want != "1" and not shared(src)):
            return None, None
        why, t0 = "no folder of this machine's own", time.monotonic()
        for d in [self.dir.parent] if self.dir is not None else places():
            to = None
            try:
                for x in [d, *(d.parent.glob("pbs.*") if d.name.startswith("pbs.") else ())]:      # (a job's own folder: its earlier ones too)
                    tidy(x)
                if shutil.disk_usage(d).free < ROOM:
                    why = f"no room in {d}"
                    continue
                if self.dir is None:
                    self.dir = Path(tempfile.mkdtemp(prefix=f"tres-uno-{os.getpid()}-{_born(os.getpid())}-", dir=d))     # (mode 0700)
                self._n += 1
                to = self.dir / str(self._n)
                to.mkdir()
                files = _copy(src, to)
                bad = differs(src, files[0][1], files, build)
                if bad is None:
                    self._good += 1
                    mb = sum(b.stat().st_size for _, b in files if not b.is_symlink()) / 1e6
                    return str(files[0][1]), {"to": str(self.dir), "mb": round(mb, 1), "s": round(time.monotonic() - t0, 2)}
                why = f"in {d}, {bad}"
            except (OSError, subprocess.SubprocessError) as exc:
                why = f"in {d}: {exc}"
            if to is not None:
                shutil.rmtree(to, ignore_errors=True)
            if not self._good:
                self.remove()
        return None, {"error": why[:300]}

    def remove(self) -> None:
        d, self.dir, self._n, self._good = self.dir, None, 0, 0
        if d is not None:
            shutil.rmtree(d, ignore_errors=True)
