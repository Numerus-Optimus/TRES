# TRES
Thorough Ranking of Every Strategy — exhaustively benchmarks 200+ Uno solver configurations across the full CUTEst set and ranks them by performance.

## Background

UNO, the [Unified Nonlinear Optimizer](https://github.com/cvanaret/Uno), breaks optimization methods into a set of common building blocks that interact with one another, such as constraint reformulation, step computation, and globalization. These strategies can be combined at run time in many ways, yet only a few combinations, shipped as UNO `presets` (`filtersqp`, `ipopt`, `funnelsqp`, `filterslp`), have been studied. TRES runs **every** combination of UNO's six strategy ingredients over a benchmark problem set and ranks them.

<p align="center">
   <img src="wheel.png" alt="Uno's wheel of strategies" width="40%" />
</p>

The six ingredients and their values (`tres/core/uno_search_space.json`) give 1 × 2 × 5 × 3 × 2 × 4 = **240** combinations. UNO 2.9.3 does not yet implement `interior_point` + `TR` (60 of them; UNO's docs say this will be resolved in a later version), so TRES records those as *deferred* and runs the other **180**.

## Usage

Requires Python ≥ 3.9 (standard library only) and a UNO `uno_ampl` binary (default: UNO 2.9.3; override with `--uno-bin` or `$UNO_AMPL_BIN`).

Run the commands from the repository root, or install TRES in editable mode (`pip install -e .`) to import `tres` from anywhere. It finds its data (`docs/`, `problems/`, the catalogue) from this checkout, so install it editable, not as a copy. Relative paths such as `--problems problems/sets/…` are still taken from the current directory.

```bash
# Brute force: every combination over a problem set, then rank
python -m tres.core.run --problems problems/sets/hs_model_all.json --all

# A given set of configs (JSON: list of option dicts, or {label: options})
python -m tres.core.run --problems problems/sets/cute_all.json --configs my_configs.json

# Preview what would run, without solving
python -m tres.core.run --problems problems/sets/cute_all.json --all --dry-run

# One solve
python -m tres.core.uno_runner problems/HS_model/hs071.nl --preset ipopt
```

Each run writes `results/<name>/`:
- `run.json`: what was run.
- `solves.csv`: one row per solve.
- `summary.csv`: one row per config, ranked.
- `ranking.md`: the ranking table.

Ranking is by reliability (fraction solved to a feasible KKT point), then cumulative time. A stopped run resumes when you pass the same `--out` directory. Options: `python -m tres.core.run --help`.

## Problem sets

Definitions live in `problems/sets/*.json`, and `problems/CUTE/summary.csv` lists every CUTE problem with its size, classification and best known objective. The model files themselves are kept locally and are not committed:
- `cute_all` (727 COCONUT Library2 CUTE problems);
- `cute_uno_subset` (UNO's 425-problem benchmark subset);
- `hs_model_all` (121 Hock–Schittkowski problems, Vanderbei's AMPL models).

The scripts that scrape the CUTE models and translate them from AMPL `.mod` to `.nl` are kept locally too and are not committed.

## UNO option catalogue

`tres/core/uno_config_options.json` lists every UNO run-time option, which UNO versions have it, and how options depend on each other. The tables [`docs/uno_options_categorical.md`](docs/uno_options_categorical.md) and [`docs/uno_options_continuous.md`](docs/uno_options_continuous.md) are generated from it.

### Option graph

[`docs/uno_options_graph.html`](docs/uno_options_graph.html) draws the catalogue as a clickable graph: which options UNO reads only when other options, solver states (what UNO builds internally, worked out from the options and the problem, e.g. `FUNNEL` = the funnel method is built) or problem features hold, plus the relations between options (presets, rewrites, invalid combinations, …). Click a node to see everything it depends on and everything that depends on it, with links to the UNO source lines behind each rule. By default it is laid out as a left-to-right tree: the problem features have the first column to themselves, the other sources (ingredients and other options nothing depends on) sit together in the second, and every other node one step past its deepest dependency. Within a column, nodes run from the top by group (solver states, ingredients, discrete options, numeric options), alphabetically within each group. A top-down tree and a force layout are in the Layout menu. Open the file in a browser; it needs no server or internet (D3 is in `docs/vendor/`). After rebuilding the catalogue, regenerate it with `python -m tres.ui.build_option_graph`.

#### Chatting with the graph (optional)

Served by a small local helper, the graph gets a **chat** docked along its bottom: an agent that explains options and drives the graph for you. Drag the chat's top edge to resize it, or fold it with ▾; the node details stay in the side panel. It can highlight nodes (as a click does, or just a chain, numbered step by step), lay a group out beside the node it explains, pin notes and captions, change filters and layouts, and undo all of it. It sees your clicks, so "why is this one here?" refers to what you are looking at. Clicking or changing the view while it animates stops it. It answers from the catalogue, and when asked about the code, from UNO's source at the commit the catalogue was built from, citing `path:line`.

```bash
export TRES_UNO_SRC=/path/to/Uno            # a full clone of UNO (its checked-out branch does not matter)
read -rs TRES_LLM_KEY && export TRES_LLM_KEY  # your ID for the model API (typed, not shown, not in history)
python -m tres.ui.serve                     # prints http://127.0.0.1:8765/?token=…  (--open opens it)
```

The model API is any OpenAI-compatible API (e.g. your lab's). Give its base URL, the part before `/chat/completions`, in a local file that git ignores, so a lab's address is never published:

```bash
cp tres/ui/settings.local.example.json tres/ui/settings.local.json   # then edit llm_base_url
```

or in `TRES_LLM_BASE_URL`, which wins over the file. A base given without its `/v1` is completed when only `{base}/v1/models` answers. The chat's model menu lists the API's chat models. Your ID only ever goes in `TRES_LLM_KEY`, never in a file in the repository.

- **Runs on your machine only.** The helper (Python standard library) listens on 127.0.0.1 only.
- **Protected by a session token.** Every request needs the token in the URL it prints, so other web pages in your browser cannot use it.
- **Read-only.** It reads UNO with git at one commit and never writes anything.
- **Your key stays in the helper.** It adds the key to the requests it forwards, and never sends it to the page or logs it.
- **What the model API receives:** your messages, a summary of your recent clicks, a compact index of the graph's nodes (about 6k tokens per request), and the results of the agent's tool calls (catalogue entries and excerpts of UNO's source, which is MIT-licensed).
- **Without the model API:** without `TRES_LLM_KEY` or a base URL the graph and the UNO tools still work, and the chat says what is missing. Without `TRES_UNO_SRC` the agent cannot read the code.

Each answer ends with its token count. **Export** saves a conversation as JSON. **Tour…** replays the graph actions of an exported conversation, one step at a time, as a walkthrough for someone else.

To check what the API supports (model list; whether streaming and tool calls work per model family), run `python -m tres.ui.probe_lab_api`. It uses the same variables and never prints the key.

The page, helper and agent have their own checks, which call no real model: `python -m tres.ui.tests.run`. They need Google Chrome or Chromium for the browser part; set `TRES_UNO_SRC` to include one read of the real clone.

## References
* [Vanaret & Leyffer. Implementing a unified solver for nonlinearly constrained optimization. MPC (2026)](https://link.springer.com/article/10.1007/s12532-026-00310-9)
* [Uno, a unified solver for nonlinearly constrained optimization](https://unosolver.readthedocs.io/en/latest/)
* Gould & Toint. Nonlinear programming without a penalty function or a filter. Math. Program. (2010): the trust-funnel method behind UNO's `funnel_method`.

*From an idea by Nick Gould, who asked Sven whether he had explored all configurations.*
