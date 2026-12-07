#!/usr/bin/env python3
"""Generate docs/index.html: the TRES front end (Mission Control, the option graph, the chat).

The graph tab draws the UNO option catalogue as a clickable D3 graph. This reads only
``tres/core/uno_config_options.json`` (built by tres/core/build_option_catalog.py), so the
catalogue stays the single source of truth, and fills the template ``tres/ui/frontend.html``
(the graph data goes where ``tres/ui/js/option_graph.js`` says ``/*__GRAPH_DATA__*/null``). Each ``<script src="…"></script>`` naming a
file in ``tres/ui/js/`` or ``agents/`` is replaced by that file's text, and each
``/*__PROMPT:<path>__*/null`` by that file (an agent's instructions) as a string, and each
``/*__SKILLS:<folder>__*/null`` by the agent's skills (agents/core/skills.py), and each
``__SVG:<path>__`` by that picture as a data URI, so the page stays one file. It loads D3 from ``docs/vendor/d3.min.js`` and needs no server. Run from the repo root:

    python -m tres.ui.build_frontend

The graph:

* **Nodes** -- options (140), solver states (16), problem features (4) and relations (64,
  one node per relation so a rule over several options is not drawn as pairwise edges).
* **Edges** point from a dependency to what depends on it:
  ``reads``   a leaf of an option's ``active_when`` (UNO reads the option only then);
  ``effective`` a leaf of its ``effective_when`` (its value takes effect only then);
  ``defines`` a leaf of a solver state's expression;
  ``rel-in`` / ``rel-out`` a relation's ``when`` leaves / the options it targets.
  Each edge is tagged ``via``: ``direct`` (an option or feature leaf), ``state`` (a solver-state
  leaf; shown when solver states are drawn as nodes) or ``expanded`` (what a solver-state leaf
  stands for, expanded down to options and features; shown when they are not).
* **Layer** -- longest dependency path from the roots, for the vertical layout.

Stdlib only.
"""
from __future__ import annotations

import json
import os
import re
import sys
from collections import defaultdict
from pathlib import Path
from urllib.parse import quote

from agents.core.skills import load_skills
from tres.core.build_option_docs import render
from tres.core.search_space import CATALOG_PATH, load_catalog
from tres.core.utils import REPO_ROOT

TEMPLATE = Path(__file__).with_name("frontend.html")
JS_DIR = Path(__file__).with_name("js")
AGENTS_DIR = REPO_ROOT / "agents"
OUT = REPO_ROOT / "docs" / "index.html"
PLACEHOLDER = "/*__GRAPH_DATA__*/null"
# scripts inlined into the page: the page's own (js/…) and the agents' (../../agents/…)
SCRIPT_TAG = re.compile(r'<script src="((?:js/|\.\./\.\./agents/)[\w./-]+\.js)"></script>')
PROMPT_TAG = re.compile(r"/\*__PROMPT:([\w./-]+)__\*/null")      # an agent's instructions, by repo path
SKILLS_TAG = re.compile(r"/\*__SKILLS:([\w./-]+)__\*/null")      # an agent's skills folder, by repo path
SVG_TAG = re.compile(r"__SVG:([\w./-]+\.svg)__")                  # a picture, by repo path
LOGOS_DIR = REPO_ROOT / "logos"
UNO_GITHUB = "https://github.com/cvanaret/Uno"

# Option kind -> colour class. A node-link graph puts any two nodes side by side, so node colour
# is held to three classes (the validated all-pairs cap); the exact kind is in tooltip + panel.
KIND_CLASS = {"ingredient": "ingredient", "solver": "discrete", "categorical": "discrete",
              "boolean": "discrete", "string": "discrete", "double": "numeric", "integer": "numeric"}

SRC_RE = re.compile(r"^((?:uno|unotest|bindings|interfaces|docs)/[^:\s]+)(?::(\d+)[\d,\-]*)?$")
GIT_RE = re.compile(r"^git ([0-9a-f]{7,40})\b")


