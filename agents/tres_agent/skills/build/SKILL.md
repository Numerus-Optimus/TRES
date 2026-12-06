---
name: build
description: Making new work for a pool on the Build tab: choosing problems (sets, names, sizes), UNO configurations (the ingredient matrix, presets, fixed options), run settings, saved selections, a dry run with an estimate, adding the work, creating a pool. Load it before any of these.
load: on_demand
---
# Building work

New work is **problems × configurations × settings**, added to a pool as one request.

- **Problems**: a set (`problem_sets`: hs_model_all = 121 Hock–Schittkowski problems, cute_uno_subset
  = UNO's 425-problem benchmark, cute_all = 727 CUTE problems), narrowed by `names` or `filters`
  (size: `n_min`/`n_max` variables, `m_min`/`m_max` constraints; `constrained`; CUTE `class`;
  `uno_subset`). `problem_list` shows what a set holds.
- **Configurations**: the `matrix` of the six ingredients (`config_space`): `"all"` is every
  combination (240; UNO 2.9.3 refuses the 60 with interior_point + TR, so 180 run and the deferred
  ones are left out unless `include_deferred`), or `{ingredient: [values]}` to narrow some
  (ingredients left out keep every value); `presets` add UNO's presets; `fixed` sets options in
  every configuration (e.g. `{"linear_solver": "MA57"}`); `list` adds configurations as option
  objects. Set `matrix` to null to use only presets or a list.
- **Settings**: `time_limit` seconds per solve, `threads` per solve, `repeats`, `again` (solve what
  is done once more, in a new round), and a `tag` (needed to add).

How to work:
1. Fill the form with `build_fill` (the user sees it on the Build tab and can change it), or pass a
   `spec` to `build_preview` / `build_add` directly.
2. **Always `build_preview` before adding** and tell the user: how many solves, how many are new or
   already done, what was left out, any problem files missing on that machine, and the estimate
   (CPU hours; node hours on Improv).
3. `build_add` when the user asked for it (or agreed after the preview), with `to`:
   - `"queue"`: runners start the work in the order;
   - `"stage"`: it waits until moved into the Queue.

   Use what the user said. If they said nothing, use the Build tab's remembered choice (the
   context says it). Otherwise ask. Name the pool and where the work went.
4. A request that would take many node hours: say so and ask before adding, even if asked to add.

Selections the user wants to reuse: `save_selection` / `load_selection` (theirs, not tracked).
`create_pool` makes a new pool on this machine and chooses it.
