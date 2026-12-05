"""Agent skills: folders of instructions an agent can use, one per skill:
``agents/<agent>/skills/<name>/SKILL.md`` (the format of Anthropic's Agent Skills).

A SKILL.md starts with a front-matter block, then the instructions in Markdown::

    ---
    name: visual_style
    description: What it is for and when it applies (one line, shown to the agent).
    load: always
    ---
    # The instructions …

- name: the folder's name (lowercase letters, digits, _ and -).
- load: ``always`` puts the instructions in the agent's instructions from the start;
  ``on_demand`` (the default) lists the skill by name and description, and the agent loads it
  with the ``use_skill`` tool when it applies.
- Other front-matter keys are allowed and ignored.

``tres/ui/build_option_graph.py`` builds an agent's skills into the page wherever its script says
``/*__SKILLS:agents/<agent>/skills__*/null``; ``agents/core/js/loop.js`` then puts them in the
agent's instructions or behind ``use_skill``.
"""
from __future__ import annotations

import re
from pathlib import Path

NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
LOADS = ("always", "on_demand")


def parse_skill(path: Path) -> dict:
    """One SKILL.md -> {name, description, load, body}; ValueError saying what is wrong."""
    text = path.read_text()
    where = f"{path.parent.name}/{path.name}"
    m = re.match(r"\A---[ \t]*\n(.*?)\n---[ \t]*\n(.*)\Z", text, re.S)
    if not m:
        raise ValueError(f"{where}: must start with a front-matter block between --- lines")
    meta = {}
    for line in m.group(1).splitlines():
        if not line.strip():
            continue
        key, sep, value = line.partition(":")
        if not sep:
            raise ValueError(f"{where}: front-matter line {line!r} is not 'key: value'")
        meta[key.strip()] = value.strip().strip("'\"")
    name, description = meta.get("name", ""), meta.get("description", "")
    load = meta.get("load", "on_demand") or "on_demand"
    body = m.group(2).strip()
    if not NAME_RE.match(name):
        raise ValueError(f"{where}: name must be lowercase letters, digits, _ or - (got {name!r})")
    if name != path.parent.name:
        raise ValueError(f"{where}: name {name!r} must match its folder {path.parent.name!r}")
    if not description or len(description) > 1024:
        raise ValueError(f"{where}: description is required (one line, at most 1024 characters)")
    if load not in LOADS:
        raise ValueError(f"{where}: load must be {' or '.join(LOADS)} (got {load!r})")
    if not body:
        raise ValueError(f"{where}: the instructions after the front matter are empty")
    return {"name": name, "description": description, "load": load, "body": body}


def load_skills(folder: Path) -> list[dict]:
    """Every <folder>/<name>/SKILL.md, by name ([] if the folder does not exist)."""
    if not folder.is_dir():
        return []
    return [parse_skill(f) for f in sorted(folder.glob("*/SKILL.md"))]