# --------------------------------------------------------------------------- #
# Expressions
# --------------------------------------------------------------------------- #
def node_id(kind: str, name: str) -> str:
    return {"option": name, "state": f"state:{name}", "feature": f"feat:{name}",
            "relation": f"rel:{name}"}[kind]


def leaves(expr, negated: bool = False) -> list[tuple[str, str, str]]:
    """Every leaf of an expression as (kind, name, text); kind is option / state / feature."""
    if not expr:
        return []
    if "all" in expr or "any" in expr:
        return [lf for e in expr.get("all", expr.get("any", [])) for lf in leaves(e, negated)]
    if "not" in expr:
        return leaves(expr["not"], not negated)
    text = render(expr, top=False)
    if negated:                                   # a negated "¬x" leaf reads as "x", not "¬¬x"
        text = text[1:] if text.startswith("¬") else "¬" + text
    for kind in ("state", "feature", "option"):
        if kind in expr:
            return [(kind, expr[kind], text)]
    raise ValueError(f"bad expression {expr!r}")


def expand(state: str, states: dict, seen=frozenset()) -> set[tuple[str, str]]:
    """The option / feature leaves a solver state stands for, through nested solver states."""
    if state in seen:
        return set()
    out = set()
    for kind, name, _ in leaves(states[state]["expr"]):
        if kind == "state":
            out |= expand(name, states, seen | {state})
        else:
            out.add((kind, name))
    return out


# --------------------------------------------------------------------------- #
# Evidence links
# --------------------------------------------------------------------------- #
def evidence(refs, uno_commit: str | None) -> list[dict]:
    """Source references -> {text, href?}: UNO source at the probed commit, UNO commits, TRES files."""
    out = []
    for ref in refs or []:
        item = {"text": ref}
        path = ref.split(":")[0]
        if (REPO_ROOT / path).is_file():
            item["href"] = os.path.relpath(REPO_ROOT / path, OUT.parent)
        elif (m := GIT_RE.match(ref)):
            item["href"] = f"{UNO_GITHUB}/commit/{m.group(1)}"
        elif uno_commit and (m := SRC_RE.match(ref)):
            item["href"] = f"{UNO_GITHUB}/blob/{uno_commit}/{m.group(1)}" + (
                f"#L{m.group(2)}" if m.group(2) else "")
        out.append(item)
    return out


# --------------------------------------------------------------------------- #
# Graph
# --------------------------------------------------------------------------- #
def uno_commit(cat: dict) -> str | None:
    """The UNO commit the catalogue was built from (``git describe`` of the probed source)."""
    describe = (cat.get("source", {}).get("uno_source", {}) or {}).get("describe") or ""
    return m.group(1) if (m := re.search(r"g([0-9a-f]{7,40})$", describe)) else None


