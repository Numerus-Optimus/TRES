"""Checks for agents/core/skills.py: reading SKILL.md files, and the graph agent's own skills
(python -m agents.core.tests.check_skills)."""
from __future__ import annotations

import tempfile
from pathlib import Path

from agents.core.skills import load_skills, parse_skill
from tres.core.utils import REPO_ROOT
from tres.ui.tests.common import Checks, main_for


def write(root: Path, name: str, text: str) -> Path:
    (root / name).mkdir(parents=True, exist_ok=True)
    f = root / name / "SKILL.md"
    f.write_text(text)
    return f


def error_of(f: Path) -> str:
    try:
        parse_skill(f)
        return ""
    except ValueError as e:
        return str(e)


def run(ctx) -> Checks:
    c = Checks("skills")
    with tempfile.TemporaryDirectory(prefix="tres-skills-") as tmp:
        root = Path(tmp)
        ok = write(root, "keep_tidy", "---\nname: keep_tidy\ndescription: Keep things tidy: when moving.\nload: on_demand\n"
                                      "license: MIT\n---\n# Tidy\n\nRule one.\n")
        sk = parse_skill(ok)
        c("a skill is read", sk == {"name": "keep_tidy", "description": "Keep things tidy: when moving.",
                                     "load": "on_demand", "body": "# Tidy\n\nRule one."}, sk)
        d = write(root, "plain", "---\nname: plain\ndescription: \"Quoted text.\"\n---\nBody.\n")
        c("load defaults to on_demand; quotes stripped", parse_skill(d)["load"] == "on_demand"
          and parse_skill(d)["description"] == "Quoted text.")
        bad = {
            "no front matter": ("nofm", "# Just text\n", "front-matter"),
            "no description": ("nodesc", "---\nname: nodesc\n---\nBody\n", "description is required"),
            "name not the folder's": ("folder_a", "---\nname: other\ndescription: d\n---\nBody\n", "must match its folder"),
            "bad name": ("Bad Name", "---\nname: Bad Name\ndescription: d\n---\nBody\n", "lowercase"),
            "bad load": ("badload", "---\nname: badload\ndescription: d\nload: sometimes\n---\nBody\n", "load must be"),
            "empty body": ("nobody", "---\nname: nobody\ndescription: d\n---\n\n", "empty"),
            "line without a colon": ("nocolon", "---\nname: nocolon\ndescription d\n---\nBody\n", "is not 'key: value'"),
        }
        for label, (folder, text, want) in bad.items():
            e = error_of(write(root, folder, text))
            c(f"refused: {label}", want in e, e)
        c("a missing skills folder is no skills", load_skills(root / "none") == [])

    skills = load_skills(REPO_ROOT / "agents" / "graph_agent" / "skills")
    vs = next((s for s in skills if s["name"] == "visual_style"), None)
    c("graph_agent has the visual_style skill, always on", vs is not None and vs["load"] == "always"
      and "Keep the structure" in vs["body"] and "reorder" in vs["body"], [s["name"] for s in skills])
    return c


if __name__ == "__main__":
    main_for(run)
