"""TRES core: run UNO solver configurations and rank them (runner, UNO driver,
search space, option catalogue).

Re-exports are lazy (PEP 562) so that `python -m tres.core.uno_runner` / `python -m tres.core.run_batch`
do not import their submodule twice (which would emit a runpy RuntimeWarning), while
`from tres.core import run_uno` still works.
"""

# Map each lazily re-exported name to the submodule that defines it.
_LAZY = {
    "run_uno": "uno_runner",
    "UnoResult": "uno_runner",
    "DEFAULT_TIME_LIMIT": "uno_runner",
    "select_uno_bin": "utils",
    "load_problem_set": "problem_sets",
    "all_configs": "search_space",
    "validate_config": "search_space",
    "match_preset": "search_space",
    "deferred_relation": "search_space",
    "load_configs": "run_batch",
    "run_configs": "run_batch",
    "write_report": "run_batch",
}

__all__ = list(_LAZY)


def __getattr__(name):
    module = _LAZY.get(name)
    if module is not None:
        import importlib
        return getattr(importlib.import_module(f".{module}", __name__), name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