def build_graph(cat: dict) -> dict:
    opts, states, feats = cat["options"], cat["solver_states"], cat["problem_features"]
    primary = cat["uno_version"]
    commit = uno_commit(cat)

    nodes: dict[str, dict] = {}
    for name, o in opts.items():
        special = o.get("special_values") or {}
        nodes[name] = {
            "id": name, "label": name, "type": "option", "kind": o["kind"],
            "cls": KIND_CLASS.get(o["kind"], "numeric"), "group": o.get("group"),
            "role": o.get("role"), "default": None if o.get("default") is None else str(o["default"]),
            "default_source": o.get("default_source"),
            "defaults_by_version": o.get("defaults_by_version") or {},
            "values": [str(v) for v in (o.get("values") or [])],
            "availability": o.get("availability", []), "primary": primary in o.get("availability", []),
            "desc": o.get("description") or "", "note": o.get("note") or "",
            "special": [f"{k} = {v}" for k, v in special.items()],
            "active": render(o.get("active_when")),
            "effective": render(o["effective_when"]) if o.get("effective_when") is not None else None,
            "evidence": evidence(o.get("evidence"), commit),
        }
    for name, c in states.items():
        nodes[node_id("state", name)] = {
            "id": node_id("state", name), "label": name, "type": "state",
            "def": render(c["expr"]), "desc": c.get("doc") or "",
            "evidence": evidence(c.get("ref"), commit)}
    for name, desc in feats.items():
        nodes[node_id("feature", name)] = {
            "id": node_id("feature", name), "label": name, "type": "feature", "desc": desc}

    edges: dict[tuple, dict] = {}

    def add_edge(src: str, dst: str, etype: str, via: str, text: str, rel_kind=None):
        if src not in nodes or dst not in nodes:
            raise KeyError(f"edge {src} -> {dst} ({etype}): unknown endpoint")
        key = (src, dst, etype, via)
        e = edges.setdefault(key, {"source": src, "target": dst, "type": etype, "via": via,
                                   "text": [], **({"rkind": rel_kind} if rel_kind else {})})
        if text and text not in e["text"]:
            e["text"].append(text)

    def add_expr_edges(expr, dst: str, etype: str, rel_kind=None):
        """Edges from an expression's leaves to dst, plus the solver-state-expanded alternatives."""
        direct, expanded = set(), {}
        for kind, name, text in leaves(expr):
            if kind == "state":
                add_edge(node_id(kind, name), dst, etype, "state", text, rel_kind)
                for k2, n2 in sorted(expand(name, states)):   # sorted: stable output
                    expanded.setdefault((k2, n2), []).append(f"via {name}")
            else:
                direct.add((kind, name))
                add_edge(node_id(kind, name), dst, etype, "direct", text, rel_kind)
        for (kind, name), texts in expanded.items():
            if (kind, name) not in direct:
                add_edge(node_id(kind, name), dst, etype, "expanded", ", ".join(sorted(set(texts))),
                         rel_kind)

    for name, o in opts.items():
        add_expr_edges(o.get("active_when"), name, "reads")
        add_expr_edges(o.get("effective_when"), name, "effective")
    for name, s in states.items():
        for kind, leaf, text in leaves(s["expr"]):
            add_edge(node_id(kind, leaf), node_id("state", name), "defines", "direct", text)

    for r in cat["relations"]:
        rid = node_id("relation", r["id"])
        details = []
        if isinstance(r.get("sets"), dict):
            details += [f"{k} = {v}" for k, v in r["sets"].items()]
        for key in ("expr", "needs", "message", "reason", "docs_quote"):
            if r.get(key):
                details.append(f"{key}: {r[key]}")
        if r["kind"] == "renamed":
            details.append(f"{', '.join(r['old'])} → {', '.join(r['new'])} "
                           f"({r.get('from_version')} → {r.get('to_version')})")
        nodes[rid] = {
            "id": rid, "label": r["id"], "type": "relation", "rkind": r["kind"],
            "when": render(r["when"]) if r.get("when") else None,
            "status": r.get("status"), "observed_on": r.get("observed_on"),
            "note": r.get("note") or "", "details": details,
            "evidence": evidence(r.get("ref"), commit)}
        if r.get("when"):
            add_expr_edges(r["when"], rid, "rel-in", r["kind"])
        sources = ([r["source"]] if r.get("source") else []) + list(r.get("old") or [])
        targets = (list(r["sets"]) if isinstance(r.get("sets"), dict) else []) + \
            list(r.get("options") or []) + list(r.get("targets") or []) + list(r.get("new") or [])
        for s in sources:
            if s in opts:
                add_edge(s, rid, "rel-in", "direct", "", r["kind"])
        for t in targets:
            if t in opts:      # some rewrites target internal choices ("subproblem solver")
                add_edge(rid, t, "rel-out", "direct", "", r["kind"])

    # layer = longest path over dependency edges drawn with solver states as nodes; cycle-guarded
    preds = defaultdict(set)
    for e in edges.values():
        if e["type"] in ("reads", "effective", "defines") and e["via"] != "expanded":
            preds[e["target"]].add(e["source"])
    layer: dict[str, int] = {}

    def depth(n: str, stack=frozenset()) -> int:
        if n in layer:
            return layer[n]
        ps = [p for p in preds[n] if p not in stack]
        d = 1 + max((depth(p, stack | {n}) for p in ps), default=-1)
        layer[n] = d
        return d

    for n in nodes:
        if nodes[n]["type"] != "relation":
            nodes[n]["layer"] = depth(n)
    for n, node in nodes.items():       # a relation sits one layer below its deepest input
        if node["type"] == "relation":
            ins = [nodes[e["source"]].get("layer", 0) for e in edges.values()
                   if e["target"] == n and e["via"] != "expanded"]
            node["layer"] = 1 + max(ins, default=0)

    for e in edges.values():
        e["text"] = "; ".join(e["text"])
    return {
        "meta": {"uno_version": primary, "uno_commit": commit, "uno_github": UNO_GITHUB,
                 "versions": sorted(cat.get("versions", {})),
                 "catalogue": os.path.relpath(CATALOG_PATH, REPO_ROOT)},
        "nodes": list(nodes.values()), "edges": list(edges.values()),
    }


