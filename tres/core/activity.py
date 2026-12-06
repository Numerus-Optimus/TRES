"""When UNO reads an option, and whether its value takes effect (plans/build_options.md).

The option catalogue (uno_config_options.json) says, for each option, when UNO reads it
(`active_when`) and when its value takes effect (`effective_when`), as expressions over options,
problem features and solver states (what UNO builds, derived from options and features). Here:

  evaluate(expr, assignment, states, features)   three-valued: True, False, None (unknown)
  support(expr, states)                          the options an expression reads
  Activity(catalog, version).status(option, config)
      whether UNO ignores `option` in a configuration (option -> value). A configuration's
      effective values are its own, then its preset's (the catalogue's `sets` relations), then the
      catalogue's defaults. Without a preset UNO picks one itself, ipopt or filtersqp by the
      problem's size (Presets.cpp, pick_auto_preset), so the option is ignored only if it is under
      both. Problem features stay unknown: the answer is False (ignored), True (read and in
      effect) or None (it depends on the problem). Unknown never counts as ignored.
  Activity.constraints / check(constraint, config)
      the catalogue's numeric constraints that can be read mechanically ("TR_radius > 0",
      "0 < LS_backtracking_ratio < 1", the unsigned integers); the others are listed unchecked.

Stdlib only; imports nothing that runs UNO (the helper uses it for every Build dry run).
"""
from __future__ import annotations

import json
import re
from pathlib import Path

CATALOG = Path(__file__).resolve().parent / "uno_config_options.json"
AUTO_PRESETS = ("ipopt", "filtersqp")      # UNO's choice when no preset is given (Presets.cpp)


