"""Load a problem set: a JSON file (or list) naming AMPL ``.nl`` models.

A problem-set JSON is either a bare array of entries, or an object
``{"name": ..., "description": ..., "base_dir": ..., "problems": [...]}``. An entry
ending in ``.nl`` is a path; any other entry is a stem resolved as
``<base_dir>/<stem>.nl``. Relative paths resolve against the repo root, so callers
can run from anywhere. The sets in ``problems/sets/`` are tracked in git; the model
files they point at (``problems/CUTE/``, ``problems/HS_model/``) are local only.

Stdlib only.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

from .utils import REPO_ROOT


def _resolve_entry(entry, base_dir: str | None) -> Path:
    """Resolve one problem-set entry (a stem or an .nl path) to an absolute Path."""
    text = str(entry)
    if text.endswith(".nl"):
        path = Path(text)
    elif base_dir is not None:
        path = Path(base_dir) / f"{text}.nl"
    else:
        raise ValueError(
            f"problem entry {text!r} is a stem but no 'base_dir' was given; "
            "either add base_dir or use a full path ending in .nl")
    if not path.is_absolute():
        path = REPO_ROOT / path
    return path


def problem_set_name(spec) -> str:
    """Short name of a problem set: the JSON's ``name`` field, else its file stem,
    else ``"custom"`` for an in-memory list."""
    if isinstance(spec, (list, tuple)):
        return "custom"
    p = Path(spec)
    try:
        data = json.loads(p.read_text())
        if isinstance(data, dict) and data.get("name"):
            return str(data["name"])
    except (OSError, ValueError):
        pass
    return p.stem


def load_problem_set(spec) -> list[Path]:
    """Resolve a problem-set spec to a list of existing ``.nl`` Paths.

    `spec` may be:
      * a path to a problem-set JSON -- either a bare array of entries, or an object
        ``{"problems": [...], "base_dir": "...", "name": "..."}``;
      * a list/tuple of entries (paths or, with no base_dir, full .nl paths);
      * an already-resolved list of Paths (passed through after an existence check).

    Raises FileNotFoundError (listing every missing file) if any entry is absent, so a
    mis-specified set fails loudly instead of silently scoring 0% solved.
    """
    base_dir = None
    if isinstance(spec, (list, tuple)):
        entries = list(spec)
    else:
        p = Path(spec)
        if p.suffix != ".json":
            raise ValueError(
                f"problem_set must be a .json file or a list of paths, got: {spec!r}")
        data = json.loads(p.read_text())
        if isinstance(data, dict):
            entries = data.get("problems")
            base_dir = data.get("base_dir")
            if entries is None:
                raise ValueError(f"{p}: object form must have a 'problems' array")
        elif isinstance(data, list):
            entries = data
        else:
            raise ValueError(f"{p}: expected a JSON array or object")

    if not entries:
        raise ValueError(f"problem set is empty: {spec!r}")

    paths = [_resolve_entry(e, base_dir) for e in entries]
    missing = [str(p) for p in paths if not p.is_file()]
    if missing:
        raise FileNotFoundError(
            f"{len(missing)} problem file(s) not found: " + ", ".join(missing[:10])
            + (" ..." if len(missing) > 10 else ""))
    return paths


# --------------------------------------------------------------------------- #
# Problem identity (the solve pool identifies a problem by its content)
# --------------------------------------------------------------------------- #
_NL_HEADER_LINES = 10
_HASH_CACHE: dict = {}


def problem_hash(path) -> str:
    """SHA-1 of an .nl file with the comments of its 10-line header left out.

    The first header line names the conversion's temporary file (``# problem <name>``), so two
    conversions that differ only there are the same problem. Text and binary .nl files both
    start with a text header. Cached per (path, size, mtime).
    """
    p = Path(path)
    st = p.stat()
    key = (str(p.resolve()), st.st_size, st.st_mtime_ns)
    if key not in _HASH_CACHE:
        data = p.read_bytes()
        lines = data.split(b"\n", _NL_HEADER_LINES)
        head, rest = lines[:_NL_HEADER_LINES], lines[_NL_HEADER_LINES:]
        head = [ln.split(b"#", 1)[0].rstrip() for ln in head]
        h = hashlib.sha1(b"\n".join(head + rest))
        _HASH_CACHE[key] = h.hexdigest()
    return _HASH_CACHE[key]


def nl_size(path) -> tuple[int | None, int | None]:
    """(variables, constraints) from the second line of an .nl header, or (None, None)."""
    try:
        with open(path, "rb") as fh:
            fh.readline()
            parts = fh.readline().split(b"#", 1)[0].split()
        return int(parts[0]), int(parts[1])
    except (OSError, ValueError, IndexError):
        return None, None