def _repo_file(path: Path) -> Path:
    """path, resolved, if it is a file inside the repository (else ValueError)."""
    f = path.resolve()
    if REPO_ROOT not in f.parents or not f.is_file():
        raise ValueError(f"{path} is not a file in the repository")
    return f


def inline_scripts(template: str) -> str:
    """Replace each <script src="js/…"> or <script src="../../agents/…"> with the file's text."""
    def sub(m: re.Match) -> str:
        f = _repo_file(TEMPLATE.parent / m.group(1))
        text = f.read_text()
        if re.search(r"</script", text, re.I):
            raise ValueError(f"{m.group(1)} contains '</script' and cannot be inlined")
        return f"<script>\n// ---- {f.relative_to(REPO_ROOT)} ----\n{text}</script>"
    return SCRIPT_TAG.sub(sub, template)


def inline_prompts(page: str) -> str:
    """Replace each /*__PROMPT:<repo path>__*/null with that file's text as a JS string, and each
    /*__SKILLS:<repo folder>__*/null with the skills found there, as a JS array."""
    def prompt(m: re.Match) -> str:
        text = _repo_file(REPO_ROOT / m.group(1)).read_text()
        return json.dumps(text, ensure_ascii=False).replace("</", "<\\/")

    def skills(m: re.Match) -> str:
        folder = (REPO_ROOT / m.group(1)).resolve()
        if REPO_ROOT not in folder.parents:
            raise ValueError(f"{m.group(1)} is not a folder in the repository")
        return json.dumps(load_skills(folder), ensure_ascii=False).replace("</", "<\\/")
    return SKILLS_TAG.sub(skills, PROMPT_TAG.sub(prompt, page))


def inline_pictures(page: str) -> str:
    """Replace each __SVG:<repo path>__ with that picture as a data URI (its < > " # % encoded, so it
    can stand in quotes in the page's style sheet)."""
    return SVG_TAG.sub(lambda m: "data:image/svg+xml," + quote(_repo_file(REPO_ROOT / m.group(1)).read_text(), safe=" !$&()*+,-./:;=?@_~"), page)


def main() -> int:
    graph = build_graph(load_catalog())
    data = json.dumps(graph, ensure_ascii=False, separators=(",", ":")).replace("</", "<\\/")
    try:
        page = inline_pictures(inline_prompts(inline_scripts(TEMPLATE.read_text())))
    except (OSError, ValueError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    if page.count(PLACEHOLDER) != 1:
        print(f"error: the page's scripts must contain {PLACEHOLDER!r} exactly once", file=sys.stderr)
        return 1
    OUT.write_text(page.replace(PLACEHOLDER, data, 1))

    count = defaultdict(int)
    for n in graph["nodes"]:
        count[n["type"]] += 1
    ecount = defaultdict(int)
    for e in graph["edges"]:
        ecount[f"{e['type']}/{e['via']}"] += 1
    print(f"wrote {OUT.relative_to(REPO_ROOT)}: "
          + ", ".join(f"{v} {k}s" for k, v in count.items()) + f"; {len(graph['edges'])} edges ("
          + ", ".join(f"{k} {v}" for k, v in sorted(ecount.items())) + ")")
    return 0


if __name__ == "__main__":
    sys.exit(main())
