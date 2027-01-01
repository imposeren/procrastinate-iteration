---
title: Locks on resources
summary: How the job scheduler keeps apart submitted jobs that read and write the same resource.
layer: architecture
status: [implemented, specified]
milestone: first-release
priority: must
components: [jobs, storage]
tags: [background-jobs, locking, data-model]
related:
  - behavior/jobs.md
  - architecture/jobs/fairness.md
  - architecture/jobs/submit.md
  - architecture/jobs/loop.md
  - architecture/jobs/recovery.md
  - architecture/jobs/workflows.md
  - architecture/decisions/ITER-0001-procrastinate-as-the-job-queue-system.md
  - architecture/jobs/stopping-and-cancellation.md
---

# Locks on resources

A **resource** is one thing that submitted jobs read and write, such that a read beside a write would get it wrong.
It is part of the [job scheduler's interface to the host app](index.md#the-boundary-of-the-job-scheduler).
A submitted job that reads a resource holds a shared **read lock** on it for as long as that read takes, and a submitted job that writes it holds an exclusive **write lock** from just before its first write until its writes to that resource are done.
A rule that every submitted job keeps prevents deadlock ([No deadlock](#no-deadlock)), and most submitted jobs keep it simply by doing all their reads before their first write.
Readers share a resource, a writer has it alone, and a writer that waits goes ahead of readers that come after it.
A submitted job that holds a write lock keeps writing until it has released the lock, and goes ahead of all other work when it has to stop on the way.
Each lock on a resource is a readers–writer lock with writer preference.
Locks and [permits](fairness.md#permits) are rows in the [host app](../glossary.md)'s database that name their holder, so a leftover can always be found and repaired.

## Context and scope

The [job scheduler](index.md) owns the locks on resources ([ITER-0001](../decisions/ITER-0001-procrastinate-as-the-job-queue-system.md#consequences)).
Each job definition's design doc lists the resources the job definition reads and writes, and names the overlap rule that decides what a second submitted job on the same target does.
The first release takes no lock on a resource.
A job definition names its resources there too, each as a read or a write for the whole submitted job, and the job scheduler does not read them.
Where each read starts and ends, and where the first and the last write come, are named once the locks are built.
Locks are separate from worker slots.
A batch job hands its worker slot to latency-sensitive work at a checkpoint and keeps its read locks while it does ([queues-and-priorities.md](queues-and-priorities.md#batch-jobs-and-latency-sensitive-jobs)).
What a host app can rely on while a request waits is in the [job rules](../../behavior/jobs.md#one-change-to-a-resource-at-a-time).

## Requirements fulfilled

- [Starting the same work again](../../behavior/jobs.md#starting-the-same-work-again): [A second submitted job on the same target](#a-second-submitted-job-on-the-same-target).

### Further requirements

> **Not built yet.**
> **Milestone:** `later`

- [One change to a resource at a time](../../behavior/jobs.md#one-change-to-a-resource-at-a-time): [Resources](#resources), [Read locks](#read-locks), [Write locks](#write-locks) and [Waiting for a lock](#waiting-for-a-lock).
- [Asking before replacing](../../behavior/jobs.md#asking-before-replacing): [A second submitted job on the same target](#a-second-submitted-job-on-the-same-target).

## Building blocks

### Resources

> **Not built yet.**
> **Milestone:** `later`

- **Named from the submitted job's input.**
  The job definition names the resources a submitted job reads and writes, from the submitted job's input.
  Which things are resources is the host app's to decide.
- **A key names the thing alone.**
  A resource's key is the kind of the host app's thing and its ID, such as a document in an external service with the ID that the host app gives that document.
  The key holds nothing of the job definition or the submitted job, so every job definition that names the thing gives the same key.
  An import, an export and a clean-up that write one document therefore lock one resource and exclude each other.
- **The ID is the host app's own.**
  The host app gives each thing in an external service one ID, which stands for the service and the service's ID of the thing alone and holds no tenant's data.
  The key holds that ID, and never the service's ID of the thing.
  A job definition whose input names such a thing finds the host app's ID before its submitted job takes a lock, and makes it when the host app has not seen the thing.
  A thing that is still to be created in the external service has no ID yet.
  The submitted job that creates it takes the thing's locks once the thing has its ID, and its job definition's design doc says what keeps the creation apart from other work.
- **One key across tenants for a shared thing.**
  A thing that the work of several tenants can reach has one key for all of them.
  Two tenants who both change one shared document lock the same key, so their writes to it are kept apart.
  A thing that belongs to one tenant has that tenant in its ID.
  An example is a copy of a document that the host app stores per tenant: each tenant's copy is a resource of its own.
- **Lock rows are not per tenant.**
  The lock rows of resources that several tenants can reach are the one place where rows of several tenants meet under one key ([fairness.md](fairness.md#operational-notes)).
- Locks keep the job scheduler's own submitted jobs apart.
  A change made in the external service itself is outside them ([Edits made outside the job scheduler](#edits-made-outside-the-job-scheduler)).

### Read locks

> **Not built yet.**
> **Milestone:** `later`

- **Shared.**
  Any number of submitted jobs hold a read lock on one resource at the same time.
- **Taken when a read starts.**
  The loop takes the read lock before the first job iteration of a read, such as the first page of a long document.
- **Held until that read is done.**
  The lock stays held across checkpoints and yields until the last job iteration of the read has finished.
  It is never handed to a writer in the middle of a read, so a read sees the resource in one state from its first job iteration to its last.
- **Released when the reading ends.**
  The loop releases the read lock after the last job iteration of the read, and not at the end of the submitted job.
  So a submitted job that then works on for a long time holds no writer back.

### Write locks

> **Not built yet.**
> **Milestone:** `later`

- **Exclusive.**
  While a submitted job holds a write lock on a resource, no other submitted job holds a read lock or a write lock on it.
- **Taken as late as possible.**
  The loop takes the write lock just before the submitted job's first write to the resource.
  A submitted job that reads and calculates for a long time before it writes holds no reader and no other writer back until then.
- **Held until the writes are done.**
  The lock stays held across checkpoints and yields until the submitted job's last write to the resource has finished.
  It is not handed over from a running submitted job to a waiting one.
- **Last and short.**
  A submitted job does its reads and its calculation before its first write, so the time under a write lock is the time of the writes alone.
- **Released when the writing ends.**
  The loop releases the write lock after the submitted job's last write to the resource, and not at the end of the submitted job.
  Each job definition's design doc says where that last write comes.
- **The holder may read.**
  A submitted job that holds the write lock on a resource reads that resource without a read lock.

### A submitted job that holds a write lock

> **Not built yet.**
> **Milestone:** `later`

A write lock keeps every other submitted job off its resource, readers included.
A holder that stood on the waiting list behind other tenants' work would keep the resource locked for all of them, which is the priority inversion of operating systems.
The job scheduler therefore treats a submitted job that holds a write lock in its own way, from the job iteration that takes the lock until the one that releases it.
The answer is priority inheritance: the holder goes ahead of the work that waits behind it.

- **No voluntary yield.**
  The submitted job does not yield at the end of its [slice](loop.md#the-slice), for another tenant's turn, or to hand its worker slot to latency-sensitive work.
  It goes on with its job iterations until it has released the write lock.

- **Forced yields still happen.**
  The submitted job yields when it cannot go on: the usage guard says "not now", the worker is told to stop, a failed call is retried, or the next job iteration needs a lock that is not free ([loop.md](loop.md#yields)).

- **It keeps its permit only for a short wait.**
  After a forced yield the submitted job keeps its permit while its wait stays within the **longest wait with a kept permit**, a short time that is a setting.
  This covers a "not now" from the usage guard, such as a cooldown, a retry after a temporary or unexpected error, and a stop of the worker.
  The kept permit names no Procrastinate job until the entry is dispatched.
  The wait counts from the forced yield.
  Once a retry time that the submitted job gets, at the yield or from the usage guard's `check` operation that the dispatcher calls, lies past that limit, the permit is given back in the same transaction.
  A [wake-up](fairness.md#the-dispatcher) runs the dispatcher when the entry's time comes, so the kept permit is used again as soon as the wait ends, and not only at the next sweep of the [recovery task](recovery.md#the-recovery-task).

- **A wait that gives the permit back at once.**
  These forced yields give the permit back at once:

  - A yield after a [rate-limited error](retries-and-limits.md#typed-errors), which the external service answered with a `Retry-After` time, whichever [scope](retries-and-limits.md#typed-errors) the error names.
    Nobody can call the external service at that scope before that time anyway.
  - A yield for a lock that is not free, as the [rule against deadlock](#no-deadlock) needs.

- **It is dispatched first.**
  Once the entry of such a submitted job may run, the [dispatcher](fairness.md#the-dispatcher) dispatches it ahead of every other entry, past other tenants' turns, the limits per tenant and the order of the waiting list.
  Its Procrastinate job stays on its submitted job's queue with the [priority of a write-lock holder](queues-and-priorities.md#queues-and-priority-values), so a worker that serves that queue takes it ahead of batch and latency-sensitive work.
  This holds whether the submitted job kept its permit or gave it back.

- **The longest hold.**
  The longest time a submitted job may hold a write lock is a setting.
  The loop at each checkpoint, and the recovery task for a submitted job that is pending, log a warning for a submitted job that has held a write lock longer ([observability.md](observability.md#logs)).
  The warning takes the lock from nobody: only the submitted job's [limits](retries-and-limits.md#limits-on-a-submitted-job) end the hold.

A submitted job that holds only read locks yields as any submitted job does.
A [fan-out child](workflows.md#fan-out-and-join) counts as a submitted job of its own for these rules.

### A second submitted job on the same target

Two submitted jobs of the same job definition on the same target, such as two imports into one document, are one source of two writes to one resource.
They are not the only one: submitted jobs of different job definitions, and submitted jobs of different tenants on a shared resource, write one resource too, and the write lock keeps all of these apart.
For two submitted jobs of the same job definition on the same target, the job scheduler also settles in [`submit`](submit.md#the-checks), before the second submitted job is queued, which of them runs.
No submitted job checks at its write whether another submitted job wrote the resource in between.
Each job definition supplies an **overlap rule** for this, and its design doc names it.
The overlap rule is asked at each submit which finds an earlier submitted job on the same target that has not ended.
It gives one of the answers below, and the job scheduler ships a ready-made preset for each answer, so most job definitions name a preset and write no rule of their own.
"Overlap rule" and the names of the answers and the presets are terms of this design, and do not prescribe names in the code.
What the submit answers in each case is in [submit.md](submit.md#the-answers).

The first release has the preset "decline" only.
The other answers and presets, the input identity and a job definition's own rule come with the milestone `later`.

- **Decline.**
  The submit of the second submitted job is declined while the earlier submitted job is pending or runs.
- **Supersede.**
  The second submitted job replaces the earlier one, but only when the submit allows superseding ([submit.md](submit.md#further-arguments)).
  Without that, the second submitted job is not accepted, so that the person can be asked first ([Asking before replacing](../../behavior/jobs.md#asking-before-replacing)).
  With it, the second submitted job is accepted, and the job scheduler sets the cancel request of the earlier submitted job, with the reason that a newer submitted job replaced it.
  The earlier submitted job stops at its next checkpoint, like any cancelled submitted job ([stopping-and-cancellation.md](stopping-and-cancellation.md#cancellation)).
  The new submitted job does not start before the earlier one has ended, as for **Allow both, after the earlier one**: its entry on the waiting list names the earlier one, and the [dispatcher](fairness.md#the-dispatcher) passes the entry over until the earlier one's job record has a terminal status.
  Until then the new one is pending with the [pending reason](fairness.md#the-pending-reason) `earlier-job`.
  An earlier one that no worker runs is cancelled at once, so the new one waits only for an earlier one that runs, until its next checkpoint.
  The new one therefore starts from a settled state: the earlier one neither writes the target nor changes anything else once the new one has started.
- **Allow both.**
  The second submitted job is accepted beside the earlier one, for work that may run more than once on the same target.
  Neither submitted job is declined or cancelled, and the two take turns on the target's locks like any two submitted jobs.
  A write lock still keeps their writes apart.
- **Allow both, after the earlier one.**
  The second submitted job is accepted and does not start before the earlier submitted job has ended, for work in which each run builds on the run before it.
  The second submitted job's entry on the waiting list names the earlier submitted job.
  The [dispatcher](fairness.md#the-dispatcher) passes the entry over until the earlier submitted job's record has a terminal status, whichever status that is.
  Until then the second submitted job is pending with the [pending reason](fairness.md#the-pending-reason) `earlier-job`.
  Neither submitted job is declined or cancelled.

The job scheduler finds an earlier submitted job by the tenant, the job definition and the target, which the job definition derives from the submitted job's input.
The target is text, and the job scheduler sets no limit on its length.
A target that the database refuses raises the database's own error from the submit, and an empty target is an ordinary value.

These rules hold for every overlap rule, a preset or a job definition's own:

- **What the rule reads.**
  The rule decides from the earlier submitted job's record and the new submitted job's input, the input identity of each included.
- **A decision only.**
  The rule runs inside the [transaction of the submit](submit.md#one-transaction).
  It calls no external service and changes nothing itself: the job scheduler carries its answer out.
- **Several earlier submitted jobs.**
  After "allow both" a target can have several submitted jobs that have not ended.
  The rule is then asked about the newest of them, and its answer holds for all: a superseding submitted job cancels each of them and, like a submitted job that starts after the earlier one, waits for each of them to end.
  Submitted jobs that each start after the earlier one therefore run in the order they were submitted.

The presets are:

- **Decline**, **supersede**, **allow both** and **allow both, after the earlier one**, each of which always gives the answer of its name.
- **By input identity**, which picks between declining and superseding at each submit.

The **input identity** is a value by which a rule may decide.
The job definition computes it in the transaction of the submit ([interfaces.md](interfaces.md#what-a-job-definition-supplies)).
The job record keeps the input identity as one general field ([job-record.md](job-record.md)), and the preset "by input identity" compares the new submitted job's with the earlier submitted job's.
When the two differ, the new submitted job supersedes the earlier one, or the submit answers that it would, as for **Supersede**.
When they are the same, the new submitted job is declined.
A job definition's own rule may compare the input identities in the same way, and give any of these answers.
A job definition whose rule does not read the input identity computes none.

The overlap rule, its answers, its rules and its presets are one mechanism, which [periodic tasks](periodic-tasks.md#the-overlap-rule) use too, for the submitted jobs that their ticks submit.
A periodic task's overlap rule differs only in this:

- It decides about the periodic task's own earlier submitted jobs only, and the job definition's rule decides about any other earlier submitted job.
- It supersedes without the argument that allows superseding, because its declaration is the permission.

## Runtime

### Taking locks

> **Not built yet.**
> **Milestone:** `later`

The loop takes a lock at a job iteration boundary, before the job iteration that needs it.
Only a lock on a resource that a [commit step](loop.md#the-commit-step) has just made is taken in the transaction of that step.

- **A free lock is taken at once.**
  A read lock is free when no submitted job holds or waits for a write lock on the resource.
  A write lock is free when no other submitted job holds a lock on the resource and no other entry on the waiting list has waited longer for a write lock on it.
- **Takes at the same time.**
  Takes that run at the same time never give out locks that exclude each other: a resource never has two writers, or a writer beside a reader.
  A release is visible to the next take.
  How the job scheduler keeps this is its code's choice, as for [permits](fairness.md#permits).
- **Locks needed together are one step.**
  Locks that a submitted job needs at the same moment, such as the read lock on a document with the write lock on its stored copy, are taken in one transaction, all or none.
  A submitted job never holds some locks of such a step while it waits for the others.
- **One fixed order.**
  A transaction that takes a permit and locks takes the permit first and then the locks in the order of their resource keys.
  Two transactions that need the same rows therefore never wait for each other in a circle.
- **Held across yields.**
  A yield keeps the locks.
  The submitted job's later Procrastinate jobs find the locks already held by their submitted job.

### Waiting for a lock

> **Not built yet.**
> **Milestone:** `later`

- **A submitted job that waits holds no permit.**
  When a lock is not free, the loop [yields](loop.md#yields), and the submitted job's entry on the waiting list names the locks it waits for.
  The [dispatcher](fairness.md#the-dispatcher) gives the entry a permit and those locks in one transaction, as soon as they are free.
  This also holds for a latency-sensitive job, and for a submitted job of the same tenant as the holder.
- **Writers before new readers.**
  Once an entry waits for a write lock on a resource, no further read lock on that resource is given out.
  The submitted jobs that already read finish their reads, then the writer gets its lock, and the readers that came after it wait until the writer's writes are done.
  A steady stream of readers therefore cannot keep a writer waiting forever.
- **Writers in the order they came.**
  Of several entries that wait for a write lock on one resource, the one that has waited longest gets it first.
- **The longest wait.**
  A write lock is held for as long as the [limits](retries-and-limits.md#limits-on-a-submitted-job) of its holder let it.
  The submitted job that waits ends at its own [limit on waiting](retries-and-limits.md#the-limit-on-waiting).
  A person can end the wait earlier by cancelling either of the two, when it is a job that [the person can cancel](../../behavior/jobs.md#cancelling) ([stopping-and-cancellation.md](stopping-and-cancellation.md#cancellation)).
  A latency-sensitive job that waits too long ends as [fairness.md](fairness.md#latency-sensitive-work-that-waits-too-long) says.

### Release

> **Not built yet.**
> **Milestone:** `later`

- **A read lock when its read ends.**
  The checkpoint that the loop makes right after the last job iteration of a read releases the read lock in the same transaction ([loop.md](loop.md#checkpoints-and-the-slice)).
- **A write lock when its writes end.**
  The checkpoint that the loop makes right after the submitted job's last write to a resource releases the write lock in the same transaction.
- **Everything with every terminal status.**
  The move of a job record to a terminal status releases the submitted job's locks and permits in the same transaction, the locks of its fan-out children included.
  A fan-out child's locks are also released when the child ends ([workflows.md](workflows.md#fan-out-and-join)).
- **Everything when a submitted job starts over.**
  A submitted job that [starts over](workflows.md#starting-over) releases its locks and gives its permit back in the same transaction.
- **Release, then dispatch.**
  What a release frees is dispatched without waiting for the sweep.
  [The dispatcher](fairness.md#the-dispatcher) owns this guarantee, and says what a failed or lost dispatch does.
- **A sweep repairs leftovers.**
  The recovery task releases locks and permits whose holder is gone ([recovery.md](recovery.md#the-recovery-task)).
- **Rows do not pile up.**
  A lock's row is deleted when the lock is released.

## Concurrency and failure

### No deadlock

> **Not built yet.**
> **Milestone:** `later`

A submitted job takes its locks at different times, so two submitted jobs could each hold what the other waits for.
One rule prevents that.
A submitted job waits for a lock only while it holds no permit and no read lock.
A submitted job that waits for a read lock holds no lock at all.
A submitted job that waits for a write lock holds no write lock whose resource key comes after the key of the lock it waits for.

A submitted job that waits for a read lock therefore holds nothing that another submitted job could wait for, and a submitted job that holds a read lock never waits.
Around any circle of waiting submitted jobs, the resource keys of the write locks would then have to rise all the way, which is impossible.

A submitted job keeps the rule in these ways:

- **A permit.**
  A submitted job that has to wait for a lock yields first, which releases its permit, also when it holds a write lock.
- **Reads before writes.**
  Most job definitions do all their reads before their first write.
  A read releases its read lock when it ends, so such a submitted job holds no read lock when it asks for a write lock.
  A job definition that has to go on reading one resource while it writes another takes both locks in one step.
- **Writes done before the next read.**
  A submitted job releases a write lock once its writes to that resource are done, so a later read waits only while it holds no lock.
- **One child per input.**
  Work that reads and writes several resources in turn is split into [fan-out children](workflows.md#fan-out-and-join), one per input, such as one per document.
  Each child counts as a submitted job of its own for locks and keeps the rule by itself.
- **Several write locks.**
  A submitted job takes its write locks in the order of their resource keys.
  When a submitted job is about to take a write lock and will later need a write lock with a smaller key, it takes that one in the same step.
  The job scheduler knows a submitted job's resources from its job definition and its input, so it can do this for the submitted job.
- **A wait that would break the rule.**
  A lock that is free may always be taken, whatever the submitted job holds.
  The job scheduler refuses a wait that breaks the rule: the submitted job's status becomes `failed` with that reason, and its locks are released.
  An example is a submitted job that still holds a write lock and needs a read lock that is not free.
  Each job definition's design doc lists the locks its submitted jobs take, in the order they take them, and shows that the rule holds.

### Holder and fencing token

Each permit and each lock records its holder: the submitted job, the ID of a Procrastinate job, and a **fencing token**, which is a number.
A permit names the Procrastinate job that holds it, and none while it is [kept over a short wait](#a-submitted-job-that-holds-a-write-lock).
A lock names the Procrastinate job that holds it or last ran under it.
Permits and locks thereby work as leases.
In the first release this holds for permits, and locks come with the milestone `later`.
The [lease of a periodic task](periodic-tasks.md#the-lease) follows the same pattern, with a heartbeat in place of a Procrastinate job.
A permit or a lock of a [fan-out child](workflows.md#fan-out-and-join) also names the child, whose [child record](workflows.md#fan-out-and-join) keeps the child's fencing token.

- **The fencing token rises with every dispatch and rescue.**
  Each dispatch and each rescue of a Procrastinate job gives the rows of that Procrastinate job a higher fencing token.
  A rescue also makes its new Procrastinate job the holder in these rows.
  The [job record](job-record.md#what-it-holds) keeps the submitted job's last fencing token, since a permit's row is deleted when the permit is released.
- **A stale worker changes nothing.**
  Everything a worker writes for a Procrastinate job names that Procrastinate job and carries the fencing token the worker started with: a state save, a mark of a done input, a yield, a taken lock and a release.
  A write changes nothing unless a permit names that Procrastinate job with that token, and the loop that made it stops before its next job iteration.
  A worker that was taken for dead and still runs therefore cannot count a permit twice or write a resource beside its replacement.
- **A Procrastinate job without a permit does nothing.**
  A Procrastinate job of a submitted job or of a fan-out child that no permit names ends as soon as it begins, and changes nothing.
  Such a job is left over from a yield that had already committed, or from a [pass](workflows.md#starting-over) that is over.
- **Counts never drift from the rows.**
  The permit rows and the lock rows are the truth about who holds what.
  A count of them, such as the permits a tenant holds, the batch total or the readers of a resource, can never drift from the rows for good.

### Edits made outside the job scheduler

> **Not built yet.**
> **Milestone:** `later`

Something else, such as a person in the external service itself, can change a resource at any time, and no lock covers that.
A submitted job therefore checks the resource's [change marker](../glossary.md) where its job definition's design doc says so, and that doc says what the submitted job does when the marker has changed.

## Settings and limits

> **Not built yet.**
> **Milestone:** `later`

- **The longest wait with a kept permit**: read by [A submitted job that holds a write lock](#a-submitted-job-that-holds-a-write-lock), which gives the permit back once a forced yield's wait lies past it.
- **The longest hold of a write lock**: read by [A submitted job that holds a write lock](#a-submitted-job-that-holds-a-write-lock), which logs a warning past it.

## Ways not taken

- **Procrastinate's `lock` and `queueing_lock` values.**
  They are not used for resources, for a second submitted job on the same target, or for the ticks of a periodic task: a Procrastinate lock lasts no longer than one of its Procrastinate jobs, while a submitted job here holds its locks across yields, and a queueing lock can only refuse a second waiting Procrastinate job, while an overlap rule can also supersede the earlier submitted job or let both run ([A second submitted job on the same target](#a-second-submitted-job-on-the-same-target), [ITER-0001](../decisions/ITER-0001-procrastinate-as-the-job-queue-system.md#consequences)).

## Decisions

- [ITER-0001 — Procrastinate as the job queue system](../decisions/ITER-0001-procrastinate-as-the-job-queue-system.md)

## References

All were read on 2026-12-08, except where an entry says otherwise.

- Sidekiq Enterprise's [concurrent limiter](https://github.com/sidekiq/sidekiq/wiki/Ent-Rate-Limiting): a limiter of size one as a mutex across processes, and what goes wrong when a lock is reclaimed from a holder that still runs.
- Hatchet's [concurrency strategies](https://docs.hatchet.run/home/concurrency): limits that are taken in different orders can deadlock.
- Oban Pro's [DynamicLifeline](https://oban.pro/docs/pro/1.6.4/Oban.Pro.Plugins.DynamicLifeline.html): rescue from records of who runs what, and not from elapsed time alone.
- Martin Kleppmann's [How to do distributed locking](https://martin.kleppmann.com/2016/02/08/how-to-do-distributed-locking.html) of 2016, read on 2026-12-09: the fencing token, a number that rises with every new holder of a lock, so that a write with an older token is rejected.

## See also

- [fairness.md](fairness.md) — the waiting list and the dispatcher that gives a waiting entry its locks.
- [loop.md](loop.md#yields) — the yield of a submitted job whose lock is not free.
- [submit.md](submit.md) — the submit call that asks the overlap rule about a second submitted job on the same target.
- [workflows.md](workflows.md#fan-out-and-join) — the locks of fan-out children.
