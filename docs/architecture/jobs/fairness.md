---
title: Turns between tenants
summary: How the job scheduler shares the worker fairly between tenants and decides whose waiting work goes next.
layer: architecture
status: [implemented, specified]
milestone: first-release
priority: must
components: [jobs, storage]
tags: [background-jobs, fairness, multi-tenant]
related:
  - behavior/jobs.md
  - architecture/jobs/queues-and-priorities.md
  - architecture/usage-guard.md
  - architecture/jobs/submit.md
  - architecture/jobs/locks.md
  - architecture/jobs/loop.md
  - architecture/jobs/recovery.md
  - architecture/decisions/ITER-0001-procrastinate-as-the-job-queue-system.md
---

# Turns between tenants

Procrastinate runs its queue in the order of priority and arrival, and knows no tenants.
The [job scheduler](index.md) therefore keeps the pending work in its own waiting list, one per [tenant](index.md#the-boundary-of-the-job-scheduler), and dispatches a Procrastinate job to Procrastinate only when it may run.
These limits per tenant bound the work: the running-jobs limit, on how much of a tenant's work is dispatched at once, and the submitted-jobs limit, on how many of its submitted jobs may be pending, running ones not counted.
The running-jobs limit keeps one tenant from holding every worker slot while others wait, and a tenant who is alone may use the idle slots.
The next turn goes to the tenant who used the least lately, and work that has waited long moves ahead.
The pattern is a queue per tenant with a concurrency limit per tenant, with the fair-share rules of batch schedulers.
[References](#references) names the systems it follows.

## Context and scope

The job scheduler owns the waiting list, the permits, the limits and the dispatcher.
On every queue but the system queue Procrastinate holds only Procrastinate jobs that have a permit, so those queues stay short, and their `priority` values order them ([queues-and-priorities.md](queues-and-priorities.md)).
Other parts are in their own docs:

- The locks that the dispatcher gives to an entry that waits for them are in [locks.md](locks.md).
- How a submitted job gets onto the waiting list is in [submit.md](submit.md).
- Whether an external service can take a call now is the [usage guard](../usage-guard.md)'s answer, which the dispatcher only asks for.

## Requirements fulfilled

- [What a waiting job waits for](../../behavior/jobs.md#what-a-waiting-job-waits-for): [The pending reason](#the-pending-reason).
- [Pacing](../../behavior/jobs.md#pacing): [Permits](#permits) and [The dispatcher](#the-dispatcher).
- [An external service with problems](../../behavior/jobs.md#an-external-service-with-problems): [The dispatcher](#the-dispatcher) and [Latency-sensitive work that waits too long](#latency-sensitive-work-that-waits-too-long).
- [Waiting too long](../../behavior/jobs.md#waiting-too-long): [Latency-sensitive work that waits too long](#latency-sensitive-work-that-waits-too-long).

### Further requirements

> **Not built yet.**
> **Milestone:** `later`

- [Turns](../../behavior/jobs.md#turns): [The running-jobs limits](#the-running-jobs-limits) and [The order of turns](#the-order-of-turns).
- [A limit on waiting jobs](../../behavior/jobs.md#a-limit-on-waiting-jobs): [The submitted-jobs limit](#the-submitted-jobs-limit).

## Building blocks

### The waiting list

Everything that is to become a Procrastinate job waits on the waiting list of its tenant first:

- A submitted job that was just accepted by a [submit](submit.md).
- The rest of a submitted job after a yield.
- Each child of a fan-out, and the next stage of a workflow ([workflows.md](workflows.md)).
- The first stage of a submitted job that [starts over](workflows.md#starting-over).

A [periodic task](periodic-tasks.md) belongs to no tenant and does not use the waiting list: Procrastinate's periodic tasks defer its ticks to the system queue.
The submitted jobs that a tick submits wait on the waiting list of their tenant like any accepted submitted job.

An entry names its submitted job and says whether it is a batch job or a latency-sensitive job.
An entry of a submitted job that yielded because a lock was not free names the locks it waits for ([locks.md](locks.md#waiting-for-a-lock)).
An entry of a submitted job that was accepted to start after an earlier submitted job on the same target, or to supersede it, names that earlier submitted job ([locks.md](locks.md#a-second-submitted-job-on-the-same-target)).
Every entry carries the time it entered the list and, after a yield that has to wait, the time before which it is not dispatched.
A yield puts the rest of the submitted job at the back of its tenant's list.
Nothing is sent back from Procrastinate to the list: a Procrastinate job that Procrastinate holds has its permit and runs.

- **One place at a time.**
  A submitted job outside a fan-out, and each child of a fan-out, is in one place only at any time: it has one entry on the waiting list, or one live Procrastinate job, and never two of either or one of each.
  A live Procrastinate job is one that Procrastinate holds as waiting or running.
  A Procrastinate job that yields is over for this rule once its yield commits.
- **Enforced where entries are written.**
  Every write of an entry keeps the rule, whoever makes it: a submit, a yield, a stage that queues the next one, a start-over, a fan-out and a repair of the [recovery task](recovery.md#the-recovery-task).
  A write of a second entry for the same submitted job or child changes nothing.

### Permits

What a [permit](index.md#terms) is, and how it is given back and reclaimed, is in the overview's Terms.
This section adds the rules for batch and latency-sensitive permits.

In the first release every Procrastinate job of a submitted job has a permit, which is the lease that names its [holder and fencing token](locks.md#holder-and-fencing-token), and no count limits permits.
Batch permits, their pools and every count of permits come with the milestone `later`.

- **Batch permits, per batch pool.**
  The queues on which the Procrastinate jobs of batch jobs stand form one or more **batch pools**, and queues that share worker slots belong to the same pool.
  The Procrastinate jobs of batch jobs on one pool's queues together hold at most as many permits as there are worker slots that serve those queues.
  The exception is a permit given at once to a submitted job that holds a write lock ([The dispatcher](#the-dispatcher)), which may go over that number until it is released.
  The pools and each pool's total are settings, which match the worker slots that the worker services give those queues ([queues-and-priorities.md](queues-and-priorities.md#workers-and-queues)).
  By default every served queue but the system queue is in one pool, which fits a setup with one worker.
  Each served queue but the system queue belongs to exactly one pool, which the [startup check](queues-and-priorities.md#queues-and-priority-values) checks.
  A queue that a job definition names therefore counts in the pool of the worker slots that serve it: beside the batch queue on a shared worker, or in a pool of its own on a worker of its own.
  On a worker that serves other queues too, a Procrastinate job of a latency-sensitive job, or a system Procrastinate job, uses one of these slots while it runs.
  The dispatcher counts a pool's worker slots in use as the Procrastinate jobs with Procrastinate's status `doing` in the pool's queues, of every kind: those of batch and latency-sensitive jobs, and system Procrastinate jobs, ticks and wake-ups included.
  The pool's free batch permits are its total minus its held batch permits and minus those of its `doing` Procrastinate jobs that belong to no batch job.
  A [stalled Procrastinate job](recovery.md#stalled-procrastinate-jobs) keeps the status `doing` until the recovery task marks it as finished, or runs a stalled tick again, and counts until then.
  A rescue passes the permit on to the new Procrastinate job, so it stays among the held batch permits.
  A permit that a submitted job keeps during a short wait with a [write lock](locks.md#a-submitted-job-that-holds-a-write-lock) counts among the held batch permits.
  Batch work other than such a submitted job therefore never waits in Procrastinate's queue, where a later tenant's Procrastinate job would stand behind it.
- **What a take and a release guarantee.**
  Takes of permits that run at the same time never together pass a pool's batch total, a tenant's running-jobs limit or a fan-out's throttle.
  The one way over a batch total is the permit given at once to a submitted job that holds a write lock.
  A release is visible to the next take, so a permit that was given back is never counted as held.
  These guarantees are stated here once, for the one part of the job scheduler that takes and releases permits.
  How that part keeps them is its own choice and may change without a change to the rest: a count of the permit rows, one counter, or a counter kept in several stripes.
- **Latency-sensitive permits.**
  The Procrastinate job of a latency-sensitive job gets its permit whether a worker slot is free or not.
  It then stands in its queue with `priority` 20.
  On a worker that also serves a queue of batch work, that puts it above the 10 of batch work, and a running batch job on that worker yields to it at its next checkpoint, unless it holds a write lock ([locks.md](locks.md#a-submitted-job-that-holds-a-write-lock)).
- **Periodic tasks** take no permit.
  Their ticks belong to no tenant, so no limit per tenant counts them ([periodic-tasks.md](periodic-tasks.md#a-tick)).

### The running-jobs limits

> **Not built yet.**
> **Milestone:** `later`

A running-jobs limit bounds how much of one tenant's work is dispatched at the same time, which is the work that runs or stands in Procrastinate's queue.
It counts permits, and it does not limit how much of the tenant's work may be pending.

- **Another tenant's batch work waits.**
  This one condition turns on both the running-jobs limit and the yield at the end of a [slice](loop.md#checkpoints-and-the-slice).
  For a given tenant and batch pool, another tenant's batch work waits when that other tenant holds fewer of the pool's batch permits than the running-jobs limit and has a batch entry for the pool's queues of which all of these hold:

  - Its time has come.
  - It names no lock that it waits for.
  - It names no earlier submitted job that has not ended.
  - For a child of a fan-out with a throttle, the fan-out is under its throttle.

  The answer comes from the job scheduler's stored values alone: the usage guard is not asked, so the loop's read at a checkpoint makes no `check` call.
  The tenant's own entries, latency-sensitive entries, entries whose time has not come and entries that wait for a lock or for an earlier submitted job do not count.
  Latency-sensitive work gets worker slots through its `priority` value and the hand-over at a checkpoint, which is a separate rule ([queues-and-priorities.md](queues-and-priorities.md#batch-jobs-and-latency-sensitive-jobs)).

- **The running-jobs limit.**
  The **running-jobs limit** is the number of one batch pool's permits that one tenant's batch jobs may hold while another tenant's batch work waits for that pool.
  While no other tenant's batch work waits, the limit does not apply, and one tenant's batch jobs may burst into every batch permit.
  While it waits, a tenant at or above the limit gets no further permit.
  That tenant's running submitted jobs go on to the end of their slice and then yield, which brings the tenant back under the limit.
  A submitted job that [holds a write lock](locks.md#a-submitted-job-that-holds-a-write-lock) first finishes its writes.

- **The running-jobs limit for latency-sensitive work.**
  One tenant's latency-sensitive jobs hold at most a small number of permits, which is a limit of its own and always applies.
  It keeps one person's many requests from filling every worker slot.
  The Procrastinate job of a latency-sensitive job takes no permit under the batch limit, so a person never waits for one of their own batch jobs to give a permit back.

- **A limit that is lowered.**
  A lower limit stops new dispatches to a tenant above it.
  That tenant's running Procrastinate jobs go on to their next yield, and their submitted jobs go back to the waiting list; no submitted job is ended.

- **The throttle of a split submitted job.**
  A submitted job that fans out may bound how many of its own children hold a permit at once, so one split submitted job does not take the tenant's whole running-jobs limit ([workflows.md](workflows.md#fan-out-and-join)).

### The submitted-jobs limit

> **Not built yet.**
> **Milestone:** `later`

The **submitted-jobs limit** is the number of pending submitted jobs that one tenant may have.
It counts pending submitted jobs only: a running submitted job does not count, because the [running-jobs limits](#the-running-jobs-limits) bound running work.
It is admission control: the [submit](submit.md#the-checks) checks it, and nothing else does.

- **One limit for batch jobs and one for latency-sensitive jobs.**
  Each counts only the tenant's pending submitted jobs of its own kind, as [A limit on waiting jobs](../../behavior/jobs.md#a-limit-on-waiting-jobs) needs.
- **It counts submitted jobs.**
  A submitted job counts once while its status is `pending`, whether it was never dispatched or yielded, and not while its status is `running`.
  The stages and fan-out children of a submitted job are not submitted and do not count.
  A submitted job whose fan-out children wait stays `running` ([job-record.md](job-record.md)), so it does not count again.
- **At the limit, a submit is refused.**
  The answer gives the reason that [A limit on waiting jobs](../../behavior/jobs.md#a-limit-on-waiting-jobs) names.
  The [host app's own submit](submit.md#the-call) then leaves a job record with the status `refused` ([submit.md](submit.md#further-answers)).
- **A declined or superseding second submitted job on the same target adds nothing.**
  A declined submit makes no submitted job, and a superseding submitted job takes the place of the pending submitted job it supersedes ([locks.md](locks.md#a-second-submitted-job-on-the-same-target)).
  A second submitted job that the overlap rule allows beside the earlier one, or after it, counts like any new submitted job.
- **A limit that is lowered** refuses new submits and ends no pending submitted job.

### The order of turns

> **Not built yet.**
> **Milestone:** `later`

When a batch permit of a pool is free and several tenants have an entry for that pool that may run, the next permit goes to the tenant with the lowest turn value.
The turn value is one per tenant, the same for every pool.
The turn value has these parts:

- **Decayed usage.**
  For each tenant the job scheduler keeps one running sum of the charged costs that the usage guard's `settle` call returned for the tenant's job iterations ([usage-guard.md](../usage-guard.md#the-calls)).
  The sum halves with every half-life that passes, so what a tenant used lately weighs more than what it used long ago.
  Each `settle` call first decays the sum for the time since its last change, read from the database clock, and then adds the new cost.
  The sum counts the tenant's batch jobs and latency-sensitive jobs alike, although only batch permits are given out by it.
  A job iteration that calls no external service adds nothing.
- **Age.**
  The age of a tenant's turn is the time that its oldest entry that may run has been on the waiting list, in seconds.

The turn value is the decayed usage minus the age times the age weight.
It carries out [Turns](../../behavior/jobs.md#turns): the decayed usage puts the tenant who used least lately first, and every second of waiting lowers a tenant's turn value, so waiting work comes first in the end however much its tenant used.
Between tenants with the same turn value, the one whose oldest entry has waited longest comes first.
Within one tenant's list, the oldest entry that may run comes first.

The age weight is how much charged cost one second of waiting makes up for, and zero turns the age off.

### The dispatcher

The dispatcher moves entries from the waiting list to Procrastinate.

In the first release it gives each latency-sensitive entry a permit once the entry's time has come and the usage guard's `check` says "go".
It then runs when an entry joins a list, when a wake-up runs and each time the recovery task runs.
The steps for write locks, for batch work and for the running-jobs limits, and the runs after a release or an ending, come with the milestone `later`.

The dispatcher runs each time one of these happens:

- A permit or a lock is released.
- An entry joins a list, which for a submit with the caller's session is [after the caller's commit](../setup.md#the-dispatch-after-a-callers-commit).
- An entry's time comes.
- A submitted job that an entry waits for ends.
- The [recovery task](recovery.md#the-recovery-task) runs.
- A Procrastinate job in a batch pool's queues ends, and the dispatcher runs after that Procrastinate job's commit.
  This includes a tick or a wake-up, which releases no permit.

A run after a submit or a yield begins with no further entry once it has taken 5 seconds, a fixed value, so it keeps no caller and no worker slot for long.
The [recovery task](recovery.md#the-recovery-task) makes up for the entries that are left.

An entry may run when all of these hold:

- Its time has come.
- The locks it waits for can be given to it ([locks.md](locks.md#waiting-for-a-lock)).
- The earlier submitted job it waits for has a terminal status ([locks.md](locks.md#a-second-submitted-job-on-the-same-target)).
- When its next job iteration calls an external service, the usage guard's `check` call says "go" for that job iteration's usage items.
- For a child of a fan-out with a throttle, fewer of the fan-out's children hold a permit than the throttle allows.

The dispatcher makes the `check` call with the usage items that the job definition gives from the submitted job's saved state and its input.
On a "not now" it sets the entry's time to the retry time of the answer, so it does not ask again before then.
An entry whose next job iteration calls no external service is not checked.
Neither is one whose saved state cannot be read or gives no usage items because of an error: it is dispatched, and the loop meets the same problem and [ends or retries](releases.md#the-saved-states-version) the submitted job.

The `check` call runs [outside any transaction of the dispatcher](../setup.md#the-usage-guards-calls), so the dispatcher works on an entry in these steps:

1. It reads the entries whose time has come, and ends that read.
2. It makes the `check` call.
3. It claims the entry in a transaction, and looks again there whether the entry is still due.
   An entry that is no longer due is left as it is.
   So is one whose job record another transaction has locked: its holder works on it, and the next run of the recovery task makes up for a holder that died.
   Otherwise the transaction gives the entry its permit after a "go", or writes the entry's new time after a "not now".

A **wake-up** runs the dispatcher when an entry's time comes.
It is a Procrastinate job that belongs to no submitted job: it has no job record, takes no permit and no lock, and does nothing but run the dispatcher.

- **Deferred with the entry's time.**
  Whatever sets an entry's time defers a wake-up that is due at that time, in the same transaction.
  That is a yield that has to wait, such as one after a rate-limited or temporary error or a "not now" at a reserve, and the dispatcher's own "not now" from a `check` call.
- **One pending wake-up per tenant.**
  A tenant needs one pending wake-up only, due at the earliest time among its entries.
  Nothing is deferred while the tenant has a pending wake-up that is due at or before the new time.
  A wake-up that runs and leaves entries of its tenant with a later time defers the next wake-up for the earliest of them.
  The job scheduler keeps each tenant's pending wake-up, with its time, among its own rows.
- **On the system queue.**
  A wake-up is a system Procrastinate job on the system queue, which waits for a worker slot as [queues-and-priorities.md](queues-and-priorities.md#queues-and-priority-values) says, and for which no running submitted job yields ([batch jobs and latency-sensitive jobs](queues-and-priorities.md#batch-jobs-and-latency-sensitive-jobs)).

Each run of the dispatcher works in this order:

1. It dispatches every entry that may run of a submitted job that [holds a write lock](locks.md#a-submitted-job-that-holds-a-write-lock), ahead of all other entries.
   No limit per tenant and no order of turns applies to such an entry, and its Procrastinate job gets `priority` 30 ([queues-and-priorities.md](queues-and-priorities.md)).
   The entry needs no new permit when its submitted job kept the one it had during a short wait.
   An entry whose submitted job gave its permit back gets a new permit at once, also when every batch permit is taken, and then waits in Procrastinate's queue for the next free worker slot.
2. It gives a latency-sensitive entry that may run a permit, as long as its tenant is under the running-jobs limit for latency-sensitive work.
3. For each batch pool, while a permit of the pool is free, it picks the next tenant by [the order of turns](#the-order-of-turns) among the tenants who may get a permit of the pool under [the running-jobs limit](#the-running-jobs-limits).
4. It gives that tenant's oldest entry for the pool that may run a permit.

Giving an entry a permit is one transaction: it removes the entry, writes the permit, takes the locks the entry waits for and defers the Procrastinate job on its submitted job's queue with its `priority` value.

The dispatcher keeps these guarantees:

- **A release is followed by a dispatch.**
  A permit or a lock that is released is given to an entry that may run without waiting for the sweep.
- **A dispatch does not wait for long.**
  A statement of the dispatcher that waits for a lock of the database longer than the longest lock wait, a [setting](../setup.md#settings-and-limits), fails, and its dispatch with it.
- **A failed dispatch undoes nothing else.**
  A dispatch that fails never undoes the release, the yield or the state save that came before it, and the run goes on with the next entry.
  The released permit or lock stays free.
- **The sweep is the safety net.**
  A dispatch that was lost, by a failure or a crash after a release, or a wake-up that was lost or is late, is made up by the recovery task's missed dispatches ([recovery.md](recovery.md#the-recovery-task)).
- **Runs at the same time.**
  Two runs of the dispatcher at the same time never dispatch the same entry twice, and their takes keep the guarantees of [Permits](#permits) and of [taking locks](locks.md#taking-locks).

Whether a release and the dispatch after it share a transaction is the code's choice, as long as these guarantees hold.

```mermaid
sequenceDiagram
    participant L as Waiting lists
    participant Q as Procrastinate
    participant W as Worker slot
    Note over L,W: Batch jobs of tenants A and B, one worker slot, running-jobs limit 1
    L->>Q: A1 gets the permit
    Q->>W: A1 runs job iterations
    Note over L: A2 and B1 wait
    W->>L: checkpoint: slice used and B1 waits, so A1 yields to the back of A's list
    L->>Q: B1 gets the permit: B's turn value is lower
    Q->>W: B1 runs job iterations
    Note over L: P of tenant A is latency-sensitive
    L->>Q: P gets a latency-sensitive permit
    W->>L: checkpoint: P waits for a slot, so B1 yields
    Q->>W: P runs to its end
    L->>Q: the next batch entry by the order of turns
```

### The pending reason

While a submitted job is pending, its job record keeps a **pending reason**: a short code for what the submitted job waits for.
Only the reason that was found last is kept.
A new entry, and one after a stop of the worker or a repair, has no reason until the dispatcher finds one.
The first release has the reasons `retry-time`, `usage-guard` and `worker-slot`, and the others come with the milestone `later`.
A running submitted job whose fan-out children wait has no pending reason ([job-record.md](job-record.md)).

- **`retry-time`**: the time before which its entry is not dispatched, after a failed call.
  A wake-up runs the dispatcher at that time.
- **`usage-guard`**: the usage guard, which said "not now".
  The record also keeps the reason code of that answer.
- **`lock`**: a lock that is not free.
- **`earlier-job`**: an earlier submitted job on the same target, which it starts after or supersedes ([locks.md](locks.md#a-second-submitted-job-on-the-same-target)).
- **`permit`**: a permit, because its tenant is at a running-jobs limit or its fan-out is at its throttle.
- **`turn`**: its tenant's turn, because every batch permit is taken or other tenants come first.
- **`worker-slot`**: a free worker slot, while it is dispatched and stands in Procrastinate's queue.

A yield writes the reason with the entry, and the dispatcher writes it when it passes an entry over for a new reason.
Logs carry the pending reason, and later operator tools can show it.
It is there for the [host app](../glossary.md) and its operator ([What a waiting job waits for](../../behavior/jobs.md#what-a-waiting-job-waits-for)).

### Latency-sensitive work that waits too long

The **waiting time limit** of latency-sensitive jobs counts from the time the latency-sensitive job was submitted, which is when the person made the request ([job-record.md](job-record.md)).
A latency-sensitive job that is pending once that time has passed is ended, as [Waiting too long](../../behavior/jobs.md#waiting-too-long) says: its status becomes `failed` with the reason that it waited too long.
This holds for a latency-sensitive job that never ran and for one that ran and yielded, whatever its [pending reason](#the-pending-reason), the wait in Procrastinate's queue for a worker slot included.
A running latency-sensitive job is not stopped by this limit.
It is separate from the [limit on waiting](retries-and-limits.md#the-limit-on-waiting), which holds for every submitted job and counts from its last progress.

## Settings and limits

- **The waiting time limit** of latency-sensitive jobs: read by [Latency-sensitive work that waits too long](#latency-sensitive-work-that-waits-too-long).
- **The longest lock wait**: read by [The dispatcher](#the-dispatcher).

### Further settings

> **Not built yet.**
> **Milestone:** `later`

- **The batch pools and each pool's total of batch permits**: read by [Permits](#permits), and checked by the [startup check](queues-and-priorities.md#queues-and-priority-values).
- **The running-jobs limit, and the running-jobs limit for latency-sensitive work**: read by [The running-jobs limits](#the-running-jobs-limits) and [The dispatcher](#the-dispatcher).
- **The submitted-jobs limits for batch and for latency-sensitive jobs**: read by [The submitted-jobs limit](#the-submitted-jobs-limit).
- **The half-life and the age weight**: read by [The order of turns](#the-order-of-turns).

The job scheduler reads a tenant's limits in one place, by tenant, so a value per tenant can take the place of a setting without a change to these rules.

## Operational notes

- **Rows of idle tenants.**
  An entry is deleted when it is dispatched, and a permit is deleted when it is released.
  What becomes of the other rows of a tenant is in [recovery.md](recovery.md#repairs-for-later-parts).

- **What looks across tenants.**
  The job records, the child records, the waiting lists, the permits, the wake-ups and the decayed usage are kept per tenant.
  These parts look across tenants:

  - The order of turns.
  - The total of batch permits of each pool.
  - The dispatcher's pass for submitted jobs that hold a write lock.
  - The sign that another tenant's batch work waits.
  - The lock rows of resources that several tenants' work can reach, such as a shared document ([locks.md](locks.md#resources)).

  The lock rows are the one table of the job scheduler in which rows of several tenants meet under one key.
  A split of the job scheduler's state by tenant therefore keeps the lock rows of such resources in one shared place, or behind one part that every split asks.

- **A single worker slot.**
  With one slot and one batch pool there is one batch permit, so another tenant gets a turn only when the running batch job yields, for any reason, or ends.
  A submitted job that keeps its permit during a short wait with a write lock then keeps all other batch work waiting, for at most the longest wait with a kept permit ([locks.md](locks.md#a-submitted-job-that-holds-a-write-lock)).

## Decisions

- [ITER-0001 — Procrastinate as the job queue system](../decisions/ITER-0001-procrastinate-as-the-job-queue-system.md)

## References

All were read on 2026-12-08, except where an entry says otherwise.

- Hatchet's [concurrency strategies](https://docs.hatchet.run/home/concurrency) and its post on [multi-tenant queues in Postgres](https://hatchet.run/blog/multi-tenant-queues): a queue per key with a number of slots per key, and a group that arrives late neither gets the turns it missed nor waits behind the backlog.
- Oban Pro's [engine](https://oban.pro/docs/pro/Oban.Pro.Engine.html): a global limit partitioned by tenant, `burst` that lets a partition use free capacity, and a `weight` per job for fairness by cost.
- Sidekiq Enterprise's [rate limiting](https://github.com/sidekiq/sidekiq/wiki/Ent-Rate-Limiting): the concurrent limiter.

The Slurm pages were read on 2026-12-09, in the docs of Slurm 26.11.

- Slurm's [multifactor priority](https://slurm.schedmd.com/priority_multifactor.html): `PriorityDecayHalfLife`, by which past usage counts for less over time, and the age factor, which grows with the time a job has been eligible to run.
- Slurm's [resource limits](https://slurm.schedmd.com/resource_limits.html): `MaxJobsPerUser`, a limit on a user's running jobs, beside `MaxSubmitJobsPerUser`, a limit on the jobs a user may have submitted.
- Slurm's [job reason codes](https://slurm.schedmd.com/job_reason_codes.html): a pending job shows the one reason the scheduler met last.

## See also

- [submit.md](submit.md) — how a submitted job gets onto the waiting list.
- [locks.md](locks.md) — the locks on resources, and the bookkeeping that permits and locks share.
- [queues-and-priorities.md](queues-and-priorities.md#batch-jobs-and-latency-sensitive-jobs) — how batch and latency-sensitive jobs differ.
