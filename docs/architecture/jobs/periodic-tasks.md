---
title: Periodic tasks
summary: How the job scheduler runs work at set times as periodic tasks — how one is declared, and how its ticks run apart from any tenant's work.
layer: architecture
status: specified
milestone: later
priority: must
components: [jobs, storage]
tags: [background-jobs, periodic-tasks]
related:
  - behavior/jobs.md
  - architecture/jobs/index.md
  - architecture/jobs/submit.md
  - architecture/jobs/recovery.md
  - architecture/jobs/fairness.md
  - architecture/jobs/locks.md
  - architecture/jobs/schedules.md
  - architecture/usage-guard.md
  - architecture/decisions/ITER-0001-procrastinate-as-the-job-queue-system.md
  - architecture/jobs/stopping-and-cancellation.md
code: []
---

# Periodic tasks

A **periodic task** is work that starts on its own at set times and belongs to no [tenant](index.md#the-boundary-of-the-job-scheduler).
A [host app](../glossary.md) declares one through the [job scheduler](index.md)'s interface, and the job scheduler registers it as a Procrastinate periodic task.
A declaration gives a name, a schedule and a short body, and says, with no default, how missed periods are handled and what new work does when the periodic task's earlier work still runs.
Each run for one time of the schedule is a **tick**, and a tick works only while it holds its periodic task's lease.
A tick taken for dead may still run for a moment beside the next one: its writes that carry the lease's fencing token then change nothing, but a call to an external service that is already out still counts ([The body](#the-body)).
Wherever it can, a tick does the host app's work by [submits](submit.md), one for each item that is due, and those submitted jobs then follow every rule of the job scheduler.
The job scheduler's own [recovery task](recovery.md#the-recovery-task) and [schedule timer](schedules.md#the-schedule-timer) are declared the same way, with no exception.
An example is a nightly import: a tick of the schedule timer submits one import for each tenant whose schedule is due.

## Context and scope

The job scheduler owns the declaration, the registration with Procrastinate, the lease and the rules of a tick.
The code that declares a periodic task owns its body, and its design doc says what [a declaration's design doc](#what-the-design-doc-of-a-periodic-task-says) has to say.
A schedule that a person sets is not a periodic task: it is stored state that a periodic task's body reads ([Schedules that people set](#schedules-that-people-set)).
What happens to a submitted job is in [submit.md](submit.md) and the docs it links.
No separate service, such as a cron container, triggers a periodic task: Procrastinate's workers defer the ticks ([ITER-0001](../decisions/ITER-0001-procrastinate-as-the-job-queue-system.md)).

## Requirements fulfilled

- [Cost of the work](../../behavior/jobs.md#cost-of-the-work): [The body](#the-body).
- [A limit on waiting jobs](../../behavior/jobs.md#a-limit-on-waiting-jobs): [The body](#the-body).
- [Starting the same work again](../../behavior/jobs.md#starting-the-same-work-again): [The overlap rule](#the-overlap-rule).
- [Asking before replacing](../../behavior/jobs.md#asking-before-replacing): [The overlap rule](#the-overlap-rule).

## Building blocks

### The declaration

`declare_periodic` is the operation by which code declares a periodic task.
Like `submit`, it names an operation of this design and does not prescribe the names, signatures or form of the code that implements it.
The same holds for the names of the handlings, the answers and the presets below.
A declaration gives all of these, and none of them can be left out:

- **A name**, which is unique among the periodic tasks and shows in the logs.
- **A schedule**, as a cron expression, which Procrastinate evaluates in UTC.
  It always comes from a setting with a default, and never from stored data.
  The setting is read when the worker starts, so a changed value takes effect when the workers restart.
  Each time of the schedule is a **period**.
- **A body**, which the job scheduler calls for a period ([The body](#the-body)).
- **The handling of missed periods**: "catch up once", "every period counts" or "skip missed" ([Missed periods](#missed-periods)).
- **An overlap rule**, which decides what a tick's submitted job does when the submitted job of an earlier tick for the same item has not ended ([The overlap rule](#the-overlap-rule)).

The job scheduler registers each declaration as one Procrastinate periodic task, as Procrastinate's [page on periodic tasks](https://github.com/procrastinate-org/procrastinate/blob/3.12.0/docs/howto/advanced/cron.md) describes.
The job scheduler registers the Procrastinate periodic task itself, so the declaring code never sees it.
The job scheduler imports nothing from a host app: the host app passes its body and its overlap rule in, as it passes in its job definitions ([the boundary](index.md#the-boundary-of-the-job-scheduler)).
Every declaration is made before the worker starts, because Procrastinate's workers defer only the Procrastinate periodic tasks they know.

### The lease

Each periodic task has one **lease**: one row in the job scheduler's tables, which a tick holds while it works.
The lease, and not a Procrastinate lock, keeps the ticks of one periodic task from working at the same time.

- **What the row holds.**
  The row names the periodic task and holds the holder, which is the Procrastinate job of the tick that works, a [fencing token](locks.md#holder-and-fencing-token), the time of the last **heartbeat**, and the last period that a tick finished.
- **Fresh, stale or free.**
  A lease is free when no tick holds it.
  A held lease is fresh while its heartbeat is younger than the **stale time**, and stale after that.
- **A tick takes the lease before it works.**
  A tick that finds the lease free takes it.
  A tick that finds a fresh lease ends at once, without calling its body, and the log says that an earlier tick still works.
  A tick that finds a stale lease takes it over.
  Every take raises the fencing token, so a take-over gives the new holder a token that the old holder does not have.
  Of several ticks that try at the same time, one takes the lease.
- **The heartbeat.**
  While a tick works, the job scheduler renews the heartbeat at a set interval.
  The renewal runs beside the body, so a body that waits on the database or on a submit does not let its lease go stale.
- **The release.**
  A tick that ends, whether its body returned, raised an error or was cut at the [longest single run time](#a-tick), frees the lease.
  A tick that finished its period stores that period as the last finished one in the same transaction.
- **A killed tick.**
  A tick whose worker was killed renews nothing, so its lease goes stale, and the next tick of the periodic task takes it over.
  Nothing has to repair the lease first, which is why the recovery task needs no rule of its own.
- **A stale tick changes nothing.**
  A tick that was taken for dead and still runs holds an older fencing token.
  Everything the job scheduler writes for a tick carries the tick's token: a renewal, the last finished period, the release, and each submit that the body makes.
  A write with an older token changes nothing, and the job scheduler ends that tick.

The heartbeat interval and the stale time are settings, and the stale time is several intervals long.

### A tick

A tick is one [Procrastinate job](index.md#terms) that Procrastinate defers for one period.
It carries the **timestamp** of that period, which is the time it was scheduled for and not the time it runs.

- **No tenant.**
  A tick belongs to no tenant.
  It takes no [permit](index.md#terms), does not use the [waiting list](fairness.md#the-waiting-list), and no limit per tenant counts it.
- **No job record.**
  A periodic task is not submitted, so a tick has no [job record](job-record.md) and does not show in the job history.
  The submitted jobs of its body have job records like any others.
- **The usage guard is told.**
  A tick that calls an [external service](index.md#the-boundary-of-the-job-scheduler) reports each call to the [usage guard](../usage-guard.md#the-calls) with `report`, with no tenant, and a failed call with its [typed error](retries-and-limits.md#typed-errors).
- **The system queue, with `priority` 30.**
  A tick is a system Procrastinate job, like a [wake-up](fairness.md#the-dispatcher), on the system queue.
  It waits for a worker slot as [queues-and-priorities.md](queues-and-priorities.md#queues-and-priority-values) says, and no running submitted job yields for it ([batch jobs and latency-sensitive jobs](queues-and-priorities.md#batch-jobs-and-latency-sensitive-jobs)).
- **One tick of a periodic task at a time.**
  A tick works only while it holds [the lease](#the-lease) of its periodic task.
  A tick that comes while the tick before it still works ends at once, and its period is a [missed period](#missed-periods).
  Ticks of different periodic tasks may run side by side.
- **Nothing older than the last finished period.**
  A tick whose timestamp is not later than the last finished period of its lease ends at once, because that period is already done or covered.
- **No retry.**
  The Procrastinate periodic task has no Procrastinate retry strategy, like every Procrastinate task of the job scheduler.
  A tick whose body raises an error is logged as failed and is not run again: its period is a missed period.
- **Short.**
  A tick fits inside the [longest job iteration time](loop.md#a-job-iteration), so a worker that is told to stop does not wait long for it.
  The job scheduler logs a warning when a tick takes longer.
- **Cut at the longest single run time.**
  The job scheduler runs each tick under a timeout at the [longest single run time](loop.md#a-job-iteration), a setting larger than the longest job iteration time.
  A tick that runs over gets an asyncio cancellation in the middle of whatever it awaits, as an overrunning job iteration does, and the cut counts as a temporary error whose outcome is "unknown".
  A tick has no retry, so a cut tick ends as failed, is logged as an error, and its period is a missed period.
  Its end releases [the lease](#the-lease), so the next tick of the periodic task can work.
  When the release is not written, such as when the worker is killed first, the lease goes stale and the next tick takes it over.
  A submit that the cut stopped either committed or left nothing, and the next tick's [deduplication](#deduplication) covers an item that was submitted already.
- **Aborted at the end of the graceful timeout.**
  A worker's graceful timeout at a stop may end before the longest single run time.
  A tick that still runs then is aborted and handled like any interrupted Procrastinate job ([stopping-and-cancellation.md](stopping-and-cancellation.md#a-worker-that-is-told-to-stop)): it frees its lease as a cut tick does, and its period is a missed period.

### The body

- **Called for a span of time.**
  The job scheduler calls the body with a timestamp and with the start of the **span** that the call answers for.
  The body handles what became due after the start of the span and up to the timestamp.
  The timestamp is a period of the schedule and not the current time, so a tick that runs late does the work of the time it was scheduled for.
  Which span a call gets follows from the declared handling of [missed periods](#missed-periods).
  The body returns nothing that the job scheduler reads.
- **It submits wherever it can.**
  For work on an external service, a body calls `submit` whenever that is possible.
  A submitted job is paced, retried and counted for its tenant, and a tick's own call is none of these.
  Long work, and work that takes locks or needs retries, is always a submitted job.
  A body reads the stored state it needs to find what is due, and may write bookkeeping of its own.
- **A call that the body makes itself.**
  A body that calls an external service itself makes only calls that are safe to repeat, such as reads.
  A tick that was taken for dead may still run beside the tick that took its lease over, and the lease stops its writes in the database but not a call that is already out.
  The tick's call of the usage guard's `report` operation for that call is still counted: a `report` call carries no fencing token, and the call to the external service really went out.
  Each such call has a timeout that lets the tick stay [short](#a-tick).
- **One submit for each due item.**
  For each item that is due, the body makes one [submit of the host app's own](submit.md#the-call) for that item's tenant.
  The tick has no tenant, and each submitted job has one.
- **What the answers mean.**
  An accepted submitted job is pending like any other.
  A "declined" or "would supersede" answer means that the item is already being handled, and the body does nothing more for it ([The overlap rule](#the-overlap-rule)).
  A refused submit leaves a job record with the status `refused`, as for every submit of the host app's own ([submit.md](submit.md#further-answers)).

### Missed periods

A period is **missed** when no tick finished it.
That happens in these cases:

- No worker ran at its time, and Procrastinate dropped its tick: a worker that starts defers the ticks that were not deferred yet, except a tick that is more than 10 minutes late, which is Procrastinate's default cutoff and which the job scheduler leaves as it is.
- Its tick found a fresh lease and ended at once.
- Its tick failed, or was cut off by a worker that stopped or was killed.

Procrastinate replays no missed tick, so the next tick that works handles the missed periods.
Each declaration says how, and there is no default:

| Handling | What the next tick does | The span of each call of the body |
| -- | -- | -- |
| **Catch up once** | It calls the body once, for the missed periods and its own together. | From the last finished period to the tick's timestamp. |
| **Every period counts** | It calls the body once for each period after the last finished one, the oldest first, up to its own. | From the period before to the period of the call. |
| **Skip missed** | It calls the body once, for its own period, and drops the missed ones. | From the period before the tick's own to the tick's timestamp. |

- **The last finished period is stored.**
  The lease row keeps the last period that a tick finished, and the job scheduler works out the later periods from the schedule.
  "Every period counts" depends on it: the tick's timestamp alone does not say which periods were missed.
- **Every period counts, one period at a time.**
  After each call of the body the job scheduler stores that call's period as the last finished one, with the tick's fencing token.
  A call that raises an error ends the tick, and the next tick starts again with that period.
  A tick starts no further period once it has run for the longest job iteration time, and the next tick goes on from the last finished period.
  This handling is for work in which a period depends on the one before it.
- **A first tick.**
  The first tick of a periodic task finds no last finished period.
  Whatever the handling, it calls the body once, with the span from the period before its own to its timestamp, as under "skip missed".
- **A stalled tick** is run again ([recovery.md](recovery.md#stalled-procrastinate-jobs)) and then takes the lease like any tick.
  The exception is a stalled tick of the recovery task, which is marked as finished and not run again.

### The overlap rule

A periodic task's new work can meet its own earlier work: a tick finds an item due again while the submitted job of an earlier tick for that item has not ended.
Each declaration gives an **overlap rule** for this case, with no default.
It is the same overlap rule as a job definition's, with the same mechanism, answers and presets ([locks.md](locks.md#a-second-submitted-job-on-the-same-target)), and not a second one built alike.
A declaration names one of the presets listed there, "by input identity" included, or supplies a rule of its own.
Its only differences are whose earlier work it decides about, and superseding without a further permission.

- **It decides about the periodic task's own earlier work only.**
  The job record of a submitted job from a tick names its periodic task ([job-record.md](job-record.md)).
  In a submit from a tick, the periodic task's overlap rule is asked about an earlier submitted job on the same target that the same periodic task submitted, in place of the job definition's rule.
- **Superseding needs no further permission.**
  The declaration of the rule is the permission: a tick's submit that supersedes the periodic task's earlier work carries no argument that allows superseding.
- **Other work on the same target.**
  For an earlier submitted job that the periodic task did not submit, such as one a person started, the job definition's own overlap rule decides, and superseding is not allowed.
  A tick therefore never cancels work that it did not start: a "decline" or a "supersede" of the job definition's rule gives the answer "declined" or "would supersede", and the body does nothing more for the item.
- **With the handling of missed periods.**
  "Every period counts" submits the work of several periods in a row, so its periodic task usually names "allow both, after the earlier one", and the periods' submitted jobs then run in the order of their periods.

### Schedules that people set

A schedule that a person sets, such as "import my records every night", is stored data and not a declaration.
One periodic task, the schedule timer, runs as often as the finest schedule a person can set, and its body reads the stored schedules and makes a submit for each one that is due.
The schedule record, the schedule timer and what a tick of it does are in [schedules.md](schedules.md).
Procrastinate's page on periodic tasks recommends this for schedules that an application defines.

## Concurrency and failure

### Deduplication

These things together keep a due item from being submitted twice:

- **Once per period.**
  Procrastinate's database makes sure that each period is deferred once, even with several workers.
- **One tick at a time.**
  The lease keeps two ticks of one periodic task from working out what is due at the same time, and the fencing token keeps a stale tick's submits from being made.
- **Nothing older than the last finished period.**
  A tick for a period that is already done or covered ends at once.
- **Once per item and period.**
  The job record of a submitted job from a tick keeps the periodic task's name and the period of the call.
  A tick's submit on the same target, for the same periodic task and period, is declined, whatever the overlap rule answers.
  A body that runs twice for one period, after a failure or a rescue, therefore submits each due item once, also under "allow both".
- **The overlap rule.**
  Across periods, the overlap rule decides whether an item that is due again gets a second submitted job.

## Settings and limits

- **The schedule** of each periodic task: a setting with a default, read when the worker starts ([The declaration](#the-declaration)).
- **The heartbeat interval** and **the stale time**, several intervals long: read by the lease ([The lease](#the-lease)).
- **The longest single run time**: the timeout of a tick ([A tick](#a-tick), set in [loop.md](loop.md#a-job-iteration)).
- **The longest job iteration time**: a tick that runs longer is logged with a warning ([A tick](#a-tick)), and under "every period counts" a tick starts no further period after it ([Missed periods](#missed-periods)).
- **Procrastinate's cutoff for late ticks**: kept at Procrastinate's default, as [Missed periods](#missed-periods) says.

## Fixed in place and seams

### What the design doc of a periodic task says

The design doc of the part that declares a periodic task says:

- Its name, and the setting that its schedule comes from.
- Its handling of missed periods, and why that one fits the work.
- Its overlap rule, a preset or its own, and why.
- The stored state from which the body works out what is due in a span.
- Which external services its body calls itself, if any, why that is not a submitted job, and why each call is safe to repeat.
- Which job definition it submits for a due item, and what that job definition's own overlap rule answers for work that the periodic task did not submit.
- How an item stops being due once the body has handled it, whatever answer its submit got, so that a refused item is not submitted again at every tick.
- How much a call of the body does at most, when many items can be due at once, with the rest left for the next tick.

## Interfaces

- **`declare_periodic`** registers a periodic task from a name, a schedule, a body, a handling of missed periods and an overlap rule ([The declaration](#the-declaration)).
- **The body** is called for a span of time ([The body](#the-body)).
- **The overlap rule** is asked inside a tick's submit ([The overlap rule](#the-overlap-rule)).

## Operational notes

- **A tick waits for a free worker slot.**
  Procrastinate defers a tick on time, but the time at which the tick runs depends on the workers that serve the system queue ([queues-and-priorities.md](queues-and-priorities.md#workers-and-queues)).
- **A killed tick holds its periodic task up for the stale time.**
  Until the lease of a killed tick is stale, the later ticks of its periodic task find it fresh and end at once.
  The stale time therefore bounds how long a killed tick keeps its periodic task from working, the recovery task included.
- **Logs.**
  Each tick is logged with its periodic task's name, its timestamp, how late it started, the periods it handled and how many submits got each answer ([observability.md](observability.md#logs)).
  A tick that ends at once is logged with the reason, and a tick that fails is logged as an error.
  A tick has no job record that would show its calls, so it logs each call to an external service with its operation code, its result, the time taken, its periodic task's name and its period.
- **Load.**
  A schedule as fine as one tick per minute adds one Procrastinate job per minute for each periodic task, on the database server ([index.md](index.md#operational-notes)).
  A tick that works adds one write of its lease row per heartbeat interval.

## Decisions

- [ITER-0001 — Procrastinate as the job queue system](../decisions/ITER-0001-procrastinate-as-the-job-queue-system.md)

## References

All were read on 2026-12-10, except where an entry says otherwise.

- Procrastinate's [page on periodic tasks](https://github.com/procrastinate-org/procrastinate/blob/3.12.0/docs/howto/advanced/cron.md): workers defer periodic tasks and the database defers each period once, the `timestamp` argument, the cutoff of 10 minutes for late ticks, a queue for short periodic tasks so that long tasks do not delay them, and one frequent periodic task for schedules that an application defines.
- Procrastinate's [page on priorities](https://github.com/procrastinate-org/procrastinate/blob/3.12.0/docs/howto/advanced/priorities.md): a larger `priority` number runs first.
- Martin Kleppmann's [How to do distributed locking](https://martin.kleppmann.com/2016/02/08/how-to-do-distributed-locking.html) of 2016, read on 2026-12-09: a lease that expires, and the fencing token that keeps a holder taken for dead from writing.

## See also

- [submit.md](submit.md) — the host app's own submit and its answers.
- [locks.md](locks.md#a-second-submitted-job-on-the-same-target) — the overlap rule of a job definition, its answers and its presets.
- [recovery.md](recovery.md) — the recovery task, and the rescue of a stalled tick.
- [schedules.md](schedules.md) — the schedules that people set, and the schedule timer that submits their due runs.
- [queues-and-priorities.md](queues-and-priorities.md) — the system queue and the `priority` values.
