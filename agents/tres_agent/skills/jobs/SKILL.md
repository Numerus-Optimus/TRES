---
name: jobs
description: Running a pool: starting, stopping and draining runners on this machine, and on a cluster (Improv) submitting, draining and stopping PBS jobs within the pool's limits and node-hour caps. Load it before any of these.
load: on_demand
---
# Runners and jobs

**Where the work runs.** On the workstation a **runner** (`runner_start`) solves on this machine's
cores. On a cluster (Improv, PBS) runners never run on the login node: **jobs** run them, each one
node for its walltime, and each spends up to that walltime in **node hours**, from the project's
allocation. `jobs_status` says which kind this machine has.

**Limits** (`job_limits`, set by people only; you cannot change them, and must not try another
way): at most N jobs at once, a node-hour cap for the pool and a total cap across the user's pools,
the walltime, queue and node shape, and **chain**: when on, each job's runner queues its successor
as it starts (it waits for the job and starts when it ends), so the work carries on past the
walltime until nothing is left; the last runner deletes its unneeded successor.

How to work:
- Before submitting, read `jobs_status` and say what it will cost: jobs × walltime × nodes, and
  where the pool stands against its cap. Submit what the user asked; propose more, don't do it.
- A submission refused by a limit or a cap: say which and by how much; suggest that the user
  changes the limits on Mission Control if they want to.
- **Drain** (a job or a runner) lets the running solves finish and starts nothing new: prefer it.
  **Stop now** (qdel, or SIGTERM to a runner here) interrupts the running solves (they are recorded
  as interrupted and run again later). Never use any other way to signal a job.
- Say what you did and what it means ("submitted job 7893101: up to 6 node hours; it will chain").
