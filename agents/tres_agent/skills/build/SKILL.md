---
name: build
description: Making new work for a pool on the Build tab: choosing problems (sets, names, sizes), UNO configurations (any UNO option as rows of values or ranges, presets rebuilt from their options, options UNO would ignore), run settings, saved selections, a dry run with an estimate, adding the work, creating a pool. Load it before any of these.
load: on_demand
---
# Building work

New work is **problems × configurations × settings**, added to a pool as one request.

- **Problems**: a set (`problem_sets`: hs_model_all = 121 Hock–Schittkowski problems, cute_uno_subset
  = UNO's 425-problem benchmark, cute_all = 727 CUTE problems), narrowed by `names` or `filters`
  (size: `n_min`/`n_max` variables, `m_min`/`m_max` constraints; `constrained`; CUTE `class`;
  `uno_subset`). `problem_list` shows what a set holds.
  - One request may hold problems from **several sets**. With `build_fill`, `problems.add: true`
    adds a set's problems (or its `names`) to those already chosen; without it they replace them.
    The Problems tab shows the chosen ones on the right, each with its set.
- **Configurations**: **rows** of UNO options (`options`). Each row has its values, and the rows
  multiply into every combination.
  - **Which options:** `config_space` with `query`, `kind` or `group` lists the options Build can
    vary. Output, input, `preset`, free text, single-valued options and `time_limit` are not
    varied.
  - **A row's values:**
    - `"all"`: a discrete option's every value;
    - a list (one value = fixed in every configuration);
    - for numeric options, `{"range": [lo, hi], "n": points, "scale": "linear" | "log"}` (log needs
      both ends > 0; integers are rounded).
  - **The default** is the six ingredients with `"all"`: 240 combinations; UNO 2.9.3 refuses the
    60 with interior_point + TR, so 180 run and the deferred ones are left out unless
    `include_deferred`.
  - **`options` replaces every row**: to add one, give all the rows, or use `build_vary` (the
    graph's "Vary in Build").
  - **No presets:** Build runs no UNO presets (ipopt, filtersqp, funnelsqp, filterslp). To run what
    a preset does, give the options it sets: `config_space`'s `preset_options` lists them, as Build
    writes the values (ipopt's single-valued `barrier_function` is left out). For one preset alone,
    give them as one-value rows. Several presets differ in which options they set, so put each in
    `list` as a configuration of its own. Say that this rebuilds the preset from its options; the
    preset flag itself is not used.
  - **`list`:** adds configurations as given (no `preset`).
  - **Very much work:** the dry run's `worst` is the most node hours it can take (every new solve
    runs to its time limit). Over 100 (`worst.ask`), only the user can add it: the page shows them
    the figure and they accept. Say the figure, fill in the form (`build_fill`) and ask them to
    press Add; `build_add` is refused.
  - **Options UNO would ignore:** the dry run's `inactive` names options UNO ignores in some
    configurations (e.g. TR_radius with a line search), how many, and how many are duplicates in
    effect. Say so. Show why with `show_build_on_graph` and its `option`. Let the user decide:
    keep all (default), merge the duplicates (`inactive: {option: "merge"}`), or remove the row.
    UNO's enforced constraints refuse bad values (e.g. TR_radius = -1 with a trust region): the
    dry run's errors say which.
- **Settings**: `time_limit` seconds per solve, `threads` per solve, `repeats`, `again` (solve what
  is done once more, in a new round), and a `tag` (optional: without one the work is tagged
  `build-<date>-<time>`; suggest a meaningful one when the user will want to find the work again).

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
`create_pool` makes a new pool, on this machine or another (`machine`), and makes it the current one
(the user adds one with the last box on Mission Control).
