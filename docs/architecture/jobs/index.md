---
title: Background jobs
summary: How a host app's long work runs as submitted jobs, and its upkeep as periodic tasks, through the job scheduler in front of Procrastinate.
layer: architecture
status: [implemented, specified]
milestone: first-release
priority: must
components: [jobs, storage]
tags: [overview, background-jobs]
related:
  - behavior/jobs.md
  - architecture/setup.md
  - architecture/usage-guard.md
  - architecture/jobs/schedules.md
  - architecture/decisions/ITER-0001-procrastinate-as-the-job-queue-system.md
---

# Background jobs

A [job](../../behavior/jobs.md), in the sense of the behavior docs, is long work whose calls to an [external service](#the-boundary-of-the-job-scheduler) are paced to that service's limits, retried after "wait" answers and failures, and shared fairly between [tenants](#the-boundary-of-the-job-scheduler).
It runs in the [host app](../glossary.md)'s worker, on the Procrastinate job queue in the host app's PostgreSQL ([ITER-0001](../decisions/ITER-0001-procrastinate-as-the-job-queue-system.md)).
So does periodic upkeep, which is a periodic task here, and not a job in that sense.
Calls that a host app makes outside the job scheduler, such as inside a web request, are not submitted jobs.
The host app reaches submitted jobs only through the **job scheduler**, which is this package: it keeps one job record per submitted job and decides when each submitted job runs.
A submitted job is a loop of small job iterations that saves its state, so it can stop and continue: for the external service's limits, for another tenant's turn, for latency-sensitive work, and after a failure.
The exceptions are a tick of a periodic task ([periodic-tasks.md](periodic-tasks.md#a-tick)) and a workflow stage that is a single action ([workflows.md](workflows.md#stages)), which have no loop and each run as one Procrastinate job to its end.
Whether a call to an external service may go out now is the answer of the [usage guard](../usage-guard.md), which the host app supplies and can also ask for calls of its own.
Procrastinate carries the Procrastinate jobs that are ready to run.
The waiting list, the limits per tenant, the locks on resources, the workflows and the progress are the job scheduler's own.

## Context and scope

The job scheduler does these things:

- It accepts the submitted jobs that the host app [submits](submit.md), cancels them and reports on them.
- It runs each submitted job's [loop of job iterations](loop.md), with its checkpoints, yields and saved state.
- It [retries failed calls](retries-and-limits.md) to every external service, and ends a submitted job that makes no progress.
- It reserves and settles usage with the [usage guard](../usage-guard.md) around every job iteration that calls an external service.
- It keeps the [waiting list](fairness.md), holds each tenant to its limits and gives the next turn to the next tenant.
- It settles a second submitted job on the same target by the job definition's [overlap rule](locks.md#a-second-submitted-job-on-the-same-target).
- It [recovers](recovery.md) the Procrastinate jobs of a killed worker and repairs leftovers.
- It publishes [progress, logs and the end of each submitted job](observability.md), and gives [settings for testing](testing.md) to job definitions.

The first release runs submitted jobs that are one loop each, with their retries, limits, rescue and progress.
A doc or a section with the milestone `later` is not part of it, such as locks, workflows, cancelling and the turns between tenants, and what this page says of them holds once they are built.

Not covered here:

- The cost of a call to an external service, the budgets and the pauses are the host app's to decide, in its usage guard behind [its interface](../usage-guard.md).
- How a published change reaches a screen is the host app's, behind the hook that it passes in.
- Which work is latency-sensitive, which work shows progress and what a person sees of a submitted job are the host app's to decide.
- Each job definition has its own design doc, which says what [a job definition supplies](interfaces.md#what-a-job-definition-supplies).

### Further work of the job scheduler

> **Not built yet.**
> **Milestone:** `later`

- It keeps the [locks](locks.md) on the resources that submitted jobs read and write.
- It runs the [periodic tasks](periodic-tasks.md) that are declared in code.
- It keeps the [schedules that people set](schedules.md), and makes a submit for each due one through its schedule timer.
- It composes [workflows](workflows.md) of stages and fan-outs.

### The boundary of the job scheduler

The job scheduler is a package that the host app's processes use, and neither a module of the host app nor a service of its own.

- **It imports nothing from the host app's code.**
  The host app supplies the [job definitions](#terms) and reaches the job scheduler only through [its interface](interfaces.md).
  The host app's code imports the job scheduler, and never the other way round.

- **One job queue system.**
  The job scheduler runs on Procrastinate in the host app's PostgreSQL only, and has no layer for another job queue system ([ITER-0001](../decisions/ITER-0001-procrastinate-as-the-job-queue-system.md)).

- **The host app's ideas come in through a narrow interface.**
  The job scheduler's own rules use these names:

  - **The tenant** is whose work the job scheduler shares fairly.
    Every submitted job belongs to one tenant, unlike a [periodic task](periodic-tasks.md), and the waiting lists, the limits and the turns are per tenant.
  - **A resource** is one thing that a submitted job locks.
    A job definition names the resources that a submitted job reads and writes, from the submitted job's input ([locks.md](locks.md#resources)).
  - **An external service** is what the calls of a job iteration, a single action or a tick go to.
    The job scheduler knows it only by the usage items that name its operations and by the typed errors that its calls raise.
  - **The usage guard** is an object with a known interface, which the host app passes in.
    The job scheduler describes usage to it as **usage items**, each an operation code and a count, and never as cost.
    It asks whether a job iteration may run now, and tells it afterwards what was really used ([usage-guard.md](../usage-guard.md#the-interface)).
    Budgets, costs, cooldowns and the health of an external service stay behind it.
  - **The typed errors** are defined by the job scheduler and raised by the code that calls an external service ([retries-and-limits.md](retries-and-limits.md#typed-errors)).
  - **Hooks** call the host app's code:
    - The [publishing hook](observability.md#progress), which the host app passes in.
      The job scheduler calls it inside the transaction of every write of a watched submitted job's status, progress summary or ending, with the job record's ID, its tenant and the session of that transaction.

#### Further hooks

> **Not built yet.**
> **Milestone:** `later`

- The [scheduler-ending hook](observability.md#the-scheduler-ending-hook) of a job definition, called for the endings that no code of the job definition sees.
  By default it calls a handler that the host app passes in.

## Requirements fulfilled

- [Progress](../../behavior/jobs.md#progress): [loop.md](loop.md), [observability.md](observability.md) and [workflows.md](workflows.md).
- [How it ends](../../behavior/jobs.md#how-it-ends): [job-record.md](job-record.md), [loop.md](loop.md), [observability.md](observability.md), [recovery.md](recovery.md), [retries-and-limits.md](retries-and-limits.md), [stopping-and-cancellation.md](stopping-and-cancellation.md), [submit.md](submit.md) and [workflows.md](workflows.md).
- [Pacing](../../behavior/jobs.md#pacing): [fairness.md](fairness.md), [loop.md](loop.md) and [queues-and-priorities.md](queues-and-priorities.md).
- [Starting the same work again](../../behavior/jobs.md#starting-the-same-work-again): [locks.md](locks.md), [periodic-tasks.md](periodic-tasks.md), [stopping-and-cancellation.md](stopping-and-cancellation.md) and [submit.md](submit.md).
- [An external service with problems](../../behavior/jobs.md#an-external-service-with-problems): [fairness.md](fairness.md) and [retries-and-limits.md](retries-and-limits.md).
- [Waiting too long](../../behavior/jobs.md#waiting-too-long): [fairness.md](fairness.md), [job-record.md](job-record.md), [loop.md](loop.md), [recovery.md](recovery.md), [retries-and-limits.md](retries-and-limits.md) and [workflows.md](workflows.md).
- [After a crash](../../behavior/jobs.md#after-a-crash): [loop.md](loop.md) and [recovery.md](recovery.md).
- [What a waiting job waits for](../../behavior/jobs.md#what-a-waiting-job-waits-for): [fairness.md](fairness.md).
- [A stop of the worker](../../behavior/jobs.md#a-stop-of-the-worker): [stopping-and-cancellation.md](stopping-and-cancellation.md).
- [Work across a new version of the host app](../../behavior/jobs.md#work-across-a-new-version-of-the-host-app): [releases.md](releases.md).

### Further requirements

> **Not built yet.**
> **Milestone:** `later`

- [Job history](../../behavior/jobs.md#job-history): [interfaces.md](interfaces.md), [job-record.md](job-record.md), [observability.md](observability.md) and [recovery.md](recovery.md).
- [Turns](../../behavior/jobs.md#turns): [fairness.md](fairness.md) and [loop.md](loop.md).
- [Cost of the work](../../behavior/jobs.md#cost-of-the-work): [periodic-tasks.md](periodic-tasks.md), [retries-and-limits.md](retries-and-limits.md) and [submit.md](submit.md).
- [A limit on waiting jobs](../../behavior/jobs.md#a-limit-on-waiting-jobs): [fairness.md](fairness.md), [periodic-tasks.md](periodic-tasks.md), [queues-and-priorities.md](queues-and-priorities.md) and [submit.md](submit.md).
- [Cancelling](../../behavior/jobs.md#cancelling): [interfaces.md](interfaces.md), [job-record.md](job-record.md), [loop.md](loop.md), [stopping-and-cancellation.md](stopping-and-cancellation.md) and [workflows.md](workflows.md).
- [One change to a resource at a time](../../behavior/jobs.md#one-change-to-a-resource-at-a-time): [locks.md](locks.md), [loop.md](loop.md) and [workflows.md](workflows.md).
- [Asking before replacing](../../behavior/jobs.md#asking-before-replacing): [locks.md](locks.md), [periodic-tasks.md](periodic-tasks.md) and [submit.md](submit.md).
- [Schedules](../../behavior/jobs.md#schedules): [schedules.md](schedules.md).

## Solution strategy

The design follows these known approaches:

- **Iterable jobs**, as in Shopify's job-iteration and Rails' continuable jobs: job iterations with checkpoints, a limit on resumptions, a versioned saved state, and a stop and a cancellation read between job iterations ([loop.md](loop.md#references), [retries-and-limits.md](retries-and-limits.md#references), [stopping-and-cancellation.md](stopping-and-cancellation.md#references)).
- **Batch schedulers**, as in Slurm: limits per tenant, decayed usage and time limits ([submit.md](submit.md#references), [fairness.md](fairness.md#references), [retries-and-limits.md](retries-and-limits.md#references)).
- **Rate limiters and backoff**, as in Sidekiq Enterprise, the AWS SDKs and Envoy's rate limit service: a caller that describes usage and never limits, an estimate that is settled later, and jitter.
  A usage guard may add a token bucket, a slow-down at the scope that the external service throttled, and a circuit breaker behind its interface.
- **Leases with fencing**: holders with fencing tokens, so a stale worker changes nothing, a sweep that reclaims leftovers, and a lease with a heartbeat per periodic task ([locks.md](locks.md#references), [recovery.md](recovery.md#references), [periodic-tasks.md](periodic-tasks.md#the-lease)).

### Further approaches

> **Not built yet.**
> **Milestone:** `later`

- **Concurrency limits per tenant and fair queuing**, as in Oban Pro and Hatchet: permits per tenant, a burst into idle worker slots, and turns by cost ([fairness.md](fairness.md#references)).
- **Priority inheritance**, the operating systems' answer to priority inversion: a submitted job that holds a write lock goes ahead of everything else until it has released the lock ([locks.md](locks.md#a-submitted-job-that-holds-a-write-lock)).
- **Scatter-gather joins**, as in Sidekiq's batches: a join that counts failed inputs as well as done ones, and a fan-out with zero inputs ([workflows.md](workflows.md#references)).

## Terms

- A **submitted job** is one submit to the job scheduler, from the submit to its final status: work that a person or the host app itself submits, such as one import of a tenant's records from an external service.
  It has one [job record](job-record.md), whose ID is the submitted job's ID, and it is carried out by one or more Procrastinate jobs, one after another or side by side.
  The [behavior docs](../../behavior/jobs.md) call it a job.
- A **job definition** is code that describes one sort of submitted job, such as "import a tenant's records", and has its own design doc.
  It is declared in code and registered with the job scheduler under its [registered name](releases.md#a-retired-or-renamed-job-definition), and never with Procrastinate.
  Many job definitions share the job scheduler's few Procrastinate tasks.
  A job definition whose submitted jobs call an external service gives their usage items.
  A job definition whose submitted jobs call none gives none and never meets the usage guard.
- To **submit** is to hand work to the job scheduler, which accepts it or says why not ([submit.md](submit.md)).
  An accepted submitted job is **pending** until a worker slot begins one of its Procrastinate jobs.
  It is pending again whenever it goes back to waiting, as [the moves of a running submitted job](job-record.md#the-moves-of-a-running-submitted-job) say.
  The exception is a submitted job with fan-out children ([job-record.md](job-record.md#a-submitted-job-with-fan-out-children)).
  A submitted job **starts** when its first Procrastinate job begins.
- A **Procrastinate job** is one entry in Procrastinate's queue, Procrastinate's own term for "the launching of a specific task with specific values for the keyword arguments" ([Procrastinate's glossary](https://github.com/procrastinate-org/procrastinate/blob/3.12.0/docs/glossary.md), read on 2026-12-13).
- A **Procrastinate task** is a task registered with Procrastinate.
  The job scheduler registers only a few of its own, and their names don't change with job definitions.
- A **worker slot** is the worker's capacity to carry out one Procrastinate job at a time.
- A **job iteration** is the smallest unit of a submitted job's work, preferably one call to an external service.
- A **latency-sensitive job** is a submitted job that should start soon, for example because a person waits for its result.
  How the two kinds differ in queue, priority and limits is in [queues-and-priorities.md](queues-and-priorities.md#batch-jobs-and-latency-sensitive-jobs).
- A **periodic task** is code that the job scheduler registers as exactly one Procrastinate periodic task, with a name, a schedule, a body, its handling of missed periods and its overlap rule ([periodic-tasks.md](periodic-tasks.md)).
  It runs at set times and belongs to no tenant, and each of its runs is a **tick**.
  It is not submitted, has no job record, and is neither a batch job nor a latency-sensitive job.
  The job scheduler's own ones are the **recovery task** ([recovery.md](recovery.md#the-recovery-task)) and the schedule timer.
- A **system Procrastinate job** is a tick or a wake-up: a Procrastinate job that belongs to no submitted job and to no tenant.
  System Procrastinate jobs go to the system queue ([queues-and-priorities.md](queues-and-priorities.md)).
- A **permit** is one of the limited spots that a tenant's work may hold at a time.
  The job scheduler dispatches a Procrastinate job to Procrastinate only once the Procrastinate job holds a permit.
  It gives the permit back in the transaction of the Procrastinate job's [yield](loop.md#yields), unless the submitted job holds a write lock and keeps the permit for a short wait ([locks.md](locks.md#a-submitted-job-that-holds-a-write-lock)), or in the transaction of the submitted job's terminal status ([locks.md](locks.md#release)).
  Permits and worker slots work together: a Procrastinate job first needs a permit, which keeps the turns fair between tenants, and then waits in Procrastinate's queue for a free worker slot, which is the machine's capacity.
  How many batch permits there are in total, and what taking and releasing a permit guarantees, is in [fairness.md](fairness.md#permits).
  A permit is a lease with a holder and a fencing token ([locks.md](locks.md#holder-and-fencing-token)).
- A **wake-up** is a Procrastinate job that belongs to no submitted job and only runs the dispatcher, at the time before which a waiting entry is not dispatched ([fairness.md](fairness.md#the-dispatcher)).

### Further terms

> **Not built yet.**
> **Milestone:** `later`

- A **batch job** is a submitted job of one tenant that may wait behind other work, for example a bulk import or work that a [schedule](schedules.md) starts.
- A **schedule** is a stored record that says at which times work of one job definition on one target is due for one tenant, which a person sets ([schedules.md](schedules.md)).
  The **schedule timer** is the periodic task that makes a submit for each due schedule.
  The schedule of a periodic task is a different thing, a cron expression fixed when the worker starts.
- A **lock** is a submitted job's right to use one resource.
  A **read lock** is shared and a **write lock** is exclusive, as in a readers–writer lock; [locks.md](locks.md) says how long each lasts.

## Building blocks

### The parts

- **The job scheduler.**
  The code of a job definition needs nothing of Procrastinate, so a later change of job queue system stays inside the job scheduler.
  Its Procrastinate tasks have no Procrastinate retry strategy: the job scheduler's own [retries](retries-and-limits.md#one-retry-mechanism) and [recovery](recovery.md) handle every failed or interrupted Procrastinate job.
  The author of a job definition writes only the job iterations, and the job scheduler runs everything around them.
- **Queues and one worker service.**
  Each job definition names the queue of its Procrastinate jobs, by default the batch queue or the latency-sensitive queue, and system Procrastinate jobs go to the reserved system queue.
  One worker service, which runs Procrastinate's async worker and serves every queue, is enough for a host app.
  Which queues a worker serves, and with how many worker slots, is configuration ([queues-and-priorities.md](queues-and-priorities.md#workers-and-queues)).
- **The job record.**
  The job scheduler keeps one [job record](job-record.md) for each submitted job, across all its Procrastinate jobs and stages, apart from Procrastinate's tables.
  It holds the submitted job's status, saved state, progress, counters and end cause.
- **The waiting list, the permits and the locks.**
  They are rows in the host app's database next to the job records ([fairness.md](fairness.md), [locks.md](locks.md)).

#### Further parts

> **Not built yet.**
> **Milestone:** `later`

- **Periodic tasks.**
  A periodic task is declared in code and registered as a Procrastinate periodic task, which the workers defer ([periodic-tasks.md](periodic-tasks.md)).
  The host app's code declares its own, and the job scheduler declares the recovery task ([recovery.md](recovery.md)) and the schedule timer ([schedules.md](schedules.md#the-schedule-timer)).
  No separate service, such as a cron container, triggers one.
- **Batch jobs beside latency-sensitive jobs.**
  The Procrastinate jobs of latency-sensitive jobs go ahead of batch work ([queues-and-priorities.md](queues-and-priorities.md)).
  A batch job on a worker that also serves the latency-sensitive job's queue hands its worker slot over at its next checkpoint, unless it holds a write lock.

## Runtime

### How a submitted job moves

```mermaid
flowchart TD
    submit([submit through the job scheduler's interface]) --> checks{Checks of submit}
    checks -- declined, would supersede, a person has to confirm the cost, or a person's submit is refused --> nojob([No submitted job: the answer says why])
    checks -- refused, the host app's own submit --> refused([Job record: refused, with the reason])
    checks -- accepted --> list[Waiting list of the tenant: pending]
    list -- dispatch: a permit, the locks the entry waits for, the usage guard's check --> queue[Procrastinate queue]
    queue --> loop[Worker slot: loop of job iterations]
    loop -- yield: state saved, permit released or kept --> list
    loop -- ends --> done([succeeded, failed or cancelled: permits and locks released])
```

1. The host app makes a [submit](submit.md) through the job scheduler's interface.
   The submit checks for an [earlier submitted job on the same target](locks.md#a-second-submitted-job-on-the-same-target), the [submitted-jobs limit](fairness.md#the-submitted-jobs-limit) and the [cost](submit.md#the-cost-check), and answers at once.
2. For an accepted submitted job, the same transaction creates the [job record](job-record.md) with the status `pending` and puts the submitted job on its tenant's [waiting list](fairness.md#the-waiting-list).
3. The [dispatcher](fairness.md#the-dispatcher) gives the submitted job a permit and defers a Procrastinate job in Procrastinate.
4. A worker slot picks the Procrastinate job up, and with its first Procrastinate job the submitted job starts.
   The Procrastinate job is a [loop of job iterations](loop.md), or a workflow stage's single action, which takes each [lock](locks.md#taking-locks) just before the submitted job needs it and releases it once the read or the writes that needed it are done.
5. On a [yield](loop.md#yields) the loop saves the submitted job's state, releases the permit, unless the submitted job keeps it for a short wait with a write lock ([locks.md](locks.md#a-submitted-job-that-holds-a-write-lock)), and puts the rest of the submitted job back on the waiting list, where the submitted job is pending again, except a submitted job with fan-out children ([job-record.md](job-record.md#a-submitted-job-with-fan-out-children)).
6. When the submitted job ends, its job record gets a terminal status and its end cause, and its permit and the locks it still holds are released in the same transaction.
   For an ending that no code of the job definition sees, the job scheduler calls the [scheduler-ending hook](observability.md#the-scheduler-ending-hook) after that commit.

## Settings and limits

The docs of this folder say which numbers are settings, and whether a setting is per external service or per job definition.
They give no values of their own.
Their names and defaults are those of the package's [settings object](../setup.md#settings-and-limits).
The exceptions are the default `priority` values in [queues-and-priorities.md](queues-and-priorities.md#queues-and-priority-values) and the Procrastinate defaults that this design keeps, each named in the doc that relies on it.
A fixed value that no setting changes stands in the section that uses it.

## Interfaces

The host app makes submits.
It reads and lists submitted jobs.
Each job definition supplies its job iterations, saved state, usage items, resources, limits and its rules for overlap, failed inputs and endings.
Both sides, and the rule that every step that queues work commits with the job record, are in [interfaces.md](interfaces.md).

### Further operations

> **Not built yet.**
> **Milestone:** `later`

The host app cancels submitted jobs, cancels all of a tenant's submitted jobs and learns when they have stopped, declares periodic tasks, and writes the schedules that people set.

## Operational notes

- **Workers and queues.**
  A local or self-hosted setup runs one worker that serves every queue ([queues-and-priorities.md](queues-and-priorities.md#workers-and-queues)).

- **More processes.**
  Work is shared between processes this way, and each link leads to the guarantee that makes it safe:

  - Any web process makes a submit, and two submits on one target decide one after the other ([submit.md](submit.md#one-transaction)).

  - Any process that submits or runs jobs runs the dispatcher, and a web process does so after the commit of a submit.
    Runs of the dispatcher at the same time dispatch no entry twice and keep the guarantees of permits and locks ([fairness.md](fairness.md#the-dispatcher)).

  - Every worker process defers the ticks of every periodic task, each tick is deferred once ([queues-and-priorities.md](queues-and-priorities.md#workers-and-queues)), and one tick of a periodic task works at a time ([periodic-tasks.md](periodic-tasks.md#the-lease)).
    The recovery task's sweeps follow the same lease once it is built, and two sweeps at the same time repair a row once also without it ([recovery.md](recovery.md#the-recovery-task)).

  - A worker process that was taken for dead and still runs changes nothing ([locks.md](locks.md#holder-and-fencing-token)).

  - Procrastinate gives one Procrastinate job to one worker only: its fetch locks the row with `FOR UPDATE SKIP LOCKED` and sets the status `doing` in the same statement ([`schema.sql`](https://github.com/procrastinate-org/procrastinate/blob/3.12.0/procrastinate/sql/schema.sql), `procrastinate_fetch_job_v2`, checked 2026-12-29).

  To look into before a second worker or web process is added:

  - How a progress summary that a worker process publishes reaches the web process that the watching person is connected to.
    That is the host app's to design, behind the hook that it passes in ([observability.md](observability.md#progress)).

- **Load on the shared database server.**
  Queue traffic and the job scheduler's own bookkeeping run on the server that holds the host app's data.
  Each checkpoint adds one write of the job record and one read of the job scheduler's own rows (the waiting list and the permits), with no call to the usage guard.
  Each yield adds one Procrastinate job and one dispatch, and a yield that has to wait adds at most one wake-up.
  [The slice](loop.md#checkpoints-and-the-slice) and the checkpoint interval are the settings that lower this load.

- **Direct PostgreSQL connections.**
  The worker needs a session that stays open ([ITER-0001](../decisions/ITER-0001-procrastinate-as-the-job-queue-system.md#consequences)).
  Which connections the package opens is in [setup.md](../setup.md#database-connections).

### Further worker services

> **Not built yet.**
> **Milestone:** `later`

- A bigger setup adds worker services for some queues, such as one for the system queue alone ([queues-and-priorities.md](queues-and-priorities.md#further-worker-services)).
- More worker slots for a batch pool's queues go with a higher total of that pool, which is a setting ([fairness.md](fairness.md#permits)).

## Docs in this folder

- [Interfaces of the job scheduler](interfaces.md) — The operations of the job scheduler that the host app calls, and what a job definition supplies.
- [The job record](job-record.md) — The job record: what it holds and its statuses.
- [Queues and priorities](queues-and-priorities.md) — Which queue and priority each job gets, and which worker services serve which queues.
- [Submitting work to the job scheduler](submit.md) — How work is handed to the job scheduler through one submit call, and how that call decides what happens to it.
- [The loop of job iterations](loop.md) — How the job scheduler runs a submitted job as a loop of job iterations, and what it saves and decides between them.
- [Stopping and cancellation](stopping-and-cancellation.md) — How submitted jobs are stopped and cancelled, one at a time or all of a tenant's at once.
- [Jobs across releases](releases.md) — The part of the job scheduler's work that must survive a release and a rollback.
- [Retries and limits](retries-and-limits.md) — How the job scheduler retries failed calls to an external service, and the limits that end a submitted job.
- [Turns between tenants](fairness.md) — How the job scheduler shares the worker fairly between tenants and decides whose waiting work goes next.
- [Locks on resources](locks.md) — How the job scheduler keeps apart submitted jobs that read and write the same resource.
- [Recovery](recovery.md) — How submitted jobs survive a killed worker, and what the recovery task repairs and cleans up.
- [Periodic tasks](periodic-tasks.md) — How work runs at set times as periodic tasks.
- [Schedules that people set](schedules.md) — How the job scheduler keeps the schedules that people set, and submits work for the ones that are due.
- [Workflows](workflows.md) — How the job scheduler composes a submitted job of several stages under one job record.
- [Progress, endings and logs of submitted jobs](observability.md) — What submitted jobs report while they run and when they end.
- [Testing job definitions and the job scheduler](testing.md) — The settings and helpers for the tests of job definitions, and what the job scheduler's own tests cover.

## Decisions

- [ITER-0001 — Procrastinate as the job queue system](../decisions/ITER-0001-procrastinate-as-the-job-queue-system.md)

## See also

- [How jobs run](../../behavior/jobs.md) — what a host app gets of jobs, in plain words.
- [The usage guard's interface](../usage-guard.md) — whether a call to an external service may go out now.
- [Setting the package up](../setup.md) — what a host app passes in, whose session each transaction runs on, and the settings.
- [Glossary](../glossary.md) — the technical terms shared with other parts.
  The job scheduler's own terms are in [Terms](#terms).
