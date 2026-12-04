"""Checks for the option graph, its agent and the local helper (no real model is ever called).

  python -m tres.ui.tests.run              # every check; browser pages need google-chrome
  python -m tres.ui.tests.run --only probe # one group

Each ``check_*.py`` module has ``run(ctx) -> Checks``; ``mock_llm.py`` is an OpenAI-compatible
mock model API used by the probe, helper and chat checks.
"""
