---
name: tres-cli
description: Control TRES Mission Control and its solve pools from the command line. Use whenever the user asks an agent to look at or change something in Mission Control, a TRES pool, the Queue, Stage, Completed, Build, Results or a runner (progress, add solves, move one to the top, hold back, pause, resume, start or stop runners, run again, rank, delete a pool), even if they don't mention the command line. Not for editing TRES's own code.
---

# TRES from the command line

Mission Control only shows what is in the pools' files. So don't click its page or call its web
API: change the pool with `python -m tres.core.pool <command> POOL`, and an open page shows it
within about 5 seconds. Mission Control need not be running.

Run everything from the root of the TRES checkout (the folder that holds `tres/`). `POOL` is the
pool's folder, usually `pools/<name>`.

## 1. Find the pool

```bash
python .claude/skills/tres-cli/scripts/pools.py
```

Lists this machine's pools as Mission Control does: state, runners, progress, outcomes, PAUSED,
STOPPED, SENT (its work was sent to another machine), folder. For a pool it does not list, give its
folder: `pools.py POOL`. If more than one could be the pool the user means, ask.

## 2. Do it

| In Mission Control | Command (after `python -m tres.core.pool`) |
|---|---|
| Progress and outcomes (solved, timeout, ...) | the script of section 1, with `POOL` |
| Runners | `status POOL` (`--json`), `events POOL`, `running POOL` |
| Queue, in order | `list POOL [which] --limit 0`, without the lines that end in `(in Stage)` or `(parked: ...)` |
| Completed | the rows of `POOL/results.d/*.csv` (read only): `attempt`, `problem`, `config_id`, `category` (the outcome), `solve_time`, `proc_cpu_time` |
| A running solve's output; a finished one's | `tail POOL PROBLEM:CONFIG`; `log POOL ATTEMPT` |
| Drag in the Queue | `move POOL which --top` (or `--bottom`, `--before ID`, `--after ID`) |
| Put in Stage; take out | `stage POOL which`; `unstage POOL which` (or `--all`; `--top`) |
| Run again | `rerun POOL which` (goes to the top; `--stage` holds it back) |
| Pause; Resume | `pause POOL`; `unpause POOL` |
| Stop | `stop POOL` (every runner finishes its solves and leaves; `unpause` lifts it) |
| Stop one runner | `drain POOL --job JOB` (runner `node.pid123` is job `pid123`) |
| Start a runner | see section 3 |
| Build: add solves | `add POOL --problems SET.json --all --tag NAME` (or `.nl` files; try `--dry-run` first) |
| Build: a new pool | `init pools/NAME --uno-bin UNO`, then `add` |
| Results | `report POOL --name NAME which` (or `--all-solves`); prints where `ranking.md` is |
| Delete; bring back | `trash POOL` (refused while a runner is there); `restore FOLDER` (the folder `trash` prints) |
| The order's history | `priority history POOL` |

**`which`** is one or more of: `--solves ID...`, `--names hs071...` (problems), `--tags T...`,
`--labels L...` (configurations), `--preset P...`, `--where OPTION=VALUE...`,
`--problem-set SET.json`, `--min-vars N`, `--max-vars N`. A solve must match all of them. Spell
options out in full. For the rest: `python -m tres.core.pool <command> --help`.

- `add` takes `--all` (every combination of the six ingredients that this UNO accepts: 180 on
  2.9.3) or `--configs FILE.json` (a list of option dicts, each may have a `"preset"`). Also
  `--time-limit 20`, `--threads 1`, `--repeats 1`. Work already requested is not repeated. Problem
  sets: `problems/sets/*.json`.
- The UNO to use: `python -c "from tres.core.utils import select_uno_bin; print(select_uno_bin())"`
- `report` ranks by how many problems were solved, then by UNO's own solve time (`--time-source cpu`
  for the whole process's). `ranking.md` rounds to a millisecond; the exact times are in
  `summary.csv` beside it.

## 3. Start a runner on this machine

```bash
setsid nohup python -m tres.core.pool run POOL --cores N --quiet > /dev/null 2>&1 &
```

- If the pool is paused or stopped, ask before `unpause`: a runner on a stopped pool leaves at once.
- If it was SENT, ask first: the same solves would run in both places.
- It leaves by itself when nothing is left to run. `N` cores run `N` solves at once; without
  `--cores` it takes nearly all of them, so tell the user how many it uses.
- Several runners may share a pool; they split it solve by solve.

## 4. Check it

Run `pools.py`, `status` or `list` again and tell the user what changed. Exit code 0 is not enough:

- **`0 solve(s) moved` means nothing matched.** `list` prints `ID@ROUND`; `--solves` takes the
  `ID` only (the part before the `@`), while `log` takes both.
- Running solves are never moved or interrupted; finished ones must be run again instead.
- After starting a runner, see in `status` that it is there. If not, `events` says why: small
  problems take milliseconds, so it may already be done ("nothing runnable").

## Rules

- **Do what the user asked; ask before anything more**, above all: `stop`, `clear`, `trash`,
  `drain`, `order import`, `priority edit`, or starting a runner.
- **Never edit or delete a pool's files yourself.** Runners are using them: always use a command.
- **Never `kill -9` a runner.** Use `stop` or `drain`; if one must end now, plain `kill` (SIGTERM).
- **On a cluster**, jobs cost node hours: ask before any `qsub`, and never `qsig` a pool job.

## What this cannot do

- **Pools on another machine** (a cluster): these commands only reach pools on the machine they run
  on. Run them there only the way the user has set up; don't open connections of your own.
- **Submitting jobs and their limits, sending a pool to another machine:** the user does these in
  Mission Control.
- **What is on the user's screen** (tabs, the option graph): needs the browser.
- **The web API** (`tres/ui/serve.py`) needs the token in the link Mission Control prints. Treat it
  like a password: don't search for it, print it or save it. You should not need it.
