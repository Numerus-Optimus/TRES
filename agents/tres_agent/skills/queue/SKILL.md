---
name: queue
description: The Queue board of a pool (Stage, Queue, Completed): reading it, moving solves into the Queue at a place or to Stage, running finished solves again, the big switches (pause, unpause, stop, clear), the requests and the history of the order. Load it before any of these.
load: on_demand
---
# The Queue board

A pool's solves are on a board of three columns (`queue_board`):
- **Stage**: held back. Runners do not start them until they are moved into the Queue.
- **Queue**: what runs next, in the order runners take them. Running solves come first and are
  never moved or interrupted.
- **Completed**: finished solves, newest first, with their outcome.

One card is one **solve**: a problem × a configuration, with its settings (time limit, threads)
and repeat. Name solves by their ids from `queue_board`. To act on many, use `select` with a
column, a `filter` (words in the problem, configuration, tags, outcome) and/or a `selector`.

What you can do:
- **Place solves in the Queue** (`queue_move`, `to: "queue"`) at the `top`, the `bottom`, just
  `before` or `after` given solves (nearest first), or at their `natural` place in the order.
  This also takes solves out of Stage.
- **Hold solves back** (`queue_move`, `to: "stage"`).
- **Run finished solves again** (`queue_rerun`). Each runs exactly, in a new round, at the top of
  the Queue (default), at a place, or held in Stage (`to: "stage"`). Earlier results stay in
  their round.
- **The big switches** (`queue_order`):
  - `pause`: runners finish what they run and start nothing new.
  - `unpause`: resume; it also lifts a stop.
  - `stop`: runners start nothing new and leave as soon as their running solves are done. Prefer
    pause unless the user asks to stop.
  - `clear`: forget the manual order and the command line's rules. Stage stays.

A **selector** picks solves: `{"tags": ["hs"]}`, `{"problems": {"names": ["hs071"]}}`,
`{"problems": {"set": "problems/sets/cute_uno_subset.json"}}`, `{"problems": {"min_vars": 1000}}`,
`{"configs": {"preset": "ipopt"}}`, `{"configs": {"where": {"hessian_model": "exact"}}}`. When it
has several keys, all must match. The server checks it and says what is wrong.

Examples:
- "Run the hs07x problems first": `queue_move` with
  `select: {column: "queue", filter: "hs07"}`, `to: "queue"`, `position: "top"`. Use the same with
  `column: "stage"` to take them out of Stage.
- "Hold back everything with more than 1,000 variables": `queue_move` with
  `select: {column: "queue", selector: {"problems": {"min_vars": 1000}}}`, `to: "stage"`.
- "Run the timeouts again": `queue_rerun` with `select: {filter: "timeout"}`.

**New work** comes from the Build tab (`build_add`, with `to: "queue"` or `"stage"`).

The Queue tab's selection and filter are in the page's context. "These" usually means the
selected solves.

Before a change, read the board (`queue_board`, filtered to what the user means). After it, say
what moved and what was skipped: running solves are never moved, and finished ones cannot be
moved (run them again instead). If the board names runners on older TRES, say that they ignore
Stage and runs-again until they are restarted.