def _num(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def evaluate(expr, assignment: dict, states: dict, features: dict | None = None):
    """Three-valued evaluation of an expression: True / False / None (unknown)."""
    if expr is None:
        return True
    if "all" in expr:
        vals = [evaluate(e, assignment, states, features) for e in expr["all"]]
        return False if False in vals else (None if None in vals else True)
    if "any" in expr:
        vals = [evaluate(e, assignment, states, features) for e in expr["any"]]
        return True if True in vals else (None if None in vals else False)
    if "not" in expr:
        v = evaluate(expr["not"], assignment, states, features)
        return None if v is None else not v
    if "state" in expr:
        return evaluate(states[expr["state"]]["expr"], assignment, states, features)
    if "feature" in expr:
        if features is None or expr["feature"] not in features:
            return None
        return features[expr["feature"]] == expr["is"]
    if "option" in expr:
        if expr["option"] not in assignment:
            return None
        val = assignment[expr["option"]]
        if "in" in expr:
            return str(val) in [str(v) for v in expr["in"]]
        op, ref = expr["cmp"], expr["value"]
        x = _num(val)
        return None if x is None else {"<": x < ref, "<=": x <= ref, ">": x > ref,
                                       ">=": x >= ref, "==": x == ref}[op]
    raise ValueError(f"bad expression {expr!r}")


def support(expr, states: dict, _seen: frozenset = frozenset()) -> frozenset:
    """The options an expression reads (solver states expanded)."""
    if expr is None:
        return frozenset()
    out: set = set()
    for k in ("all", "any"):
        for e in expr.get(k, []):
            out |= support(e, states, _seen)
    if "not" in expr:
        out |= support(expr["not"], states, _seen)
    if "state" in expr and expr["state"] not in _seen:
        out |= support(states[expr["state"]]["expr"], states, _seen | {expr["state"]})
    if "option" in expr:
        out.add(expr["option"])
    return frozenset(out)


_CMP_RE = re.compile(r"\s*(<=|>=|==|<|>)\s*")
_OPS = {"<": lambda a, b: a < b, "<=": lambda a, b: a <= b, ">": lambda a, b: a > b,
        ">=": lambda a, b: a >= b, "==": lambda a, b: a == b}


class Constraint:
    """One constraint relation of the catalogue, as comparisons between options and numbers."""

    def __init__(self, rel: dict, chains: list):
        self.id, self.text = rel["id"], rel.get("expr") or ""
        self.enforced = bool(rel.get("enforced"))
        self.when = rel.get("when")
        self.options = set(rel.get("options") or [])
        self.chains = chains                     # [(left, op, right)], each an option name or a float

    def __repr__(self):
        return f"Constraint({self.id}: {self.text})"


def parse_constraints(catalog: dict) -> tuple[list, list]:
    """The constraints that can be checked, and the ids of those that cannot (their expression is
    prose, e.g. "(unless max_steps = 0)")."""
    ok, unchecked = [], []
    for rel in catalog.get("relations", []):
        if rel.get("kind") != "constraint":
            continue
        if rel["id"] == "c_unsigned":            # "integer options read as unsigned must be >= 0"
            ok.append(Constraint(rel, [(o, ">=", 0.0) for o in rel.get("options") or []]))
            continue
        chains = []
        for part in (rel.get("expr") or "").split(";"):
            part = part.strip()
            if not part:
                continue
            toks = _CMP_RE.split(part)
            if "(" in part or len(toks) < 3 or len(toks) % 2 == 0:
                chains = None
                break
            terms = []
            for t in toks[0::2]:
                x = _num(t)
                if x is None and not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", t.strip()):
                    terms = None
                    break
                terms.append(x if x is not None else t.strip())
            if terms is None:
                chains = None
                break
            chains += [(terms[i], toks[2 * i + 1], terms[i + 1]) for i in range(len(terms) - 1)]
        (ok.append(Constraint(rel, chains)) if chains else unchecked.append(rel["id"]))
    return ok, unchecked


class Activity:
    """A UNO version's options: their effective values in a configuration, whether UNO ignores
    them, and the catalogue's constraints."""

    def __init__(self, catalog: dict | None = None, version: str | None = None):
        cat = catalog if catalog is not None else json.loads(CATALOG.read_text())
        self.cat = cat
        self.version = version or cat.get("uno_version")
        self.options = cat["options"]
        self.states = cat["solver_states"]
        self.defaults = {}
        for name, m in self.options.items():
            d = (m.get("defaults_by_version") or {}).get(self.version, m.get("default"))
            if d is not None:
                self.defaults[name] = d
        self.preset_sets = {}
        for r in cat.get("relations", []):
            if r.get("kind") == "sets" and (r.get("when") or {}).get("option") == "preset":
                for p in r["when"].get("in", []):
                    self.preset_sets[p] = r.get("sets") or {}
        self.constraints, self.unchecked = parse_constraints(cat)
        self._support: dict = {}
        self._memo: dict = {}

    def support_of(self, option: str) -> frozenset:
        s = self._support.get(option)
        if s is None:
            m = self.options.get(option) or {}
            s = self._support[option] = support(m.get("active_when"), self.states) | support(m.get("effective_when"), self.states)
        return s

    def self_ref(self, option: str) -> bool:
        """Its own value decides whether it takes effect (merging must keep a value for it)."""
        return option in self.support_of(option)

    def presets_of(self, config: dict) -> tuple:
        p = config.get("preset")
        return (p,) if p and p != "auto" else AUTO_PRESETS

    def assignment(self, config: dict, preset: str | None) -> dict:
        """The effective values: the configuration's, over its preset's, over the defaults."""
        out = dict(self.defaults)
        out.update(self.preset_sets.get(preset) or {})
        out.update({k: v for k, v in config.items() if k != "preset"})
        if preset:
            out["preset"] = preset
        return out

    def status(self, option: str, config: dict) -> tuple:
        """(False, "not read" | "no effect") when UNO ignores the option in this configuration,
        (True, None) when it is read and in effect, (None, None) when that depends on the problem."""
        meta = self.options.get(option)
        if meta is None:
            return None, None
        a, e = meta.get("active_when"), meta.get("effective_when")
        if a is None and e is None:
            return True, None
        presets = self.presets_of(config)
        key = (option, presets, tuple((k, str(config.get(k))) for k in sorted(self.support_of(option))))
        hit = self._memo.get(key)
        if hit is not None:
            return hit
        results = []
        for p in presets:
            asg = self.assignment(config, p)
            ra = evaluate(a, asg, self.states)
            re_ = evaluate(e, asg, self.states) if e is not None else True
            if ra is False:
                results.append((False, "not read"))
            elif re_ is False:
                results.append((False, "no effect"))
            elif ra is True and re_ is True:
                results.append((True, None))
            else:
                results.append((None, None))
        if all(r[0] is False for r in results):
            hit = results[0]
        elif all(r[0] is True for r in results):
            hit = (True, None)
        else:
            hit = (None, None)
        self._memo[key] = hit
        return hit

    def check(self, c: Constraint, config: dict) -> tuple:
        """(holds, applies) for a constraint in a configuration, each True / False / None, over
        UNO's possible presets (it fails only if it fails under every one)."""
        outs = []
        for p in self.presets_of(config):
            asg = self.assignment(config, p)
            applies = evaluate(c.when, asg, self.states)
            ok = True
            for left, op, right in c.chains:
                x = left if isinstance(left, float) else _num(asg.get(left))
                y = right if isinstance(right, float) else _num(asg.get(right))
                if x is None or y is None:
                    ok = None
                    continue
                if not _OPS[op](x, y):
                    ok = False
                    break
            outs.append((ok, applies))
        holds = False if all(o[0] is False for o in outs) else (True if all(o[0] is True for o in outs) else None)
        applies = True if all(o[1] is True for o in outs) else (False if all(o[1] is False for o in outs) else None)
        return holds, applies
