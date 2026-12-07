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
# One command: add the work to a pool (pools/<name>/), run it here, rank it
python -m tres.core.run --problems problems/sets/hs_model_all.json --all --name hs-all
# ... the same command again resumes; --again solves everything again in a new dated round

# The batch runner of before (one results directory per run, the order fixed at the start)
python -m tres.core.run_batch --problems problems/sets/hs_model_all.json --all

# A given set of configs (JSON: list of option dicts, or {label: options})
python -m tres.core.run_batch --problems problems/sets/cute_all.json --configs my_configs.json

# Preview what would run, without solving
python -m tres.core.run_batch --problems problems/sets/cute_all.json --all --dry-run

# One solve
python -m tres.core.uno_runner problems/HS_model/hs071.nl --preset ipopt
```

Each run writes `results/<name>/`:
- `run.json`: what was run.
- `solves.csv`: one row per solve.
- `summary.csv`: one row per config, ranked.
- `ranking.md`: the ranking table.

Ranking is by reliability (fraction solved to a feasible KKT point), then cumulative time. A stopped run resumes when you pass the same `--out` directory. Options: `python -m tres.core.run_batch --help`.

## The solve pool

A pool (`python -m tres.core.pool`) holds independent solves, one problem with one configuration and its settings, that can be added at any time and reordered while runners work, on one machine or on several nodes of a cluster:

```bash
pool=pools/demo
python -m tres.core.pool init $pool --uno-bin ~/opt/uno/2.9.3-3b35ade3/bin/uno_ampl
python -m tres.core.pool add $pool --problems problems/sets/hs_model_all.json --all --tag hs
python -m tres.core.pool run $pool               # one solve per core, one thread per solve
python -m tres.core.pool first $pool --tags hs   # while it runs: put work first, park, pause, stop
python -m tres.core.pool stage $pool --tags hs   # the Queue board: hold back (unstage, move --top, rerun too)
python -m tres.core.pool status $pool            # runners, counts, rate; also events, running, tail -f, log
python -m tres.core.pool clear-runners $pool     # tidy status files left by runners of older TRES (or killed here)
python -m tres.core.pool report $pool --name hs --tags hs
```

- **Identity.** A problem is its `.nl` content (header comments aside), so the same file under two paths is solved once. A solve requested twice runs once; `--again` starts a new dated round.
- **Size.** Made for very large sets: 100 million solves take a runner or Mission Control well under 1 GB. Solves that wait are not stored but computed from the problems and configurations asked for, with a bit each for what is done; the configurations of a large request are in an SQLite file beside it; what finished is in an SQLite database that each machine makes from the result files for itself, on a local disk (`~/.tres/index`, or `/tmp/tres-<uid>/index` where home directories are shared; `TRES_INDEX_DIR` moves it). The result files stay the truth: the databases can be deleted at any time. Pools made since 2026-12-07 need this TRES or newer; older ones still work (up to about a million solves).
- **Order.** Kept as numbered versions so two people never overwrite each other's changes. Unordered work goes problem by problem. On top of that:
  - a manual order, solve by solve: the Queue board's drags, `pool move`, or `pool order export` / `import`;
  - Stage, solves held back: `pool stage` / `unstage`;
  - tiers and park rules by selector;
  - pause and stop.

  `pool rerun` runs finished solves again, each exactly, in a new round.
- **Runners** pin each solve to its own core, set `OMP_NUM_THREADS` per solve (1 by default), keep every UNO log (compressed) and each running solve's output live, and exit when nothing is runnable. A runner has helper processes that launch the solves, one for every 8 cores, so that a whole node stays busy even when each solve takes milliseconds; where UNO is on a disk that machines share (a cluster's), a runner first copies it to its machine's own disk, checks that the copy is the same, runs that, and deletes it as it leaves (`TRES_LOCAL_UNO=0` switches this off); likewise the library of XALT, the usage tracker that some sites load into every program: solves load an identical copy, so the site still sees every run (`TRES_LOCAL_XALT=0`); a busy processor runs a little slower, so compare the times of short solves only within runs made the same way. Several runners share a pool solve by solve: whenever one has a free core it takes the next solves in the Queue that no other runner holds, so one problem with 600 configurations is split as evenly as 60 problems with 10, and a solve moved to the top of the Queue starts next, on whichever runner has a core first. Runners notice new work and changes to the order within about a second by themselves (no signal needed; don't `qsig` a pool job), and `SIGTERM` stops them cleanly.
- **Reports** rank any selection of finished solves, showing both UNO's solve time and the process's CPU time, and refuse to mix solves measured differently (UNO build, time limit, threads, CPU model). A pool belongs to one CPU model.
- **Sharing.** A pool made in a setgid folder (a project directory on a cluster) is shared with that folder's group: every file TRES writes in it is group read-write (0660, folders 2770), so anyone in the group can add work, change the order and run on it. `pool init --share group|private` chooses; `pool share POOL [--private]` changes an existing pool.
- **Clusters.** `python -m tres.core.push code|problems|work|uno-src|hsl` sends files with rsync through your shared ssh connection; `scripts/lcrc/` has the job scripts for LCRC (PBS), a recipe to build UNO with HSL there (`build_uno.sh`, `check_uno.sh`), and `run_local.sh` to rehearse a job script on your machine.

## Problem sets

Definitions live in `problems/sets/*.json`, and `problems/CUTE/summary.csv` lists every CUTE problem with its size, classification and best known objective. The model files themselves are kept locally and are not committed:
- `cute_all` (727 COCONUT Library2 CUTE problems);
- `cute_uno_subset` (UNO's 425-problem benchmark subset);
- `hs_model_all` (121 Hock–Schittkowski problems, Vanderbei's AMPL models).

The scripts that scrape the CUTE models and translate them from AMPL `.mod` to `.nl` are kept locally too and are not committed.

## UNO option catalogue

`tres/core/uno_config_options.json` lists every UNO run-time option, which UNO versions have it, and how options depend on each other. The tables [`docs/uno_options_categorical.md`](docs/uno_options_categorical.md) and [`docs/uno_options_continuous.md`](docs/uno_options_continuous.md) are generated from it.

### The TRES front end

[`docs/index.html`](docs/index.html) is TRES's front end: a TRES bar (Mission Control, the **Current Pool**, then UNO options, Build, Queue and Results), and a chat across the bottom that stays in place as you switch tabs. Build, Queue and Results show the current pool; pick it in the TRES bar, or click its box on Mission Control.
- **Pools.** The page lists the solve pools: those in `pools/`, any given with `--pool DIR` (shown first) or `--pools-dir DIR` (new pools go in the first `--pools-dir`, else the first `pools_dirs` of the local settings, else `pools/`; `--new-pools-dir DIR` puts them elsewhere), and every pool a runner has started on, wherever it is (a pool announces itself in `~/.tres/pools` when it is created and whenever a runner starts on it; on a cluster the home is shared, so a helper on a login node finds the pools that jobs run). It looks again every few seconds, so a run started after the page is open appears and is announced.
- **Mission Control** (home) shows every pool, on every machine, in a box, and is where you manage them.
  - **A box** says how its pool is doing (Running, Paused, Stopping, Stopped, Completed, Queued = a job waits to start, In Stage = only held-back work is left, Not started, No work yet, Unreachable), how far it is (its unique solves, how many finished, and how: solved, unsolved, timeout, invalid, crash) and where it runs. Click it to open that pool on the Queue tab.
  - **Its buttons** run, pause, resume or stop it, send its work to another machine, or delete it. **Run** lifts a pause or a stop; on a workstation it then starts a runner with the cores you set, and on a PBS machine it first says what the jobs may cost.
  - **Delete** moves the pool's folder to `.trash` beside it, with an Undo. Nothing is erased (empty `.trash` yourself), and it is refused while a runner or a job uses the pool. On the command line: `pool trash POOL` and `pool restore DIR`.
  - **Sort** the boxes by last run, last updated (its work, order or results changed), last added or name, either way round.
  - **Add pool**, the last box, takes a name and a machine, then opens Build on the new pool.
- **Build** makes new work: **problems** × **configurations** × **settings**. Each of the three sub-tabs has two columns: what you choose from on the left, and on the right ("Building with") what the work will use.
  - **Problems:** on the left a problem set, with each problem's size, CUTE class, best known objective and whether it is in UNO's benchmark subset, to filter and tick. On the right the chosen problems, each with its set, and a summary. Picking another set keeps what is chosen, so one request can mix sets (some HS and some CUTE problems).
  - **Configurations** take two columns:
    - **Left:** every UNO option, searchable by name, kind or catalogue group. Each one Build can vary has a tick box: ticking it adds the option as a row on the right, unticking it removes the row, and removing a row on the right clears its tick. The rest are shown with why not (output options, the preset, free text, the time limit).
    - **Right, "Building with":** one row per option, with its type and its values. A discrete option lists values to keep or drop. A numeric option takes a list, or a range with N evenly spaced points, linear or log. One value fixes the option in every configuration.
  - **How they combine:** the rows make every combination. Build runs no UNO presets: to run what a preset does, set the options it sets (the chat's agent can do it, from each preset's list of options). Older saved selections that name presets load without them, and the page says so. The six ingredients with every value are the default. The combinations UNO 2.9.3 refuses are left out and counted, and values that break UNO's own rules (e.g. a negative trust-region radius) are refused.
  - **Options UNO would ignore:** when UNO ignores an option in some combinations (e.g. `TR_radius` with a line search), the dry run says in how many and how many are duplicates in effect. "Why?" shows the reason on the option graph, and you choose to keep them all or merge the duplicates.
  - **Links with the graph:** "Show on the graph" highlights the rows' options, each labelled ×N with its number of values. On the graph, "Vary in Build" adds a node's option, or the highlighted ones, as rows.
  - **Settings:** time limit, threads, repeats, a new round and a tag on the left, each saying what it does. The tag is optional: work added without one is tagged `build-<date>-<time>`. On the right: what they mean for this work, e.g. what a timeout costs and the worst case if every new solve times out. The bar at the bottom shows the product and the helper's dry run: how many solves are new or already done or pending in the pool, what was left out, problem files missing on that machine, and an estimate (CPU hours, Improv node hours). Add it to the chosen pool, to the Queue (it runs in the order) or to Stage (it waits until you move it into the Queue); Add asks which, and remembers if you tick the box. Selections can be saved and loaded (yours, in `~/.tres/selections`; the default is `tres/ui/build_defaults.json`; selections saved in the older matrix-and-fixed shape load as rows).
  - **Very much work.** There is no limit on its size. Build shows the worst case in node hours: every new solve runs to its time limit, and the 10 s more after which a stuck one is killed, on as many cores as a job has. Over 100 node hours, Add says exactly how many and asks whether to add it anyway; only a person can accept, not the chat's agent. Adding spends nothing by itself, and the pool's job limits still hold. Above a million solves, or 20,000 configurations, the dry run only counts them.
- **Build here, choose later where it runs.** A pool lives on one machine and runs there. Build it on your workstation, then with **Send** on its Mission Control box give its work to another machine (Improv), or the other way: its requests and order go into a pool of the same name there, in that machine's folder for new pools (results never move; the order's pause and stop stay behind). Problem files the far machine lacks are pushed from your workstation first; a pool sent to the workstation must find its problem files there. The pool you sent from stays as it was; its box says where its work went (and the top of the Queue tab links to it), and running it asks first. Send again after adding work: only the new requests go, and the order there is kept. The pool there says where its work came from. The hub does this (`POST /api/hub/send-pool`, `tres/ui/send.py`); on the command line, `pool export-work` and `pool import-work --order plan|keep [--check]` are the same steps.
- **Runners and jobs** are in the box at the top of the Queue tab: how the pool is doing, its progress bar (as on Mission Control), and big **Start**, **Pause**, **Resume** and **Stop** buttons (the ones that apply now). Start does what Run does on Mission Control: it lifts a pause or a stop, and on a PBS machine it first says what the jobs may cost. The cores are chosen before a start and fixed while the pool runs. The runners listed are those still there: one that exits or is stopped leaves at once, and the events say why (folded under the board, with the live output of running solves). Drain one, or on a workstation stop it now. On a cluster with PBS (Improv), runners never run on the login node: submit jobs that run the pool, drain one (it finishes its solves and leaves) or stop it now (`qdel`; never `qsig`). Each pool has **job limits**, set by people only and kept as versions in the pool (`jobs.d/`): at most N jobs at once, a node-hour cap per pool and a total cap across your pools, walltime, queue, node shape, PBS account, and **chaining**: each job's runner queues its successor as it starts (`-W depend=afterany` on itself), so the work carries on past the walltime, and the last runner deletes the successor it no longer needs. Node hours are counted conservatively (ended jobs, plus every live job's full walltime). `tres/core/jobs.py`; `tres/core/tests/fake_pbs.py` stands in for PBS in the checks and rehearsals.
- **Queue** is the pool's board, with three columns: **Stage** (held back, not run), **Queue** (what runs next, in the order runners take them; running solves first) and **Completed** (newest first, coloured by outcome). One card is one solve (a problem × a configuration). Each column pages through a big pool, 100 cards at a time, and one filter narrows all three.
  - **Drag cards to arrange the work**, even while runners work:
    - within the Queue, to change the order;
    - between Stage and the Queue, to hold work back or release it at the drop;
    - from Completed to the Queue or Stage, to run that solve again (a new round; earlier results stay).
  - **Select** with a click, Ctrl/⌘-click and Shift-click; a selection moves as one block. Buttons do far moves: To top, Up, Down, To Stage, Run again.
  - **Running solves** are never moved or interrupted.
  - **Below the board:** the requests (who added each, from the page, the agent or the command line) and the history of the order.
- **Results** ranks the chosen pool's configurations as they finish, within one comparability group (UNO build, time limit, threads and CPU model; never mixed): complete configurations first, then reliability, then cumulative time for a time source (cpu, solve or wall), optionally over only the problems every configuration finished. Below the ranking: the **outcome grid** (configurations, ranked, × problems; hover a cell to name it, click it for that solve's log), and for the configurations you tick, **performance profiles** (Dolan and Moré, with a table view) and, for two, a problem-by-problem comparison. The reports saved with `pool report` are listed at the end. A link holds the view (`#tab=results&configs=<id>,<id>&time=solve&common=1`). The numbers are kept up to date as results arrive (`tres/ui/results.py`, fed as the helper reads new rows) and agree with `pool report`.
- **UNO options** is the option graph (below).
- **The chat's agent** can do on the page what you can: read a pool, choose one, change its order, read and show results, fill in Build (you see it there), preview and add work, add a pool, send its work to another machine, delete it when you ask (and bring it back), start, drain and stop runners (a runner on a pool sent elsewhere only when you ask), submit and stop jobs within the limits (it cannot change the limits), and everything on the graph. Its changes are recorded as the agent's. Each area's tools come with a skill it loads when needed (queue, build, jobs, results). Before each message the page tells it the chosen pool, what the Build form and the Results tab hold, unreachable machines and what you did since your last message. Its actions go to the pool chosen when the turn started, even if you pick another meanwhile. Jobs it submits post a node-hour line in the chat and the events (cost, and the pool against its cap). If you stop it while it is changing something, it says the outcome is unknown and later reports how the change ended.
- **One page for every machine (the hub).** The helper on your workstation also reaches each machine of the local settings (`machines`, else the `cluster_*` keys) through your own ssh connection (it never logs in; with the connection closed, that machine shows as unreachable with its last known pools): it starts that machine's helper (`--ensure --json`, restarted if it runs older code), forwards a private socket to it, and passes on the pool and library routes, so Mission Control and the drop-down list every machine's pools and every tab works on them. Build offers to push the problem files a far pool is missing. `--no-remote` shows this machine only.
- **Collaborators.** Pools made in the project's folder on a cluster are shared with the project's group, so everyone in it reads and changes them as their own. Each person runs their own helper there, with their own token, and reaches it through their own ssh connection: `scripts/lcrc/mission_control.sh CHECKOUT POOLS_DIR [HOST] [PORT]` starts it if needed (on the login node your connection is on), forwards a port on your machine to it and prints the link. A helper on a machine with `qsub` treats it as a PBS machine even without settings, so nobody is offered runners on a login node; jobs then take the pool's own limits. The page calls such a machine Improv (`machine_label` in the local settings renames any machine). The page says "you" for your own runners, jobs, requests and order changes, and names everyone else's. To see the shared pools from your workstation's hub, and add new pools there, list the project's pools folder first in that machine's `pools_dirs` (local settings: `"machines": {"improv": {"ssh_host": "improv", "checkout": "…/TRES", "python": "module load … && python3", "pools_dirs": ["…/pools"]}}`).
- **Light on a login node.** On a cluster the helper runs in the background on a login node, on a Unix socket only you can open (`python -m tres.ui.serve --socket --ensure`), reached with `ssh -L 8800:/tmp/tres-<uid>/mc.sock <login-node>`; `--restart`, `--stop` and `--status` manage it, and a helper nobody asks anything exits after a day (`--idle-exit`). One refresh of a 130,000-solve pool costs it about 0.01 s of CPU and it stays under 250 MB.
- **The runners and the helper are independent.** They share only the pool's files: a runner never needs the helper or the page (it loads no UI code), and the helper only reads the pool's files and writes order changes and requests. Start and stop either at any time, in any order: runners go on while the helper is down, and the page says the helper is not answering and keeps trying.

The URL records the tab and the graph's view, so a link opens the same tab and view. Open the file in a browser; it needs no server or internet (D3 is in `docs/vendor/`). After rebuilding the catalogue, or after editing the front end (`tres/ui/frontend.html`, `tres/ui/js/`, `agents/`), regenerate it with `python -m tres.ui.build_frontend`.

#### UNO options (the option graph)

The **UNO options** tab draws the catalogue as a clickable graph: which options UNO reads only when other options, solver states (what UNO builds internally, worked out from the options and the problem, e.g. `FUNNEL` = the funnel method is built) or problem features hold, plus the relations between options (presets, rewrites, invalid combinations, …). Click a node to see everything it depends on and everything that depends on it, with links to the UNO source lines behind each rule. Shift-click (or Ctrl/⌘-click) more nodes to highlight several at once. The side panel then switches between lighting their dependencies too or only these nodes, and removes one with ×. The page's URL records the view (`#sel=…`), so it can be shared as a link. By default it is laid out as a left-to-right tree: the problem features have the first column to themselves, the other sources (ingredients and other options nothing depends on) sit together in the second, and every other node one step past its deepest dependency. Within a column, nodes run from the top by group (solver states, ingredients, discrete options, numeric options), alphabetically within each group. A top-down tree and a force layout are in the Layout menu.

#### Chatting with the graph (optional)

Served by a small local helper, the front end gets a **chat** across its bottom: an agent that explains options and drives the graph for you. Drag the chat's top edge to resize it, or fold it with ▾. The chat stays as you switch tabs; when the agent changes the graph, it brings the graph tab forward. It can highlight nodes (as a click does, or just a chain, numbered step by step), lay a group out beside the node it explains, reorder the nodes inside every column, hide nodes for now, pin notes and captions, change filters and layouts, and undo all of it. While nodes are hidden, a bar on the graph says how many, with **Show all**, and the side panel lists them with **Show** buttons. Searching for a hidden node or opening a link to it also brings it back, and the URL records hidden nodes (`#hide=…`). It sees your clicks, so "why is this one here?" refers to what you are looking at. Its actions in one reply play together as one short motion (0.3 s): every node moves at once and the view follows. Clicking or changing the view while it animates stops it. It answers from the catalogue, and when asked about the code, from UNO's source at the commit the catalogue was built from, citing `path:line`. It can also read TRES's own committed code, so a request that describes the page by its looks ("move the green nodes to the top") is first resolved in the page's code (green = which node class).

```bash
python -m tres.ui.serve                     # prints http://127.0.0.1:8765/?token=…: open that link yourself
```

It opens no browser by itself; add `--open` to have it open the link in your default browser. The agent reads UNO's source from a full clone of UNO, at the commit the catalogue was built from; the clone's checked-out branch does not matter. By default the helper uses a clone named `Uno` next to this checkout (`../Uno`). Another location goes in `TRES_UNO_SRC`, `--uno PATH`, or `uno_src` in the local settings file below.

The model API is any OpenAI-compatible API (e.g. your lab's). The first time you open the page, the chat asks for it in two steps:
1. **The address.** Pick a saved address or enter a new one: the part before `/chat/completions`, with `/v1` added if missing. The helper checks that it answers, and saves it in `tres/ui/settings.local.json`, which git ignores, so a lab's address is never published.
2. **Your key (ID).** The helper keeps it in memory until it stops, and you type it again after a restart. It is never saved in the page, a file or the chat. Choosing another address drops the key, so a key only goes where it was entered for.

**API…** in the chat bar changes either later. You can also preset both: `TRES_LLM_BASE_URL` or `cp tres/ui/settings.local.example.json tres/ui/settings.local.json` for the address, and `read -rs TRES_LLM_KEY && export TRES_LLM_KEY` for the key. Then the chat skips the setup. The model menu lists the API's chat models and starts on the newest Haiku (fast and cheap). A model you pick stays with that chat until New chat or closing the tab.

- **Runs on your machine only.** The helper (Python standard library) listens on 127.0.0.1 only.
- **Protected by a session token.** Every request needs the token in the URL it prints, so other web pages in your browser cannot use it.
- **Read-only, except one local file.** It reads UNO with git at one commit. The only thing it writes is the API address you pick, to the git-ignored `tres/ui/settings.local.json`.
- **Your key stays in the helper.** The page hands it over once. The helper adds it to the requests it forwards, and never sends it back to the page, writes it to a file or logs it.
- **What the model API receives:** your messages, a summary of your recent clicks, a compact index of the graph's nodes (about 6k tokens per request), and the results of the agent's tool calls: catalogue entries, excerpts of UNO's source (MIT-licensed), and excerpts of TRES's committed code. Files git ignores (local settings, plans, `CLAUDE.md`) are in no commit, so they can't be read.
- **The web.** The agent can search the web and read pages, e.g. for papers or other solvers' options, and links what it used. The helper asks a search service, [Tavily](https://tavily.com), which needs no account up to a fair-use limit; `TRES_WEB_KEY` takes a Tavily key for more (1,000 searches a month are free). Tavily receives the search words and the addresses of the pages read, nothing else. The agent opens only addresses you typed or a search returned. After reading the web it cannot change pools, runners or jobs until your next message, so no page can make it act. `--no-web` turns this off.
- **Without the model API:** the graph and the UNO tools still work. `--no-llm` turns the model API off. Without a UNO clone the agent cannot read the code, and says so.

Each answer ends with its token count. **Export** saves a conversation as JSON. **Tour…** replays the graph actions of an exported conversation, one step at a time, as a walkthrough for someone else.

To check what the API supports (model list; whether streaming and tool calls work per model family), run `python -m agents.core.probe_lab_api`. It reads the address from `TRES_LLM_BASE_URL` or the local file and the key from `TRES_LLM_KEY`, and never prints the key.

The agent lives in `agents/` (see below). The page, helper and agent have their own checks, which call no real model: `python -m tres.ui.tests.run`. They need Google Chrome or Chromium for the browser part. With a UNO clone found as above, they also read the real source (read-only).

## Agents

`agents/` holds the LLM agents that work alongside TRES's pages, one folder each, plus what they all share:

- `agents/core/`: the agent loop every agent reuses (ask the model, run the tools it asks for, repeat), the model-API adapters, and `python -m agents.core.probe_lab_api`.
- `agents/graph_agent/`: the first agent, the option graph's chat described above. Its instructions are in `prompt.md`; `tools.js` lists what it may do (the graph's commands, reading UNO's source and TRES's committed code).

What you use directly stays in `tres/ui/`: the pages, the local server (`python -m tres.ui.serve`), the chat panel and its settings. A new agent is a new folder with its own instructions and tools, built on `agents/core/`.

An agent can have **skills**: `agents/<agent>/skills/<name>/SKILL.md`, a short front matter (`name`, `description`, `load`) followed by instructions in Markdown, in the format of Anthropic's Agent Skills.
- **`load: always`:** the skill is part of the agent's instructions from the start.
- **`load: on_demand`** (the default): the agent sees only the name and description, and loads the skill with its `use_skill` tool when it applies.

Skills are built into the page like the agent's `prompt.md`, so rebuild the page (`python -m tres.ui.build_frontend`) after editing one. The graph agent's first skill is `visual_style` (always on). Its first rule: when it rearranges the graph, the result keeps the same columns, spacing and centring. For example, "move the numeric nodes of each column to the top" becomes one `reorder`, which changes the order inside every column and lets the layout place the nodes again.

## References
* [Vanaret & Leyffer. Implementing a unified solver for nonlinearly constrained optimization. MPC (2026)](https://link.springer.com/article/10.1007/s12532-026-00310-9)
* [Uno, a unified solver for nonlinearly constrained optimization](https://unosolver.readthedocs.io/en/latest/)
* Gould & Toint. Nonlinear programming without a penalty function or a filter. Math. Program. (2010): the trust-funnel method behind UNO's `funnel_method`.

*From an idea by Nick Gould, who asked Sven whether he had explored all configurations.*
