"""The six-ingredient search space: validation, brute-force enumeration, deferred
combinations and preset matching.

Data comes from two files in this package:

* ``uno_search_space.json`` -- the legal values of the six ingredient options
  (1 x 2 x 5 x 3 x 2 x 4 = 240 combinations). ``all_configs()`` enumerates it.
* ``uno_config_options.json`` -- the UNO option catalogue (built by
  ``tres/core/build_option_catalog.py``). It supplies option names / values /
  per-version availability for validating non-ingredient options, the preset
  bundles (``sets`` relations) for ``match_preset``, and the ``deferred``
  relations: combinations the current UNO does not implement yet but that should
  be run once a later UNO does (today ``ipm_tr`` = interior_point + TR, refused by
  UNO 2.9.3's factory; 60 of the 240). When a probe of a newer UNO flips such a
  relation to ``status: supported``, it stops being deferred here automatically.

Stdlib only.
"""
from __future__ import annotations

import itertools
import json
import re
from functools import lru_cache
from pathlib import Path

SEARCH_SPACE_PATH = Path(__file__).with_name("uno_search_space.json")
CATALOG_PATH = Path(__file__).with_name("uno_config_options.json")

# Options consumed by the runner / interface, not by a solve's algorithm. `preset` is
# passed to run_uno separately; `time_limit` is the runner's own --time-limit.
_RESERVED = {"time_limit"}


@lru_cache(maxsize=None)
def load_search_space() -> dict:
    """Ingredient option -> list of legal values (order as in the JSON)."""
    return json.loads(SEARCH_SPACE_PATH.read_text())


@lru_cache(maxsize=None)
def load_catalog() -> dict:
    """The UNO option catalogue (schema v3)."""
    return json.loads(CATALOG_PATH.read_text())


def ingredients() -> tuple:
    return tuple(load_search_space())


# --------------------------------------------------------------------------- #
# Enumeration
# --------------------------------------------------------------------------- #
def all_configs(include_deferred: bool = True) -> list[dict]:
    """Every combination of the search space (240), in a stable order.

    With ``include_deferred=False`` the combinations matching a deferred relation
    (see :func:`deferred_relation`) are left out.
    """
    space = load_search_space()
    combos = [dict(zip(space, vals)) for vals in itertools.product(*space.values())]
    if not include_deferred:
        combos = [c for c in combos if deferred_relation(c) is None]
    return combos


# --------------------------------------------------------------------------- #
# Deferred combinations
# --------------------------------------------------------------------------- #
def _eval(expr, config: dict):
    """Three-valued evaluation of an option-only expression on a config:
    True / False / None (unknown: an option the config does not set, or a leaf
    over problem features / solver states)."""
    if "all" in expr:
        vals = [_eval(e, config) for e in expr["all"]]
        return False if False in vals else (None if None in vals else True)
    if "any" in expr:
        vals = [_eval(e, config) for e in expr["any"]]
        return True if True in vals else (None if None in vals else False)
    if "not" in expr:
        v = _eval(expr["not"], config)
        return None if v is None else not v
    if "option" in expr and "in" in expr:
        if expr["option"] not in config:
            return None
        return str(config[expr["option"]]) in [str(v) for v in expr["in"]]
    return None


def deferred_relations() -> list[dict]:
    """Catalogue relations of kind ``deferred`` still marked ``status: deferred``."""
    return [r for r in load_catalog().get("relations", [])
            if r.get("kind") == "deferred" and r.get("status", "deferred") == "deferred"]


def deferred_relation(config: dict) -> str | None:
    """Id of the first deferred relation the config definitely matches, else None.

    A config that does not set every option of the relation is not treated as
    deferred (UNO would pick its own value; if it refuses, the run shows `invalid`).
    """
    cfg = effective_ingredients(config)
    for r in deferred_relations():
        if _eval(r["when"], cfg) is True:
            return r["id"]
    return None


# --------------------------------------------------------------------------- #
# Presets
# --------------------------------------------------------------------------- #
@lru_cache(maxsize=None)
def preset_ingredients() -> dict:
    """Preset name -> its six ingredient values, from the catalogue's ``sets``
    relations (parsed from UNO's Presets.cpp)."""
    out = {}
    names = set(ingredients())
    for r in load_catalog().get("relations", []):
        when = r.get("when") or {}
        if r.get("kind") == "sets" and when.get("option") == "preset":
            for preset in when.get("in", []):
                out[preset] = {k: v for k, v in r["sets"].items() if k in names}
    return out


