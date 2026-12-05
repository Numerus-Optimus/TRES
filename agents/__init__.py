"""TRES agents: LLM agents that work alongside the TRES pages. One folder per agent, plus a core.

  agents/core/          what every agent reuses (no human-facing parts)
    js/loop.js          createAgent(definition): ask the model, run its tool calls, repeat;
                        history, the local helper's token and model-API setup, tours
    js/adapters/        openai_compat.js (the model API, through tres/ui/serve.py); fake.js (checks)
    probe_lab_api.py    python -m agents.core.probe_lab_api: what a model API supports
    tests/              its checks (run by python -m tres.ui.tests.run)
  agents/graph_agent/   the first agent: explains UNO's options on the option graph and drives it
    tools.js            its definition: tools, instructions + node index, context, chip summaries
    prompt.md           its instructions
    tests/pages/        its checks

What humans use directly stays in tres/ui/: the pages, the local server (python -m tres.ui.serve),
the chat panel and the settings. A page loads an agent by listing its scripts; the generator
(tres/ui/build_option_graph.py) inlines them, so the page stays one file.
"""
