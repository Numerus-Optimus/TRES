# TRES

**Thorough Ranking of Every Strategy.** TRES runs every way of configuring the nonlinear optimizer [UNO](https://github.com/cvanaret/Uno) over a set of benchmark problems, and ranks them.

You choose the problems and the options, run the solves on your workstation or a cluster, steer them while they run, and read the results, all from one page in your browser. Nearly everything can be done from the command line too. TRES needs only Python and UNO.

**Contents:** [Why](#why) · [A tour of the page](#a-tour-of-the-page) · [Quick start](#quick-start) · [How solves are ranked](#how-solves-are-ranked) · [On a cluster](#on-a-cluster) · [Problems](#problems) · [Settings and privacy](#settings-and-privacy) · [The code](#the-code) · [References](#references)

## Why

UNO, the Unified Nonlinear Optimizer, takes optimization methods apart into building blocks that are combined at run time. Only a few combinations, shipped as UNO's presets (such as `ipopt` and `filtersqp`), have been studied. Are there better ones, perhaps for some kinds of problems? TRES tries them all.

<p align="center">
  <img src="wheel.png" alt="UNO's wheel of strategies" width="40%">
</p>

Six ingredients make up a strategy:

| Ingredient | Values |
|---|---|
| Constraint relaxation | `feasibility_restoration` |
| Inequality handling | `inequality_constrained`, `interior_point` |
| Hessian model | `exact`, `LBFGS`, `LSR1`, `identity`, `zero` |
| Inertia correction | `primal`, `primal_dual`, `none` |
| Globalization mechanism | `TR` (trust region), `LS` (line search) |
| Globalization strategy | `merit_function`, `fletcher_filter_method`, `waechter_filter_method`, `funnel_method` |

That makes **240** combinations. UNO 2.9.3 does not implement `interior_point` with `TR` yet, so TRES sets those 60 aside and runs the other **180**. You can vary most of UNO's other options as well, such as the linear solver, the tolerances, or the trust-region radius over a range.

## A tour of the page

Work is kept in **pools**. A pool is a folder of **solves**, and a solve is one problem with one configuration of UNO. You can add solves, reorder them and look at results while the pool runs.

### Mission Control: every pool at a glance

The home tab shows each pool in a box: its status, how far it is, and how its solves ended. Run, pause, stop or delete a pool from its box, or click the box to open the pool. A deleted pool goes to a trash folder and can be brought back.

![Mission Control: six pools of solves in boxes. One is running, with a cat chasing a laser dot beside its status and its progress bar growing; the others are stopped, paused, completed, not started or held back](docs/images/mission_control.gif)

The cat tells you the status from across the room:

| <img src="logos/cat-running.svg" alt="A cat chasing a laser dot" height="72"> | <img src="logos/cat-pause-logo.svg" alt="A cat grooming itself" height="72"> | <img src="logos/cat-stop-logo.svg" alt="A cat asleep" height="72"> |
|:---:|:---:|:---:|
| running | paused or waiting | stopped, done or not started |

### Build: choose what to run

Pick **problems**, **configurations** and **settings** (time limit, threads, repeats); Build makes every combination of them. For configurations, tick any UNO option on the left, then give it values or a range on the right.

![The Build tab: UNO's trust-region options on the left; on the right, the chosen values of five options, one of them a logarithmic range](docs/images/build.png)

Before you add the work, a dry run tells you how many solves are new, how long they should take, and which options UNO would ignore in some combinations, so that you can merge the duplicates.

### Queue: decide what runs next

One card is one solve. Drag cards within the **Queue** to change the order, into **Stage** to hold them back, or out of **Completed** to run them again. This works while solves are running: the next free core takes the card at the top. Start, pause and stop are at the top of the tab, and you can watch the output of any running solve.

![The Queue tab: a card is dragged from Stage into the Queue, another from the Queue into Stage, and a third to the top of the Queue](docs/images/queue.gif)

### Results: see what works

The ranking is kept up to date as solves finish. Here it is for all 180 strategies on the 121 Hock–Schittkowski problems:

![The Results tab: configurations ranked by how many problems they solved, then by time](docs/images/results.png)

A label such as `IPM.exact.pd.LS.fletcher` names the ingredients: interior point (`IC` is inequality constrained), exact Hessian, primal-dual inertia correction, line search, Fletcher's filter.

Tick some configurations to draw their performance profiles, or exactly two to compare them problem by problem. The outcome grid shows every configuration on every problem; click a cell to read UNO's log of that solve.

![Performance profiles of four configurations, above the grid of outcomes: one row per configuration, one column per problem](docs/images/results_profiles.png)

### UNO options: how the options depend on each other

UNO reads many options only when others have certain values. This graph shows which. Click an option to light up what it depends on and what depends on it, with links to the lines of UNO's source that say so. **Vary in Build** takes it straight to Build.

![The graph of UNO's options: a click on globalization_strategy, then on FUNNEL, lights what each depends on in purple and what depends on it in green](docs/images/graph.gif)

### Chat: ask an agent (optional)

Connect a model API, and an agent sits at the bottom of every tab. It explains UNO's options, shows them on the graph, reads UNO's source, and can do most of what you can do on the page: fill in Build, change the Queue, start runs, read the results. Here it adds problems to Build (the reply is an example):

![The chat: the message "Add the portfl problems from CUTE" is typed, and the agent adds the five problems to Build](docs/images/chat.gif)

## Quick start

You need:

- **Python 3.9 or newer.** TRES uses only the standard library.
- **UNO's `uno_ampl`**, preferably 2.9.3, from [UNO's repository](https://github.com/cvanaret/Uno). Put it on your `PATH`, or set `UNO_AMPL_BIN` to it.
- **Problems** as AMPL `.nl` files. They are not in this repository; see [Problems](#problems).

### In the browser

Clone this repository, then from its top folder (there is nothing to install):

```bash
python -m tres.ui.serve --open      # or without --open: prints the link, to open yourself
```

1. On **Mission Control**, click **+ Add pool** and name it.
2. On **Build**, choose problems and configurations, then **Add** them to the Queue.
3. On **Queue**, choose how many cores to use and press **Start**.
4. Watch the **Results** come in.

The page and the runs are independent: close the page or stop the server, and the runs go on.

### From the command line

One command adds the work, runs it on this machine and ranks it. Run it again to resume:

```bash
python -m tres.core.run --problems path/to/*.nl --all --name my-run
```

`--all` is every strategy. To try particular ones, use `--configs FILE.json` with a list such as `[{"preset": "ipopt"}, {"preset": "ipopt", "linear_solver": "MUMPS"}]`.

For more control, work on the pool itself; an open page follows along:

```bash
pool=pools/demo
python -m tres.core.pool init $pool --uno-bin path/to/uno_ampl
python -m tres.core.pool add $pool --problems problems/sets/hs_model_all.json --all --tag hs
python -m tres.core.pool run $pool --cores 8       # leaves by itself when nothing is left to run

# meanwhile, in another terminal
python -m tres.core.pool status $pool              # progress; see also events, running, tail, log
python -m tres.core.pool move $pool --names hs071 --top
python -m tres.core.pool pause $pool               # and unpause, stop
python -m tres.core.pool report $pool --name hs --tags hs
```

To solve one problem: `python -m tres.core.uno_runner problem.nl --preset ipopt`. Every command explains itself with `--help`.

## How solves are ranked

- **Reliability first, then time.** A configuration ranks by how many problems it solved, and ties go to the one that took less time in total.
- **Solved is strict.** UNO must report success *and* a feasible KKT point. Anything else counts as unsolved, timeout, invalid (UNO refused the combination) or crash.
- **Three times are kept:** the CPU time of the process, UNO's own solve time, and wall-clock time. On tiny problems the CPU time is mostly start-up, so rank those by solve time.
- **Solves do not disturb each other.** Each gets its own core and one thread, unless you ask for more.
- **Only like is compared with like.** Solves with a different UNO build, time limit, number of threads or CPU model are never ranked together.
- **Rewrites are counted.** UNO sometimes runs another method than the one asked for, such as a merit function instead of a filter on an unconstrained problem. TRES detects this and shows how often it happened.

## On a cluster

A pool also runs as PBS jobs, on several nodes at once. The nodes share its work solve by solve, so none sits idle while another has a backlog.

- **Submitting jobs.** Run and Start submit jobs, after telling you what they may cost in node hours. Each pool has limits that only people can change: how many jobs at once, node hours and walltime. Jobs can queue their own successors, so the work goes on past the walltime.
- **Short solves are fine.** Helper processes keep whole nodes busy even when a solve takes milliseconds. Where UNO is on a shared disk, each node runs its own verified copy.
- **So are very many.** Pools are made for up to 100 million solves.
- **One page for all machines.** The page on your workstation also shows a cluster's pools, through an ssh connection that you open. You can build a pool here and send its work there.
- **Working together.** A pool in a project folder is shared with the folder's group.

The job scripts in `scripts/` are written for one particular cluster; adapt them to yours.

## Problems

The model files are not in this repository, but the lists that make up its problem sets are, in `problems/sets/`:

| Set | Problems |
|---|---|
| `cute_all` | 727 CUTE problems, from COCONUT's Library 2 |
| `cute_uno_subset` | the 425 of them that UNO's own benchmarks use |
| `hs_model_all` | 121 Hock–Schittkowski problems, from Vanderbei's AMPL models |

[`problems/CUTE/summary.csv`](problems/CUTE/summary.csv) has the size, class and best known objective of each CUTE problem. To use your own problems in Build, add a list of them to `problems/sets/`:

```json
{"name": "mine", "problems": ["problems/mine/first.nl", "problems/mine/second.nl"]}
```

## Settings and privacy

The server listens on your machine only (127.0.0.1), and every request needs the token in the link it prints, so other web pages cannot use it.

<details>
<summary><b>The chat's model</b></summary>

Any OpenAI-compatible API works. The chat asks for two things the first time:

1. **The API's address**, saved in `tres/ui/settings.local.json`, which git ignores.
2. **Your key**, kept in the server's memory until it stops. It is never written to a file or a log.

What the API receives: your messages, what you did on the page recently, a list of UNO's options, and whatever the agent looks up to answer you (your pools, the results, UNO's source, TRES's committed code).

To let the agent read UNO's source, keep a clone of UNO named `Uno` beside this checkout, or set `TRES_UNO_SRC` to one.

The agent can also search the web, through [Tavily](https://tavily.com), which receives the search words and the addresses of the pages read. Once it has read the web, it cannot change pools, runs or jobs until your next message.

Start the server with `--no-llm` to switch the model off, or `--no-web` for the web.

</details>

<details>
<summary><b>Environment variables</b></summary>

| Variable | What it sets |
|---|---|
| `UNO_AMPL_BIN` | the UNO to run |
| `TRES_UNO_SRC` | a clone of UNO, for the agent to read |
| `TRES_LLM_BASE_URL`, `TRES_LLM_KEY` | the model API's address and your key, so that the chat does not ask |
| `TRES_WEB_KEY` | a Tavily key, for more web searches |
| `TRES_POOL` | the pool to show first |
| `TRES_INDEX_DIR` | where to keep the databases made from the results, which can be deleted at any time |
| `TRES_LOCAL_UNO`, `TRES_LOCAL_DIR` | `0` never copies UNO to the machine's own disk, `1` always does; and where to |

</details>

<details>
<summary><b>Local settings, and other machines</b></summary>

`tres/ui/settings.local.json` holds the settings of your machine. Start from the example beside it, `settings.local.example.json`.

To show a cluster's pools on your page, list it under `machines`:

```json
{
  "machines": {
    "cluster": {
      "ssh_host": "cluster",
      "checkout": "/path/to/TRES",
      "python": "python3",
      "pools_dirs": ["/path/to/pools"]
    }
  }
}
```

`ssh_host` is a host of your ssh configuration with connection sharing (`ControlMaster`). TRES uses the connection you have opened, and never logs in by itself. Start the server with `--no-remote` to show this machine only.

</details>

## The code

| Folder | What is in it |
|---|---|
| `tres/core/` | running UNO, pools and their runners, jobs, reports, and the catalogue of UNO's options |
| `tres/ui/` | the page and its server |
| `agents/` | the chat's agent: its instructions, tools and skills |
| `docs/` | the built page (`index.html`) and tables of UNO's options: [categorical](docs/uno_options_categorical.md), [continuous](docs/uno_options_continuous.md) |
| `problems/` | problem sets |
| `.claude/skills/tres-cli/` | a skill that teaches coding agents to run TRES from the command line |

After editing the page (`tres/ui/frontend.html`, `tres/ui/js/`, `agents/`, `logos/`), rebuild it and run the checks, which call no real model. The checks of the page need Chrome or Chromium.

```bash
python -m tres.ui.build_frontend
python -m tres.ui.tests.run
```

The option tables and the graph come from one catalogue, `tres/core/uno_config_options.json`. It is built from `uno_option_dependencies.json`, the file to edit, with `python -m tres.core.build_option_catalog`.

## References

- [Vanaret & Leyffer. *Implementing a unified solver for nonlinearly constrained optimization.* Mathematical Programming Computation (2026)](https://link.springer.com/article/10.1007/s12532-026-00310-9)
- [UNO's documentation](https://unosolver.readthedocs.io/en/latest/)
- Gould & Toint. *Nonlinear programming without a penalty function or a filter.* Mathematical Programming (2010): the trust-funnel method behind UNO's `funnel_method`.

TRES is under the [MIT License](LICENSE).

*From an idea by Nick Gould, who asked Sven whether he had explored all configurations.*
