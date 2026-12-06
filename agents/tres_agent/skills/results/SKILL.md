---
name: results
description: Reading a pool's results on the Results tab: the ranking of configurations (reliability, then time), the outcome grid, performance profiles, two configurations compared problem by problem, one solve's log, and saved reports. Load it before answering questions about results.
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
- **Performance profiles** (`results_profile`, up to 8 configurations): for each, the share of the
  problems (solved by at least one of them) it solved within τ times the best time. Higher and
  further left is better; the value at τ = 1 is how often it was the fastest; the value at the
  right end is its reliability on those problems.
- **Compare** (`results_compare`): two configurations problem by problem: solved by both (and who
  was faster), by one only, by neither.
- **A solve's output** (`results_cell` gives the attempt; then `solve_log`).
- `show_results` brings the Results tab forward with a group, time source and chosen
  configurations, so the user sees what you describe.

Say which group and time source your numbers are for, and how complete the run is (configurations
not complete are ranked after the complete ones). Never compare across groups.
