# TRES

**Thorough Ranking of Every Strategy.** TRES tries every strategy of the nonlinear optimizer [UNO](https://github.com/cvanaret/Uno) on a set of benchmark problems, and ranks the strategies by how well they work.

You choose the problems and the options, run them on your workstation or a cluster, and read the results, all from one page in your browser. Nearly everything can be done from the command line too. TRES needs only Python and UNO.

**Contents:** [Why](#why) · [A tour of the page](#a-tour-of-the-page) · [Quick start](#quick-start) · [How solves are ranked](#how-solves-are-ranked) · [On a cluster](#on-a-cluster) · [Problems](#problems) · [Settings and privacy](#settings-and-privacy) · [The code](#the-code) · [References](#references)

## Why

UNO, the Unified Nonlinear Optimizer, builds its methods from interchangeable parts, which you combine at run time. Only a few combinations have been studied: those that come with UNO as presets, such as `ipopt` and `filtersqp`. Others may work better, at least on some kinds of problems. To find out, TRES tries every combination.

<p align="center">
  <img src="wheel.png" alt="UNO's wheel of strategies" width="40%">
</p>

A strategy is made of six ingredients:

| Ingredient | Values |
|---|---|
| Constraint relaxation | `feasibility_restoration` |
| Inequality handling | `inequality_constrained`, `interior_point` |
| Hessian model | `exact`, `LBFGS`, `LSR1`, `identity`, `zero` |
| Inertia correction | `primal`, `primal_dual`, `none` |
| Globalization mechanism | `TR` (trust region), `LS` (line search) |
| Globalization strategy | `merit_function`, `fletcher_filter_method`, `waechter_filter_method`, `funnel_method` |

That makes **240** strategies. UNO 2.9.3 does not support `interior_point` together with `TR` yet, so TRES skips the 60 strategies that need both and runs the other **180**.

Most of UNO's other options can be varied too, such as the linear solver, the tolerances or the trust-region radius. A choice of values for UNO's options, whichever they are, is called a **configuration**.

## A tour of the page

A **solve** is one run of UNO: one problem, with one configuration. Solves are kept in **pools**. You can add solves to a pool, change their order and look at the results while the pool is running.

### Mission Control: every pool at a glance

The home tab shows each pool in a box: its status, its progress, and how its finished solves ended. Run, pause, stop or delete a pool from its box, or click the box to open the pool. A deleted pool goes to a trash folder and can be brought back.

![Mission Control: six pools of solves in boxes. One is running, with a cat chasing a laser dot beside its status and its progress bar growing; the others are stopped, paused, completed, not started or held back](docs/images/mission_control.gif)

The cat beside the status shows what the pool is doing:

| <img src="logos/cat-running.svg" alt="A cat chasing a laser dot" height="72"> | <img src="logos/cat-pause-logo.svg" alt="A cat grooming itself" height="72"> | <img src="logos/cat-stop-logo.svg" alt="A cat asleep" height="72"> |
|:---:|:---:|:---:|
| running | paused or waiting | stopped, done or not started |

### Build: choose what to run

Choose the **problems**, the **configurations** and the **settings** (time limit, threads, repeats). Build makes a solve for every problem with every configuration. To choose configurations, tick UNO options on the left, then give each one its values, or a range, on the right.

![The Build tab: UNO's trust-region options on the left; on the right, the chosen values of five options, one of them a logarithmic range](docs/images/build.png)

Before you add the solves to the pool, Build shows how many of them the pool does not have yet, and about how long they will take. It also warns you when UNO would ignore an option in some configurations. Configurations that differ only in an ignored option all give the same result, so you can choose to run just one of them.

### Queue: decide what runs next

One card is one solve. Drag cards within the **Queue** to change the order, into **Stage** to hold them back, or out of **Completed** to run them again. You can do this while the pool is running: whenever a core becomes free, it takes the first card that is waiting. The Start, Pause and Stop buttons are at the top of the tab. Below the cards, you can watch the output of a running solve.

![The Queue tab: a card is dragged from Stage into the Queue, another from the Queue into Stage, and a third to the top of the Queue](docs/images/queue.gif)

### Results: see what works

The ranking is kept up to date as solves finish. Here it is for all 180 strategies on the 121 Hock–Schittkowski problems:

![The Results tab: configurations ranked by how many problems they solved, then by time](docs/images/results.png)

The names are short for the ingredients. For example, `IPM.exact.pd.LS.fletcher` means interior point, exact Hessian, primal-dual inertia correction, line search and Fletcher's filter method. A name that begins with `IC` means inequality constrained instead of interior point.

Tick up to eight configurations to draw their performance profiles. If you tick exactly two, they are also compared problem by problem. The outcome grid below shows how every configuration did on every problem; click a cell to read UNO's output for that solve.

![Performance profiles of four configurations, above the grid of outcomes: one row per configuration, one column per problem](docs/images/results_profiles.png)

### UNO options: how the options depend on each other

Many of UNO's options matter only when other options have certain values. This graph shows these dependencies. Click an option to highlight what it depends on and what depends on it. The panel on the right describes the option and links to the relevant lines of UNO's source code. Its **Vary in Build** button adds the option to the Build tab.

![The graph of UNO's options: a click on globalization_strategy, then on FUNNEL, lights what each depends on in purple and what depends on it in green](docs/images/graph.gif)

### Chat: ask an agent (optional)

If you connect TRES to a language model, you can chat with an agent at the bottom of every tab. It can explain UNO's options, show them on the graph and look things up in UNO's source code. It can also do most of what you can do on the page, such as filling in Build, changing the Queue, starting runs and reading the results. Here it adds problems to Build (its side of this conversation was scripted):

![The chat: the message "Add the portfl problems from CUTE" is typed, and the agent adds the five problems to Build](docs/images/chat.gif)

## Quick start

You need:

- **Python 3.9 or newer.** TRES uses only the standard library.
- **UNO's AMPL program, `uno_ampl`**, preferably version 2.9.3, from [UNO's repository](https://github.com/cvanaret/Uno). Put it on your `PATH`, or set the environment variable `UNO_AMPL_BIN` to its path.
- **Problems**, as AMPL `.nl` files. They are not in this repository: see [Problems](#problems).

### In the browser

There is nothing to install. Clone this repository, and run this in its top folder:

```bash
python -m tres.ui.serve --open      # without --open, it only prints the link to the page
```

1. On the **Mission Control** tab, click **+ Add pool** and give the pool a name.
2. On the **Build** tab, choose problems and configurations, then click **Add** and choose **Queue**.
3. On the **Queue** tab, choose how many cores to use and click **Start**.
4. Watch the results come in on the **Results** tab.

A pool keeps running even if you close the page or stop the server.

### From the command line

This one command makes a pool, runs it on your machine and ranks the results. If it is interrupted, run it again to continue:

```bash
python -m tres.core.run --problems path/to/*.nl --all --name my-run
```

`--all` runs every strategy. To run only certain configurations, use `--configs FILE.json` instead, where the file holds a list of them, such as:

```json
[{"preset": "ipopt"}, {"preset": "ipopt", "linear_solver": "MUMPS"}]
```

For more control, do each step yourself:

```bash
python -m tres.core.pool init pools/demo --uno-bin path/to/uno_ampl
python -m tres.core.pool add pools/demo --problems path/to/*.nl --all --tag first
python -m tres.core.pool run pools/demo --cores 8          # ends when no solves are left to run
```

While the pool is running, you can use these in another terminal:

```bash
python -m tres.core.pool status pools/demo                 # show the progress
python -m tres.core.pool move pools/demo --names hs071 --top     # run the problem hs071 next
python -m tres.core.pool pause pools/demo                  # start no more solves...
python -m tres.core.pool unpause pools/demo                # ...and go on
python -m tres.core.pool report pools/demo --name first --tags first     # rank what has finished
```

If the page is open, it shows all of this too. To run UNO on a single problem, without a pool:

```bash
python -m tres.core.uno_runner path/to/problem.nl --preset ipopt
```

Add `--help` to any of these commands to see what else it can do.

## How solves are ranked

- **Reliability comes first, then time.** The configuration that solves the most problems ranks highest. If several solve equally many, the one that took the least time in total ranks higher. While a pool is still running, configurations that have finished all their problems are listed before the others.
- **"Solved" is strict.** A problem counts as solved only if UNO reports success *and* a feasible KKT point. Otherwise, the solve counts as unsolved, a timeout, invalid (UNO refused the configuration) or a crash.
- **You choose which time counts.** TRES records three: the CPU time of UNO's process, the solve time that UNO reports, and the wall-clock time. On very small problems, most of the CPU time is spent starting UNO, so use the solve time for those.
- **Each solve has a core to itself,** and uses one thread unless you ask for more. UNO still runs a little slower when the other cores are busy, so compare times only between runs that used the same number of cores.
- **Only comparable solves are ranked together.** They must have the same UNO build, time limit, number of threads and CPU model.
- **Replaced methods are counted.** UNO sometimes runs a different method from the one you asked for. For example, on an unconstrained problem it uses a merit function instead of a filter. TRES detects this; the column *Rewritten* of the ranking shows how often it happened.

## On a cluster

TRES can also run a pool on a cluster that uses PBS, on several nodes at once. The nodes divide the solves among themselves as they go, so no node is idle while solves are waiting.

- **Jobs.** On a cluster, the Run and Start buttons submit jobs, after showing you how many node hours the jobs may use. You can limit how many jobs a pool has, how long they last and how many node hours they use. The chat's agent cannot change these limits. If you turn on chaining, each job queues the next one, so a pool can run for longer than one job is allowed to.
- **Very short solves.** TRES keeps a whole node busy even when each solve takes only a few milliseconds. If UNO is on a disk that the nodes share, each node first copies it to its own disk, because starting it from there is much faster.
- **Very large pools.** One pool can hold up to about 100 million solves.
- **One page for all your machines.** The page on your workstation can also show the pools on a cluster. You can make a pool on your workstation and then send it to the cluster to run. To set this up, see *Other machines* under [Settings and privacy](#settings-and-privacy).
- **Shared pools.** If you make a pool in a folder that your group shares (one with the setgid bit), everyone in the group can see it, add to it and run it.

The job scripts in `scripts/` were written for one particular cluster, so you will need to adapt them to yours.

## Problems

The problem files themselves are not in this repository. It has only lists of problems, called **problem sets**, in `problems/sets/`. To use one of these sets, get its problems as `.nl` files and put them in the folders that the list names.

| Set | Problems |
|---|---|
| `cute_all` | 727 CUTE problems, from COCONUT's Library 2 |
| `cute_uno_subset` | 425 of those CUTE problems: the ones that UNO's own benchmark uses |
| `hs_model_all` | 121 Hock–Schittkowski problems, from Vanderbei's AMPL models |

[`problems/CUTE/summary.csv`](problems/CUTE/summary.csv) gives the size, class and best known objective of each CUTE problem.

To use your own problems in Build, make a set of them. For example, save this as `problems/sets/mine.json`:

```json
{"name": "mine", "problems": ["problems/mine/first.nl", "problems/mine/second.nl"]}
```

## Settings and privacy

The page is served from your own machine, and no other machine can connect to it. Opening it takes the secret token in the link that the server prints, so keep that link to yourself.

<details>
<summary><b>The chat's language model</b></summary>

You can use any OpenAI-compatible API. The chat asks for two things the first time you use it:

1. **The API's address.** It is saved in `tres/ui/settings.local.json`, a file that git ignores.
2. **Your key.** The server keeps it in memory until you stop the server, and never writes it to a file.

The API receives your messages, what you did recently on the page, a list of UNO's options, and anything the agent looks up to answer you: your pools and results, UNO's source code, TRES's own code, and web pages.

- **UNO's source code.** The agent reads it from a clone of UNO's repository. Put the clone beside the TRES folder and name it `Uno`, or set the environment variable `TRES_UNO_SRC` to its path.
- **The web.** The agent searches the web through [Tavily](https://tavily.com), which receives the search words and the addresses of the pages that the agent reads. After reading a web page, the agent cannot change your pools or start anything until your next message, so that a web page cannot trick it into doing so.
- **Turning them off.** Start the server with `--no-llm` to do without the language model, or with `--no-web` to keep the agent off the web.

</details>

<details>
<summary><b>Environment variables</b></summary>

| Variable | What it sets |
|---|---|
| `UNO_AMPL_BIN` | the path of the `uno_ampl` to run |
| `TRES_UNO_SRC` | the path of the clone of UNO that the agent reads |
| `TRES_LLM_BASE_URL` | the language model API's address, so that the chat does not ask for it |
| `TRES_LLM_KEY` | your key for that API, so that the chat does not ask for it |
| `TRES_WEB_KEY` | a Tavily key, which allows more web searches |
| `TRES_POOL` | the path of the pool that the page shows first |
| `TRES_INDEX_DIR` | the folder for the databases that TRES makes from the results; you can delete them at any time, and TRES makes them again |
| `TRES_LOCAL_UNO` | whether to copy UNO to the machine's own disk before running it: `0` for never, `1` for always; if not set, TRES does so only when UNO is on a shared disk |
| `TRES_LOCAL_DIR` | the folder for that copy |

</details>

<details>
<summary><b>Other machines</b></summary>

To show a cluster's pools on the page, put TRES on the cluster too, then add the cluster to `tres/ui/settings.local.json` on your workstation:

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

- `ssh_host` is the cluster's name in your ssh configuration. Connection sharing (`ControlMaster`) must be on for it, because TRES never logs in by itself: it uses the connection that you have opened.
- `checkout` is the folder of TRES on the cluster.
- `python` is the command that starts Python there.
- `pools_dirs` are the folders of pools there. New pools are made in the first one.

To show only the pools on your own machine, start the server with `--no-remote`.

</details>

## The code

| Folder | What is in it |
|---|---|
| `tres/core/` | everything that runs UNO: pools, jobs, reports, and the catalogue of UNO's options |
| `tres/ui/` | the page and its server |
| `agents/` | the chat's agent: its instructions, tools and skills |
| `docs/` | the page as built (`index.html`), the pictures in this README, and tables of UNO's options: [categorical](docs/uno_options_categorical.md), [continuous](docs/uno_options_continuous.md) |
| `problems/` | the problem sets |
| `.claude/skills/tres-cli/` | instructions for coding agents, such as Claude Code, on using TRES from the command line |

`docs/index.html` is generated. To change the page, edit `tres/ui/frontend.html`, `tres/ui/js/`, `agents/` or `logos/`, then rebuild it and run the checks. The checks need Chrome or Chromium to test the page, and never call a real language model.

```bash
python -m tres.ui.build_frontend
python -m tres.ui.tests.run
```

The tables of UNO's options and the graph are generated too, from what TRES knows about each option. To change that, edit `tres/core/uno_option_dependencies.json`, then run:

```bash
python -m tres.core.build_option_catalog
python -m tres.core.build_option_docs
python -m tres.ui.build_frontend
```

## References

- [Vanaret & Leyffer. *Implementing a unified solver for nonlinearly constrained optimization.* Mathematical Programming Computation (2026)](https://link.springer.com/article/10.1007/s12532-026-00310-9)
- [UNO's documentation](https://unosolver.readthedocs.io/en/latest/)
- Gould & Toint. *Nonlinear programming without a penalty function or a filter.* Mathematical Programming (2010). This is where the method behind UNO's `funnel_method` comes from.

TRES is released under the [MIT License](LICENSE).

*From an idea by Nick Gould, who asked Sven whether he had explored all configurations.*
