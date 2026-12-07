"""Locate the UNO solver binary (``uno_ampl``).

Single source of truth for *where UNO lives*. The project runs **UNO 2.9.3**:
:data:`PREFERRED_UNO_BIN` is that install. Selection order is
explicit path -> ``$UNO_AMPL_BIN`` -> the 2.9.3 install -> ``uno_ampl`` on ``PATH``.

Every caller that needs the binary should go through :func:`select_uno_bin`, so the
lookup logic and the path live in exactly one place.

Stdlib only -- installs nothing.
"""
from __future__ import annotations

import os
import shutil
from pathlib import Path

# --------------------------------------------------------------------------- #
# Constants
# --------------------------------------------------------------------------- #
ENV_BIN = "UNO_AMPL_BIN"          # env var pointing at the uno_ampl binary
DEFAULT_BIN_NAME = "uno_ampl"     # looked up on PATH

# Repo root = two levels above this file (tres/core/utils.py).
REPO_ROOT = Path(__file__).resolve().parents[2]

# The UNO version the project uses (UNO 2.9.3, built with real HSL: MA27/MA57/MA86).
# This is the one place its path is written down; override with $UNO_AMPL_BIN.
PREFERRED_UNO_BIN = Path.home() / "opt" / "uno" / "2.9.3-3b35ade3" / "bin" / "uno_ampl"


def filesystem(path: Path) -> str:
    """The kind of disk a path is on ("" if that cannot be told)."""
    best, kind = "", ""
    try:
        for line in Path("/proc/mounts").read_text().splitlines():
            _, at, fs = line.split()[:3]
            at = at.replace("\\040", " ")
            if (str(path) + "/").startswith(at.rstrip("/") + "/") and len(at) >= len(best):
                best, kind = at, fs
    except (OSError, ValueError):
        pass
    return kind


def project_path(path: str | os.PathLike) -> str:
    """A path as recorded in files this project commits: relative to the repository root
    (e.g. ``../Uno``, ``../../opt/uno/…/uno_ampl``), so no machine-specific home directory is
    published. A bare name (``uno_ampl`` found on PATH) or a path on another drive stays as is."""
    p = str(path)
    if not os.path.isabs(p):
        return p
    try:
        return os.path.relpath(p, REPO_ROOT)
    except ValueError:                      # another drive (Windows)
        return p


# --------------------------------------------------------------------------- #
# Selection
# --------------------------------------------------------------------------- #
def _usable(cand) -> bool:
    """True if ``cand`` is an existing, executable file."""
    return bool(cand) and Path(cand).is_file() and os.access(cand, os.X_OK)


def select_uno_bin(explicit: str | os.PathLike | None = None) -> str:
    """Locate ``uno_ampl``, preferring the project's UNO 2.9.3 install.

    Precedence (first usable candidate wins; usable = existing, executable file):

    1. ``explicit`` -- a path passed by the caller (e.g. ``--uno-bin``)
    2. ``$UNO_AMPL_BIN`` -- a UNO pointed at by the env var
    3. :data:`PREFERRED_UNO_BIN` -- the UNO 2.9.3 install
    4. ``uno_ampl`` on ``PATH``

    Returns the resolved absolute path as a ``str``. Raises ``FileNotFoundError``
    with guidance if nothing is usable.
    """
    candidates = [
        explicit,
        os.environ.get(ENV_BIN),
        PREFERRED_UNO_BIN,
        shutil.which(DEFAULT_BIN_NAME),
    ]
    for cand in candidates:
        if _usable(cand):
            return str(Path(cand).resolve())
    raise FileNotFoundError(
        "Could not locate the 'uno_ampl' binary. Pass an explicit path (uno_bin=... "
        f"or --uno-bin), set the {ENV_BIN} environment variable to its path, install "
        f"UNO 2.9.3 at {PREFERRED_UNO_BIN}, or put uno_ampl on PATH.")
