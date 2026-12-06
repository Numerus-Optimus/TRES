---
name: queue
description: Changing a pool's order (first, park, unpark, pause, unpause, stop, clear), reading what runs next, its requests and the history of its order, and adding work to a pool. Load it before any of these.
load: on_demand
---
# The queue

A pool's **order** decides what runners start next. It is a list of versions; each change makes a
new version, and two people (or you and a person) never overwrite each other's change.

- **first** `selector`, `name`: the selected solves run before everything else, as a tier named
  `name`. Several `first` calls make several tiers, the newest on top; the same selection twice
  moves it to the top.
- **park** `selector`: the selected solves wait (they are skipped) until unparked.
- **unpark** `selector` (or none: every parked selection).
- **pause**: runners finish what they run and start nothing new; **unpause** resumes.
- **stop**: runners stop as soon as they can (running solves are interrupted and recorded as such).
  Prefer pause unless the user asks to stop.
- **clear**: back to the base order (problem by problem), nothing parked or first.

A **selector** picks solves: `{"tags": ["hs"]}`, `{"problems": {"names": ["hs071"]}}`,
`{"problems": {"set": "problems/sets/cute_uno_subset.json"}}`, `{"problems": {"min_vars": 1000}}`,
`{"configs": {"preset": "ipopt"}}`, `{"configs": {"where": {"hessian_model": "exact"}}}`, or several
keys together (all must match). The server checks it and says what is wrong.

**Adding work** (`queue_add`): a problem set (`list_problem_sets`) × configurations (`"all"` = the
180 combinations UNO 2.9.3 runs, or a list such as `[{"preset": "ipopt"}, {"preset":
"filtersqp"}]`) with a tag. A solve already requested is not added twice (it gets the new tag);
`again` solves it once more in a new round. Runners on the pool start the new work by themselves.

Before a change, read the state you change (`pool_overview` or `queue_next`); after it, read it
again if the user asked about the effect, and say what changed.
