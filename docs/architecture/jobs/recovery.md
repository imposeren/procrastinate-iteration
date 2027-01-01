---
title: Recovery
summary: How submitted jobs survive a killed worker, and what the job scheduler's recovery task repairs and cleans up.
layer: architecture
status: [implemented, specified]
milestone: first-release
priority: must
components: [jobs, storage]
tags: [background-jobs, recovery, periodic-tasks]
related:
  - behavior/jobs.md
  - architecture/jobs/loop.md
  - architecture/jobs/locks.md
  - architecture/jobs/fairness.md
  - architecture/jobs/workflows.md
  - architecture/jobs/retries-and-limits.md
  - architecture/jobs/periodic-tasks.md
  - architecture/jobs/observability.md
  - architecture/decisions/ITER-0001-procrastinate-as-the-job-queue-system.md
  - architecture/jobs/stopping-and-cancellation.md
  - architecture/jobs/releases.md
  - architecture/setup.md
---

# Recovery

A worker that is killed leaves its [Procrastinate jobs](index.md#terms) behind, and Procrastinate does not run them again on its own.
The **recovery task**, a [periodic task](periodic-tasks.md) of the [job scheduler](index.md)'s own, finds such stalled Procrastinate jobs and queues a new Procrastinate job for each submitted job that they left behind.
The recovery task is also the sweep that repairs what a crash can leave: a permit or a lock without a holder, a dispatch that was missed, a fan-out child that was lost, and a scheduler-ending hook that is still due.
It also applies the limits that need no running submitted job, and deletes finished rows.
The first release builds the rescue, the missed dispatches, the submitted jobs without a Procrastinate job, the permits without a holder, and the limits without the limit on waiting.

## Context and scope

The recovery task is a [periodic task](periodic-tasks.md) like those that a [host app](../glossary.md) declares: it has a name, a schedule and a body, and Procrastinate's periodic tasks defer its ticks inside the worker.
The rules of [a tick](periodic-tasks.md#a-tick) hold for it: it belongs to no [tenant](index.md#the-boundary-of-the-job-scheduler), takes no permit, has no job record and runs on the system queue with `priority` 30 ([queues-and-priorities.md](queues-and-priorities.md)).
Each tick is cut at the [longest single run time](loop.md#a-job-iteration), and a failed tick is not run again.
In the first release, the job scheduler registers the recovery task with Procrastinate itself, and its ticks hold no lease.
The lease comes with the declared periodic tasks, as [The declaration and the lease](#the-declaration-and-the-lease) says.
It holds no [lock on a resource](locks.md).
A worker that is told to stop is not a case for recovery: its loops yield ([stopping-and-cancellation.md](stopping-and-cancellation.md#a-worker-that-is-told-to-stop)).
The one exception is a Procrastinate job that Procrastinate aborts when the graceful timeout ends, which the recovery task puts back as a submitted job without a Procrastinate job.
The job scheduler's Procrastinate tasks have no Procrastinate retry strategy, so Procrastinate runs no interrupted Procrastinate job again, and this doc's mechanisms handle every interrupted Procrastinate job ([retries-and-limits.md](retries-and-limits.md#one-retry-mechanism)).

## Requirements fulfilled

- [How it ends](../../behavior/jobs.md#how-it-ends): [The recovery task](#the-recovery-task), cases "Submitted jobs without a Procrastinate job" and "Limits", and [Stalled Procrastinate jobs](#stalled-procrastinate-jobs).
- [Waiting too long](../../behavior/jobs.md#waiting-too-long): [The recovery task](#the-recovery-task), case "Limits".
- [After a crash](../../behavior/jobs.md#after-a-crash): [Stalled Procrastinate jobs](#stalled-procrastinate-jobs) and [The recovery task](#the-recovery-task).

### Further requirements

> **Not built yet.**
> **Milestone:** `later`

- [Job history](../../behavior/jobs.md#job-history): [Repairs for later parts](#repairs-for-later-parts), case "Cleanup".
- [Other endings](../../behavior/jobs.md#other-endings): [Stalled Procrastinate jobs](#stalled-procrastinate-jobs), [The recovery task](#the-recovery-task), case "Submitted jobs without a Procrastinate job", and [Repairs for later parts](#repairs-for-later-parts), case "Lost fan-out children".
- [The limit for other jobs](../../behavior/jobs.md#the-limit-for-other-jobs): [The recovery task](#the-recovery-task), case "Limits".

## Building blocks

### The recovery task

At set times, the recovery task looks for what a crash left and repairs it.
Two recovery ticks may work at the same time, and these rules hold for every repair, so that this harms nothing:

- **A repair claims its rows.**
  Each repair claims the rows it repairs, so that two sweeps at the same time repair a row once.
  Each repair is also idempotent: running it again on a row it already repaired changes nothing.
- **One entry or one live Procrastinate job at most.**
  A submitted job outside a fan-out, and each fan-out child, has at most one entry on the waiting list or one live Procrastinate job, which is enforced where entries are written ([fairness.md](fairness.md#the-waiting-list)).
  A stalled Procrastinate job that no permit names does not count as a live one.
  Two sweeps that find the same submitted job or child without an entry therefore put it back once, and it never runs as two Procrastinate jobs side by side.
- **Batches of a set size.**
  Each repair works through its rows in batches, and does at most a set amount of work per run of the recovery task.
  What one run does not reach is left for the next run.
  The batch size and the amount per run are settings.
- **A repair that fails holds up no other.**
  An error in the repair of one submitted job is logged with its ID and rolls back that repair only.
  The run goes on with the next one, and the next run tries the failed one again.
  A failed row does not count toward the amount of work of a run.
- **A repair does not wait for long.**
  It leaves out a job record that another transaction has locked, such as one of a worker whose connection died in the middle of a write, and the next run looks at it again.
  A statement that waits for a lock of the database longer than the longest lock wait, a setting, fails, and its repair with it.
  The rescue, the missed dispatches, the other repairs together, and the dispatch of what they put back each end after a quarter of the [longest single run time](loop.md#a-job-iteration).
  So a usage guard that answers slowly in the missed dispatches does not keep the other repairs from their work.
- **Rescues and missed dispatches first.**
  Every run does the rescue first and the missed dispatches second, so a backlog of the other repairs never delays them.

Each time the recovery task runs, it does these things:

- **Rescue.**
  It rescues the stalled Procrastinate jobs, as [Stalled Procrastinate jobs](#stalled-procrastinate-jobs) says.

- **Missed dispatches.**
  It runs the [dispatcher](fairness.md#the-dispatcher), which gives out every free permit that an entry waits for.
  This makes up a dispatch that failed after a release or after a caller's commit, and a [wake-up](fairness.md#the-dispatcher) that was lost or is late.
  Before these dispatches, the same run deletes each pending wake-up whose time has passed and whose Procrastinate job has neither Procrastinate's status `todo` nor `doing`.
  A killed wake-up leaves such a row, which would block every later wake-up of its tenant.
  The run defers the tenant's next wake-up when an entry with a later time is left, as a wake-up that runs does.

- **Submitted jobs without a Procrastinate job.**
  Such a submitted job has the status `pending` or `running` in its job record, but neither an entry on the waiting list nor a Procrastinate job with Procrastinate's status `todo` or `doing`.
  The recovery task puts it back on its tenant's waiting list.
  The transaction that writes the entry sets the status `pending`.
  When its last Procrastinate job broke off with an error, the recovery task applies the [limit on Procrastinate jobs without progress](retries-and-limits.md#limits-on-a-submitted-job), and the [last error](observability.md#the-end-cause) is then "unexpected".
  So a submitted job whose runs break off each time, for a reason that the loop cannot turn into a yield, does not go on forever.
  For a submitted job with fan-out children, the children's entries and Procrastinate jobs count as the submitted job's own.
  Lost children are repaired as [workflows.md](workflows.md) says.
  An unexpected error leaves such a submitted job only when the loop cannot read or write the job record, since it otherwise turns the error into a yield or a terminal status ([retries-and-limits.md](retries-and-limits.md#one-retry-mechanism)).
  A Procrastinate job that was aborted at the end of the graceful timeout leaves one.
  These submitted jobs are not put back, and all of these cases come with the milestone `later`:

  - One whose record holds the marker of a job iteration that is not idempotent: its status becomes `failed`, as for a rescue.
  - One whose job definition is retired: it ends as [releases.md](releases.md#earlier-names-and-retired-job-definitions) says.
  - One with a cancel request: it ends as described under [a cancel that the recovery task finishes](stopping-and-cancellation.md#a-cancel-that-the-recovery-task-finishes).

- **Permits and locks without a holder.**
  It releases a permit whose Procrastinate job no longer has Procrastinate's status `todo` or `doing`, also when the submitted job has an entry on the waiting list.
  It leaves the permit that a pending submitted job keeps while it [holds a write lock](locks.md#a-submitted-job-that-holds-a-write-lock), as long as that submitted job has an entry on the waiting list.
  It releases a lock whose job record has a terminal status or is gone.
  It releases a fan-out child's lock when the child's input is marked done or failed.
  Locks, and the permit that is kept with a write lock, come with the milestone `later`.

- **Limits.**
  It applies these limits, of which the limit on waiting comes with the milestone `later`.
  Once submitted jobs can be cancelled, it reads the cancel request before it applies any of them ([a cancel that the recovery task finishes](stopping-and-cancellation.md#a-cancel-that-the-recovery-task-finishes)):

  - The [limit on rescues](retries-and-limits.md#limits-on-a-submitted-job) also applies to pending submitted jobs.
  - The [limit on waiting](retries-and-limits.md#the-limit-on-waiting) applies to pending submitted jobs and to fan-out children that no worker runs.
    Whether the submitted job or child still waits is checked atomically with the write that ends it, so work that a worker has just begun is not ended.
    A submitted job gets the status `failed`, and a child marks its input as failed, for which the [failed-input handler](workflows.md#a-failed-input) decides.
    Each end is logged as an error for whoever runs the deployment, with the pending reason for a submitted job, and with the input and the last error for a child.
    For a submitted job this is the one line that [every end of a submitted job](observability.md#logs) gets, and no second one.
    For a job definition that says "never", nothing is ended: the recovery task logs the error and sets the mark that a long wait was logged, in one write.
  - The [waiting time limit of latency-sensitive jobs](fairness.md#latency-sensitive-work-that-waits-too-long) applies to every pending one, including those that never ran.
    A submitted job that would be put back and has reached the limit ends instead.

Each tick waits a random delay before it begins its work, so the sweep does not line up with other timed work.
The recovery task's schedule and the largest random delay are settings.

#### The declaration and the lease

> **Not built yet.**
> **Milestone:** `later`

The job scheduler declares the recovery task with `declare_periodic`, as [periodic-tasks.md](periodic-tasks.md#the-declaration) describes, and its declaration gives these:

- **The body** does the repairs of [The recovery task](#the-recovery-task) and of [Repairs for later parts](#repairs-for-later-parts), and submits nothing.
- **Missed periods: catch up once.**
  A recovery tick that was missed is not replayed, and every tick repairs whatever it finds, so one tick covers any number of missed periods ([periodic-tasks.md](periodic-tasks.md#missed-periods)).
- **Overlap rule: decline.**
  The body submits nothing, so the rule is never asked.

Recovery ticks follow [the lease](periodic-tasks.md#the-lease) of every periodic task, a killed recovery tick's lease included.
A recovery tick adds one check to it: the sweep checks its lease before each batch and stops when its fencing token is no longer the lease's.
A recovery tick that was taken for dead may still run for a moment beside the tick that took its lease over, which the rules for [every repair](#the-recovery-task) make harmless.

#### Repairs for later parts

> **Not built yet.**
> **Milestone:** `later`

Each run of the recovery task also does these things, after the repairs above:

- **Lost fan-out children.**
  It puts lost fan-out children back on the waiting list ([workflows.md](workflows.md#lost-children)).
  Putting a child back changes the child's record only and leaves the submitted job `running`.
  A lost child whose child record holds the marker of a job iteration that is not idempotent is not put back: its input is marked as failed, and the failed-input handler decides, as for a rescue.
  Under a cancel request, [a cancel that the recovery task finishes](stopping-and-cancellation.md#a-cancel-that-the-recovery-task-finishes) applies.

- **Scheduler-ending hooks that are still due.**
  It calls the [scheduler-ending hook](observability.md#the-scheduler-ending-hook) of each job record whose hook is due.
  It leaves a record whose terminal status is younger than a grace time, which is a setting, so that it does not race the call that follows the commit.
  The hook's own transaction locks the job record and checks the mark again, so a hook whose call is under way elsewhere does not run twice.

- **Long holds of a write lock.**
  It logs the warning for a pending submitted job that has held a write lock longer than the longest hold ([locks.md](locks.md#a-submitted-job-that-holds-a-write-lock)).

- **Cleanup.**
  It deletes the package's own finished Procrastinate jobs after their keeping time, and leaves those of the host app's own tasks.
  It deletes a job record with a terminal status after a keeping time ([job-record.md](job-record.md#how-long-a-job-record-is-kept)).
  The job definition sets this time for each kind of ending.
  When it sets none, or is retired, the default keeping time for that kind of ending holds.
  A job record whose scheduler-ending hook is still due is kept.
  It deletes the per-tenant rows of tenants who have had no submitted job for an idle time, their decayed usage included.
  The keeping time of finished Procrastinate jobs, the default keeping times of job records and the idle time are settings.

## Runtime

### Stalled Procrastinate jobs

A killed worker leaves its Procrastinate jobs with Procrastinate's status `doing`.
Procrastinate's workers write a heartbeat, and a Procrastinate job whose worker's heartbeat has stopped is stalled.
Of the stalled Procrastinate jobs, the recovery task takes only those of the package's own tasks.
It follows Procrastinate's [page on stalled jobs](https://github.com/procrastinate-org/procrastinate/blob/3.12.0/docs/howto/production/retry_stalled_jobs.md): it lists them as that page shows (checked 2026-12-08).
It does not run them again with the page's `retry_job`, for these reasons (Procrastinate 3.12.0, run on 2026-12-28):

- `retry_job` cannot run in the transaction that changes the job record.
- A stale worker that finishes the same Procrastinate job late would mark it as succeeded without a run.

It finds them by the heartbeat only, and never by how long a Procrastinate job has run, so a slow Procrastinate job is not taken from a live worker.

For each Procrastinate job it rescues, the recovery task does this in one transaction:

- It sets the job record's status to `pending`.
- It raises the submitted job's count of rescues, and sets the status to `failed` instead when the [limit on rescues](retries-and-limits.md#limits-on-a-submitted-job) is reached.
- It sets the status to `failed` instead when the job record holds the [marker of a job iteration that is not idempotent](loop.md#job-iterations-that-are-not-idempotent), with the reason that a change may have been only partly made.
- It raises the fencing token of the Procrastinate job's permit and locks ([locks.md](locks.md#holder-and-fencing-token)).
- For a submitted job that is not failed, it defers a new Procrastinate job and makes it the holder of the permit and the locks.

After the commit, the recovery task marks the stalled Procrastinate job as finished, with Procrastinate's status `failed`.
When this step is lost, the next run finds a stalled Procrastinate job that no permit names, and marks it as finished then.
A stale worker that later finishes the old Procrastinate job changes nothing, and the fencing token refuses its writes.

A submitted job that is not failed keeps its permit and its locks.
The new Procrastinate job continues from the state in its job record, so the job iterations since the last checkpoint run again.
None of them is a job iteration that is not idempotent, because such a job iteration has a checkpoint right before and right after it.
A submitted job that is failed here releases its permit and locks with the terminal status ([locks.md](locks.md#release)).
After the commit, the recovery task calls the submitted job's [scheduler-ending hook](observability.md#the-scheduler-ending-hook), as it does after every terminal status it sets.

The marker, the locks, the scheduler-ending hook, the cancel request and the fan-out child of this section come with the milestone `later`.

A stalled Procrastinate job of a submitted job or of a fan-out child that no permit names is not run again ([locks.md](locks.md#holder-and-fencing-token)).
The recovery task marks it as finished in Procrastinate, which accepts that for a Procrastinate job with the status `doing` ([`manager.py`](https://github.com/procrastinate-org/procrastinate/blob/3.12.0/procrastinate/manager.py) and [`schema.sql`](https://github.com/procrastinate-org/procrastinate/blob/3.12.0/procrastinate/sql/schema.sql), checked 2026-12-23), and changes no record.
Examples are one whose worker died right after its yield had committed, and one whose rescue committed but was cut before it marked the old Procrastinate job as finished.

A stalled Procrastinate job that a permit names, and whose submitted job has a cancel request, is not run again either: [a cancel that the recovery task finishes](stopping-and-cancellation.md#a-cancel-that-the-recovery-task-finishes) applies.

The rescue of a [fan-out child](workflows.md#fan-out-and-join)'s Procrastinate job changes that child's [child record](workflows.md#fan-out-and-join) only.
It raises the child's count of rescues, reads the child's marker and raises the fencing token of the child's permit and locks.
For a child whose input is not marked as failed, it defers a new Procrastinate job and makes it the holder of them.
The job record keeps the status `running`.
A child at the limit on rescues marks its input as failed with the reason.
A child whose marker is set marks its input as failed with the reason that a change may have been only partly made.
In both cases, except under a cancel request, the job definition's [failed-input handler](workflows.md#a-failed-input) decides what the failed input means for the submitted job, and the shipped default sets the submitted job's status to `failed`.

A stalled [wake-up](fairness.md#the-dispatcher) and a stalled tick of the recovery task are marked as finished and not run again, since the recovery run that finds them dispatches anyway.
What a killed wake-up leaves among the pending wake-ups is repaired by the same run ([The recovery task](#the-recovery-task), case "Missed dispatches").
A stalled tick of any other [periodic task](periodic-tasks.md#missed-periods) is run again, which comes with the milestone `later`.
It has no job record, so nothing else changes, and it takes its periodic task's lease like any tick, or ends at once when a later tick holds it.

## Settings and limits

The names and defaults of the settings that the first release reads are in [setup.md](../setup.md#settings-and-limits).

- **The schedule** of the recovery task and **the largest random delay** before a tick begins its work ([The recovery task](#the-recovery-task)).
- **The batch size** and **the amount of work per run** of each repair ([The recovery task](#the-recovery-task)).
- **The longest lock wait** of a statement ([The recovery task](#the-recovery-task)).
- **The longest time of a call of the publishing hook** in a write of the recovery task ([progress](observability.md#progress)).
- **Procrastinate's heartbeat**: Procrastinate's defaults are kept, a heartbeat every 10 seconds and a worker that counts as stalled after 30 seconds without one ([Stalled Procrastinate jobs](#stalled-procrastinate-jobs)).

### Further settings

> **Not built yet.**
> **Milestone:** `later`

- **The grace time** before a due scheduler-ending hook is called ([Repairs for later parts](#repairs-for-later-parts)).
- **The keeping time** of finished Procrastinate jobs, **the default keeping times** of job records with a terminal status, one per kind of ending, for a job definition that sets none, and **the idle time** after which a tenant's rows are deleted ([Repairs for later parts](#repairs-for-later-parts)).

## Operational notes

- **A permit of a killed worker stays taken until the recovery task runs next.**
  The time between two runs of the recovery task bounds how long a dead worker's permits and the dispatches behind them wait.
  A backlog of repairs that is longer than one run's amount of work takes several runs.
- **A lost dispatch or wake-up waits for the recovery task too.**
  The same time bounds how long a dispatch that failed after a release, or a wake-up that was lost, stays missed.
- **A missed scheduler-ending hook waits for the recovery task too.**
  A hook whose call a killed worker missed runs at the first run of the recovery task after the grace time, so what it writes, such as a notification, may come that much later.
  The hook comes with the milestone `later`.
- **A killed recovery tick delays the sweep by the stale time.**
  Until the lease of a killed recovery tick is stale, later recovery ticks end at once ([periodic-tasks.md](periodic-tasks.md#operational-notes)).
  In the first release there is no lease, and the next tick works as usual.
- **A worker for the system queue alone keeps the sweep on time.**
  On a worker that serves other queues too, a recovery tick waits while every worker slot is busy ([queues-and-priorities.md](queues-and-priorities.md#workers-and-queues)).
- **The heartbeat finds only a dead worker.**
  The heartbeat does not find a live worker that makes no progress, or one whose memory keeps growing.

## Decisions

- [ITER-0001 — Procrastinate as the job queue system](../decisions/ITER-0001-procrastinate-as-the-job-queue-system.md)

## References

All were read on 2026-12-08, except where an entry says otherwise.

- Procrastinate's [page on periodic tasks](https://github.com/procrastinate-org/procrastinate/blob/3.12.0/docs/howto/advanced/cron.md), read on 2026-12-10: how the workers defer the recovery task's ticks.
- Procrastinate's [page on stalled jobs](https://github.com/procrastinate-org/procrastinate/blob/3.12.0/docs/howto/production/retry_stalled_jobs.md): how stalled Procrastinate jobs are listed, and the `retry_job` that this doc does not use.
- Procrastinate 3.12.0's `retry_job`, `get_stalled_jobs` and `finish_job`, run on 2026-12-28 on PostgreSQL 18: each runs on Procrastinate's own pool in a transaction of its own, and `finish_job` does not check which worker calls it.
- Procrastinate 3.12.0's [`manager.py`](https://github.com/procrastinate-org/procrastinate/blob/3.12.0/procrastinate/manager.py) (`finish_job_by_id_async`) and [`schema.sql`](https://github.com/procrastinate-org/procrastinate/blob/3.12.0/procrastinate/sql/schema.sql) (`procrastinate_finish_job_v1`), read on 2026-12-23: a Procrastinate job with the status `todo` or `doing` can be finished from outside its worker.
- Oban Pro's [DynamicLifeline](https://oban.pro/docs/pro/1.6.4/Oban.Pro.Plugins.DynamicLifeline.html): rescue from records of live workers, a count of rescues, and the rescue of stuck workflows.
- The AWS Builders' Library on [timeouts, retries and backoff with jitter](https://builder.aws.com/content/3EumjoZascWd1oZiEgL8ORlv3qE/timeouts-retries-and-backoff-with-jitter): jitter on periodic work.

## See also

- [locks.md](locks.md) — the rows the sweep repairs.
- [periodic-tasks.md](periodic-tasks.md) — how a periodic task is declared, the lease of its ticks, and the rules of a tick.
- [stopping-and-cancellation.md](stopping-and-cancellation.md#a-worker-that-is-told-to-stop) — the Procrastinate job that Procrastinate aborts when the graceful timeout ends.
