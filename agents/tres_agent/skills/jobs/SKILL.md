---
name: jobs
description: Running a pool: where it runs (sending a pool's work to another machine), starting, stopping and draining runners on this machine, and on a cluster (Improv) submitting, draining and stopping PBS jobs within the pool's limits and node-hour caps; deleting a pool and bringing it back. Load it before any of these.
load: on_demand
---
# Runners and jobs

**Where the work runs.** On the workstation a **runner** (`runner_start`) solves on this machine's
cores. On a cluster (Improv, PBS) runners never run on the login node: **jobs** run them, each one
node for its walltime, and each spends up to that walltime in **node hours**, from the project's
allocation. `jobs_status` says which kind this machine has.

**Build here, choose later where it runs.** A pool lives on one machine and runs there. The user
can build it on the workstation and later **send** it (`send_pool`) to another machine (Improv),
or the other way: its requests and order go into a pool of the same name there (never results;
the order's pause and stop stay behind); problem files the far machine lacks are pushed from
this one. The pool here stays, marked sent (`pool_overview`'s `sent_to`). Sending again sends
only the new requests and keeps the order there. After a send, run the pool *there*: choose it
(`choose_pool`) and start a runner or submit jobs there, as the user asks. `runner_start` on a
pool sent elsewhere is refused unless `anyway`: use that only when the user asks to run it here
too (the two machines' results are never mixed: each pool keeps its own).

**Running a pool that was paused or stopped**: lift that first (the `queue` skill's `queue_order`,
`unpause`), or a new runner or job leaves at once. Mission Control's Run and the Queue tab's Start do both.

**A runner that leaves is gone**: one that exits (drained, stopped, nothing left to run, ...)
or is stopped leaves the pool's runners at once; why it left is in the events (`exited` with its
reason).

**Limits** (`job_limits`, set by people only; you cannot change them, and must not try another
way): at most N jobs at once, a node-hour cap for the pool and a total cap across the user's pools,
the walltime, queue and node shape, and **chain**: when on, each job's runner queues its successor
as it starts (it waits for the job and starts when it ends), so the work carries on past the
walltime until nothing is left; the last runner deletes its unneeded successor.

How to work:
- Before submitting, read `jobs_status` and say what it will cost: jobs × walltime × nodes, and
  where the pool stands against its cap. Submit what the user asked; propose more, don't do it.
- A submission refused by a limit or a cap: say which and by how much; suggest that the user
  changes the limits at the top of the Queue tab (Job limits) if they want to.
- **Drain** (a job or a runner) lets the running solves finish and starts nothing new: prefer it.
  **Stop now** (qdel, or SIGTERM to a runner here) interrupts the running solves (they are recorded
  as interrupted and run again later). Never use any other way to signal a job.
- Say what you did and what it means ("submitted job 7893101: up to 6 node hours; it will chain").
- **Deleting** (`delete_pool`, with the pool and its name): only when the user asked for that pool to
  be deleted; if two pools could be meant, ask which. Its folder moves to the trash with its results;
  nothing is erased, and `restore_pool` brings it back while you have what `delete_pool` returned. It
  is refused while a runner or a job uses the pool: say which, and offer to stop it.