def effective_ingredients(config: dict) -> dict:
    """The config with a ``preset``'s ingredient values filled in under its own
    explicit options (UNO's parse order: options after preset= override it)."""
    base = dict(preset_ingredients().get(config.get("preset"), {}))
    base.update({k: v for k, v in config.items() if k != "preset"})
    return base


def match_preset(config: dict) -> str:
    """Name of the UNO preset whose six ingredients equal the config's effective
    ingredients, or ``"custom"``. Non-ingredient options are ignored."""
    eff = effective_ingredients(config)
    for name, ing in preset_ingredients().items():
        if ing and all(str(eff.get(k)) == str(v) for k, v in ing.items()):
            return name
    return "custom"


_SHORT = {"feasibility_restoration": "FR", "inequality_constrained": "IC",
          "interior_point": "IPM", "primal_dual": "pd", "merit_function": "merit",
          "fletcher_filter_method": "fletcher", "waechter_filter_method": "waechter",
          "funnel_method": "funnel"}


def short_label(config: dict) -> str | None:
    """Readable label for a config that sets exactly the six ingredients, e.g.
    ``IC.exact.primal.TR.merit`` (the single-valued constraint_relaxation_strategy is
    left out while the search space has one value), else None."""
    space = load_search_space()
    if set(config) != set(space):
        return None
    parts = [_SHORT.get(str(config[k]), str(config[k])) for k in space if len(space[k]) > 1]
    return ".".join(parts)


# --------------------------------------------------------------------------- #
# Validation
# --------------------------------------------------------------------------- #
def validate_config(config: dict, uno_version: str | None = None) -> list[str]:
    """Problems with one config (an empty list means valid).

    * ingredient options: the value must be in ``uno_search_space.json``;
    * any other option: the name must be in the catalogue and, when ``uno_version``
      is a version the catalogue covers, available in that version; options with
      an enumerated value set (solvers, categorical, boolean) must use one of them.
      For a UNO version the catalogue does not cover, names are not checked against
      availability (UNO itself rejects unknown names; the run then shows a crash).
    """
    space = load_search_space()
    catalog = load_catalog()
    opts = catalog.get("options", {})
    known_version = uno_version in catalog.get("versions", {})
    errors = []
    for key, value in config.items():
        if key in space:
            if str(value) not in [str(v) for v in space[key]]:
                errors.append(f"illegal value {value!r} for {key!r}; allowed: {space[key]}")
            continue
        if key in _RESERVED:
            errors.append(f"{key!r} is set by the runner (--time-limit), not per config")
            continue
        meta = opts.get(key)
        if meta is None:
            errors.append(f"unknown UNO option {key!r}")
            continue
        if known_version and uno_version not in meta.get("availability", []):
            errors.append(f"option {key!r} does not exist in UNO {uno_version} "
                          f"(available in: {', '.join(meta.get('availability', [])) or 'none'})")
            continue
        values = meta.get("values") or []
        if values and meta.get("kind") in ("ingredient", "solver", "categorical", "boolean"):
            if str(value) not in [str(v) for v in values]:
                errors.append(f"illegal value {value!r} for {key!r}; allowed: {values}")
        if meta.get("kind") in ("double", "integer"):
            x = _number(value)
            if x is None:
                errors.append(f"{key!r} is a number, not {value!r}")
            elif meta["kind"] == "integer" and not (x == x and abs(x) != float("inf") and float(x).is_integer()):
                errors.append(f"{key!r} is an integer, not {value!r}")
    return errors


_NUMBER = re.compile(r"^[+-]?(\d+\.?\d*|\.\d+)([eE][+-]?\d+)?$|^[+-]?inf$", re.IGNORECASE)


def _number(value) -> float | None:
    """A numeric option's value as a number (UNO reads them as text: "1e-8", "10.", "inf"), or None."""
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value) if value == value else None
    t = str(value).strip()
    return float(t) if _NUMBER.fullmatch(t) else None
