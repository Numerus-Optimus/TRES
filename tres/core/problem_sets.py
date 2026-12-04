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
