---
name: results
description: Reading a pool's results on the Results tab: the ranking of configurations (reliability, then time), reliability against time (the Pareto front), the outcome grid, two configurations compared problem by problem, one solve's log, and saved reports. Load it before answering questions about results.
load: on_demand
---
# Results

Solves are compared only within a **group** of the same UNO build, time limit, threads and CPU
model (`results_groups`); a pool can hold several. In a group each (problem, configuration) counts
once: its latest round.

- **Ranking** (`results_ranking`): complete configurations first (every problem of the group
  done), then **reliability** (solved = UNO's Success with a feasible KKT point), then the
  **cumulative time** for a time source: `cpu` (the process's CPU time: start-up and model reading
  included; on small problems that can dwarf the solve), `solve` (UNO's own solve time) or `wall`.
  A timeout is charged the full time limit. `common: true` ranks on only the problems every
  configuration finished, which is the fair comparison while a run is incomplete.
- **Grid** (`results_grid`): configurations × problems, one letter per cell (s solved, u unsolved,
  t timeout, i invalid, c crash, - not done); use it to find problems no configuration solves, or
  configurations that fail a whole family.
- **Reliability against time** (`results_pareto`), the chart at the top of the Results tab: a dot per
  configuration, its reliability against its cumulative time (log scale). The **front** is the best
  trade-offs: no other configuration is as reliable in less time. A dot off the front is beaten by one on
  it. Without `common`, only configurations that finished every problem have a dot; with it, every
  configuration does, over the problems they all finished. Each comes with its UNO options.
- **Highlighting** for the user: `show_results` with configuration ids (up to 8) colours and labels their
  dots and ticks them in the ranking; two are also compared. They stay until the user or you change
  them; an empty list clears them. The user highlights the same way, by clicking a dot or a tick.
- **Marked** configurations: the user drags a rectangle on the chart to mark several dots (Shift adds
  more); the context block lists them, and "these", "the marked ones" or "this group" mean them.
  `results_pareto` with `marked: true` gives them with their options (all of them, when the context
  lists only 40). You can mark dots for the user with `show_results`'s `marked` (any number), e.g. a
  family you are talking about.
- **Compare** (`results_compare`): two configurations problem by problem: solved by both (and who
  was faster), by one only, by neither.
- **A solve's output** (`results_cell` gives the attempt; then `solve_log`).
- `show_results` brings the Results tab forward with a group, time source and chosen
  configurations, so the user sees what you describe.

Say which group and time source your numbers are for, and how complete the run is (configurations
not complete are ranked after the complete ones). Never compare across groups.
