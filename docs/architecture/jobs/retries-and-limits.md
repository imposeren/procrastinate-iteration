---
title: Retries and limits
summary: How the job scheduler retries failed calls to an external service, and the limits that end a submitted job that would otherwise go on forever.
layer: architecture
status: [implemented, specified]
milestone: first-release
priority: must
components: [jobs]
tags: [background-jobs, retries, errors]
code:
  - procrastinate_iteration.errors
related:
  - behavior/jobs.md
  - architecture/jobs/loop.md
  - architecture/usage-guard.md
  - architecture/setup.md
  - architecture/jobs/recovery.md
  - architecture/jobs/observability.md
  - architecture/decisions/ITER-0001-procrastinate-as-the-job-queue-system.md
  - architecture/jobs/stopping-and-cancellation.md
---

# Retries and limits

The code that calls an [external service](index.md#the-boundary-of-the-job-scheduler) never retries: it raises a typed error, and the [job scheduler](index.md) retries for every external service in one place.
A retry is a yield, so a submitted job that waits for its next try holds no worker slot.
An external service whose calls fail widely is paused by the [usage guard](../usage-guard.md), and not by the job scheduler.
Limits on errors, on Procrastinate jobs without progress, on rescues, on rate-limited waiting time, on running time, on start-overs and on waiting end a submitted job that would otherwise go on forever.
A submitted job that a limit ends gets the status `failed` with the reason, and releases its locks.

## Context and scope

The job scheduler owns the typed errors, the retry mechanism and the limits.
The code that calls an external service owns the mapping from that service's responses to the typed errors.
The loop passes the typed error of a failed call, when it has one, to the usage guard when it settles or reports the calls of the job iteration ([loop.md](loop.md#between-two-job-iterations)).
What the usage guard does with them is its own part: how a 429 slows calls down, and when widespread temporary errors pause an external service.

## Requirements fulfilled

- [How it ends](../../behavior/jobs.md#how-it-ends): [Typed errors](#typed-errors), [Limits on a submitted job](#limits-on-a-submitted-job) and [One retry mechanism](#one-retry-mechanism).
- [Pacing](../../behavior/jobs.md#pacing): [One retry mechanism](#one-retry-mechanism).
- [An external service with problems](../../behavior/jobs.md#an-external-service-with-problems): [Limits on a submitted job](#limits-on-a-submitted-job).

### Further requirements

> **Not built yet.**
> **Milestone:** `later`

- [Other endings](../../behavior/jobs.md#other-endings): [The limits on rate-limited waiting time and on start-overs](#the-limits-on-rate-limited-waiting-time-and-on-start-overs) and [Item-level permanent errors](#item-level-permanent-errors).
- [Cost of the work](../../behavior/jobs.md#cost-of-the-work): [Limits on a submitted job](#limits-on-a-submitted-job).
- [The limit for other jobs](../../behavior/jobs.md#the-limit-for-other-jobs): [The limit on waiting](#the-limit-on-waiting).

## Building blocks

### Typed errors

The code that calls an external service raises one of these errors, and each carries what a retry needs:

| Error | Meaning | Carries |
| -- | -- | -- |
| Rate limited | The external service refused the call because of a rate limit. | The wait time from the `Retry-After` header, when the service gave one, and the scope that the external service throttled, as below. |
| Temporary | The call failed in a way that may pass, such as a 5xx, a timeout or a refused connection. | Only the outcome below, which every typed error carries. |
| Permanent | The call can never succeed, such as a change to a document that was deleted. | The reason, and the item it concerns when it concerns one. |

The throttled scope of a rate-limited error is all of the [host app](../glossary.md)'s calls to the external service, or only those for the tenant of the failed call, since some external services throttle per user.

Every typed error also carries its **outcome**: whether the call may have taken effect, which is "no effect" or "unknown".
The outcome matters only for a job iteration that is [not idempotent](loop.md#job-iterations-that-are-not-idempotent).
The code that calls the external service sets the outcome for each error.
An error raised before any call has gone out, such as for a missing access token, has the outcome "no effect".
So does a failed call that only prepares the job iteration's own call, such as a refresh of the access token, whatever the defaults below say, since the job iteration's own call has not gone out.
By default:

- A 4xx, rate limited or permanent, means "no effect", since the external service rejected the request.
- A refused connection means "no effect", since the request never reached the external service.
- A timeout or a 5xx means "unknown", since the external service may have applied the write.

The code that calls an external service may set "unknown" for a specific answer of that service that does not prove the request was rejected, or "no effect" for one that proves it, in place of the default.

A second external service with other limits maps its responses to the same errors and needs no retry code of its own.

### Limits on a submitted job

Reaching a limit sets the submitted job's status to `failed` with the limit as the [end cause](observability.md#the-end-cause), which names the limit.
No code of the job definition sees that ending, so the job scheduler calls the job definition's [scheduler-ending hook](observability.md#the-scheduler-ending-hook) after the commit.
The hook comes with the milestone `later`, and in the first release a host app [reads](interfaces.md) the ending from the job record.

These rules hold for each of them:

- A limit of N ends the submitted job at the Nth time, so with a limit of 3 rescues, the third killed worker ends it.
- When one event reaches two limits, the end cause names the one that comes first in the list below.

The limits are:

- **Temporary errors in a row for the same job iteration.**
  Temporary and unexpected errors count.
  Rate-limited errors do not count, and a job iteration that succeeds resets the count.
  When the loop goes back to the state that was saved last, the job iterations after that state count as not finished, for this limit and for the limit on Procrastinate jobs without progress.

- **Procrastinate jobs without progress.**
  The limit is the number of the submitted job's Procrastinate jobs in a row that end without a finished job iteration or single action.
  What a Procrastinate job does to the count depends on how it ends:

  - **With a yield after a finished job iteration or single action:** it resets the count.
  - **With any other yield:** it counts, whatever the reason for the yield, except a "not now" from the usage guard, which leaves the count as it was.
    A low budget and an external service with problems are therefore not held against the submitted job.
  - **Broken off with an error,** so that it has Procrastinate's status `failed` and the [recovery task](recovery.md#the-recovery-task) puts its submitted job back: it counts, also when it had finished a job iteration.
    The count then begins at 1 when a checkpoint had saved one.
  - **With a killed worker, or aborted at the end of the graceful timeout:** it does not count.
    It resets the count when a checkpoint had saved a job iteration or single action that it finished, and otherwise leaves the count as it was, since nothing is known of a later one.
    The limit on rescues below counts a killed worker.
  - **On a worker that does not know the registered name of the job definition:** it leaves the count as it was, since it changes no record ([releases.md](releases.md#a-retired-or-renamed-job-definition)).

  A submitted job whose job iteration always meets a 429 ends here.
  A submitted job whose job iterations succeed without ever moving its cursor has progress for this limit, and ends at the limit on running time.

- **Rescues.**
  The limit is the number of times the submitted job was rescued after a killed worker ([recovery.md](recovery.md#stalled-procrastinate-jobs)).
  Nothing resets the count.
  A submitted job that kills its own worker, for example by using too much memory, ends here.

- **Running time.**
  The limit is the time in which workers have run the submitted job ([The running time limit](#the-running-time-limit)).

The limits on rate-limited waiting time, on start-overs and on waiting have sections of their own below.

The job record holds the counters these limits read.
It also keeps the submitted job's [last error](observability.md#the-end-cause), which the end cause carries, so a limit reached through an external service's errors can be told from another.
A fan-out child has these counters in its own [child record](workflows.md#fan-out-and-join), except the count of start-overs, since a child never starts over.
A limit that a child reaches fails that child's input and not the submitted job.
What a failed input means for the submitted job is the answer of the job definition's failed-input handler, and the shipped default fails the whole submitted job ([workflows.md](workflows.md#a-failed-input)).
The recovery task applies the limits on rescues and on waiting ([recovery.md](recovery.md#the-recovery-task)), and the worker applies the others.
One more limit holds for latency-sensitive jobs only, the [waiting time limit of latency-sensitive jobs](fairness.md#latency-sensitive-work-that-waits-too-long).
The first release runs latency-sensitive jobs only, so this limit bounds every wait there, the wait after rate-limited errors included.
The longest hold of a write lock is not a limit: it only logs a warning ([locks.md](locks.md#a-submitted-job-that-holds-a-write-lock)).

#### The limits on rate-limited waiting time and on start-overs

> **Not built yet.**
> **Milestone:** `later`

- **Rate-limited waiting time.**
  The limit is the total time the submitted job has waited after rate-limited errors.
- **Start-overs.**
  The limit is the number of times the submitted job may [start over](workflows.md#starting-over).
  Nothing resets the count.
  A submitted job whose code asks to start over at every pass, for example because of a bug, ends here.

#### The running time limit

The **running time** of a submitted job is the time in which workers run its Procrastinate jobs, those of its fan-out children in every [pass](workflows.md#starting-over) included, added up.
No wait counts: not for the usage guard, a lock, a permit, a turn, a worker slot, an earlier submitted job or a retry time.
The limit is set per job definition, and ends a submitted job that goes on working with no end.

- **When time is added.**
  Every checkpoint, yield, [start-over](workflows.md#starting-over) and ending adds the time since the Procrastinate job began, or since its last checkpoint.
  It is added to the counter in the same write that saves the state or sets the status.
  A single action adds its whole run when it ends.
  The worker measures the time with its own clock.
- **When the limit is applied.**
  The worker compares the counter, plus the time since the last addition, with the limit when a Procrastinate job begins and at every checkpoint.
  A single action is checked when it begins, and the [longest single run time](loop.md#a-job-iteration) bounds it after that.
- **A rescue adds nothing.**
  The time that a killed worker ran since its last checkpoint is not in the counter.
  The work of that time runs again and is counted then.
- **A fan-out child** counts its running time in its child record, and is checked against the limit on its own while it runs.
  The transaction that marks its input, as done or as failed, adds the child's running time to the counter in the job record.
  The submitted job is checked against the sum when the stage after the join begins.

#### The limit on waiting

> **Not built yet.**
> **Milestone:** `later`

A submitted job makes **progress** each time one of its job iterations or single actions finishes.
The limit on waiting is how long a waiting submitted job may go without progress before it is ended ([The limit for other jobs](../../behavior/jobs.md#the-limit-for-other-jobs)).
The time counts from its last progress, or from its submit when it has made none.
It counts whatever the reason for the wait is, a "not now" included.

- **The limit's value** is a default for all job definitions, a setting.
  A job definition may give a time of its own, or "never".

- **What is stored.**
  The job record keeps the time of the last progress.
  The checkpoint, yield, start-over or ending that follows a finished job iteration or single action writes it, in the same write as the state.

- **Only work that waits is ended.**
  The limit applies to a pending submitted job, and to a fan-out child that no worker runs.
  While a worker runs the submitted job, the limit does not end it.
  A start by a worker is no progress: after a yield without a finished job iteration or single action, the time still counts from the last progress.

- **"Never".**
  A submitted job of such a job definition is not ended.
  Once its last progress is older than the default limit, the recovery task logs an error and sets a mark in the job record that a long wait was logged.
  While the mark is set nothing more is logged, and the next progress clears it, so one wait gives one error.

- **A fan-out child** has its own last progress and its own mark in its [child record](workflows.md#fan-out-and-join), and is checked on its own:

  - A child that has finished a job iteration is checked against its own last progress, and the progress of its siblings does not save it.
  - A child that has finished none is checked against the newest progress of any child of its fan-out, or against the time the fan-out was made while no child has any.
    A child that waits for its turn behind its siblings therefore does not fail while they get further.

- **A submitted job with an open fan-out** is not checked itself, since its children wait and it does not.
  The join sets its last progress.

A wait that reaches this limit means that something is wrong, such as an external service that stays down for days, a lock that nobody releases, or a call that costs more than its budget can ever hold.
Before that, whoever runs the deployment can see the wait in the logs: in the [pending reason](fairness.md#the-pending-reason), in the [warning for a long hold of a write lock](locks.md#a-submitted-job-that-holds-a-write-lock) and in the lines that the [usage guard](../usage-guard.md) writes.

## Runtime

### One retry mechanism

The job scheduler retries by yielding ([loop.md](loop.md#yields)), and the entry on the waiting list carries the time before which it is not dispatched.
The yield also defers a [wake-up](fairness.md#the-dispatcher) for that time, which runs the dispatcher, so the retry is dispatched when its time comes and not at the next sweep.

- **After a rate-limited error**, the rest of the submitted job waits until the time the error gives, plus a random jitter.
  The largest jitter is the same setting as after a temporary error.
  A time of more than 365 days, from an error or from a "not now" of the usage guard, counts as 365 days.
  Without such a time, the wait is the delay after a temporary error, which grows here with the Procrastinate jobs in a row without progress, and the error still does not count as a temporary one.
  The jitter keeps many submitted jobs that got the same wait time from coming back at the same moment.
- **After a temporary error**, the rest waits with a delay that grows from one error to the next, with jitter.
  The first delay, its growth, its maximum and the largest jitter are settings.
- **After an unexpected error**, which is any exception that is not one of the typed errors, the loop saves the state after the last finished job iteration.
  It then handles the error like a temporary one, and the error counts toward the same limit.
  When that state cannot be stored, because its model refuses it or a value has no form in JSON, the loop goes back to the state that was saved last.
  A bug or a database error therefore neither loses the progress nor runs the submitted job again forever.
  An error of the job definition is an unexpected error too when it picks the next job iteration, gives that job iteration's usage items or, at a checkpoint, gives the count of done work.
  So is a state that cannot be stored at a checkpoint or at a yield.
- **After a permanent error**, the submitted job's status becomes `failed`, unless the job definition treats the error as [item-level](#item-level-permanent-errors).
- **A job iteration that is not idempotent** follows these rules only after an error whose outcome is "no effect".
  After a typed error whose outcome is unknown, whatever its type, or an unexpected error, the submitted job's status becomes `failed`, as [loop.md](loop.md#job-iterations-that-are-not-idempotent) says.

The job scheduler's Procrastinate tasks have no Procrastinate retry strategy, so Procrastinate never runs a Procrastinate job again on its own.
A Procrastinate job that Procrastinate aborts at the end of the graceful timeout ([stopping-and-cancellation.md](stopping-and-cancellation.md#a-worker-that-is-told-to-stop)), or that ends any other way without a yield or a terminal status, is handled by the job scheduler's [recovery](recovery.md), so one mechanism handles every interrupted Procrastinate job.
A call that a host app makes outside the job scheduler, such as inside a web request, gets no retry from the job scheduler.

#### Item-level permanent errors

> **Not built yet.**
> **Milestone:** `later`

Each job definition's design doc decides whether its submitted jobs skip a failed item and go on, and for which permanent errors.
Such an error is item-level.
The loop then records the item as skipped, with the reason, in the job record and goes on with the next job iteration.
A permanent error that the job definition has not marked as item-level ends the whole submitted job.

## Settings and limits

The names and defaults of the settings that the first release reads are in [setup.md](../setup.md#settings-and-limits).

- **The first delay, its growth, its maximum and the largest jitter** of the retry after a temporary error: read by [One retry mechanism](#one-retry-mechanism).
- **The limits on temporary errors in a row, on Procrastinate jobs without progress and on rescues**: read by [Limits on a submitted job](#limits-on-a-submitted-job).
- **The running time limit**, per job definition: read by [The running time limit](#the-running-time-limit).

### Further settings

> **Not built yet.**
> **Milestone:** `later`

- **The limit on rate-limited waiting time**, and **the limit on start-overs**, one value for all job definitions, whose default value [Other endings](../../behavior/jobs.md#other-endings) gives: read by [The limits on rate-limited waiting time and on start-overs](#the-limits-on-rate-limited-waiting-time-and-on-start-overs).
- **The default limit on waiting**, whose default value [The limit for other jobs](../../behavior/jobs.md#the-limit-for-other-jobs) gives, and **a job definition's own time or "never"**: read by [The limit on waiting](#the-limit-on-waiting).

## Ways not taken

- **Retries in the code that calls an external service, or in Procrastinate.**
  Retrying happens only in the job scheduler ([One retry mechanism](#one-retry-mechanism)), at one point in the stack, so a failed call is never retried by two layers at once.

## Decisions

- [ITER-0001 — Procrastinate as the job queue system](../decisions/ITER-0001-procrastinate-as-the-job-queue-system.md)

## References

All were read on 2026-12-08, except where an entry says otherwise.

- Rails' [continuable jobs](https://github.com/rails/rails/blob/v8.1.4.1/activejob/lib/active_job/continuable.rb): an error after progress becomes a continuation, and `max_resumptions` limits continuations.
- Oban Pro's [DynamicLifeline](https://oban.pro/docs/pro/1.6.4/Oban.Pro.Plugins.DynamicLifeline.html): rescues are counted, and a job at its last attempt is not rescued again.
- Sidekiq Enterprise's [rate limiting](https://github.com/sidekiq/sidekiq/wiki/Ent-Rate-Limiting): a job that keeps meeting a limit is rescheduled a bounded number of times.
- The AWS Builders' Library on [timeouts, retries and backoff with jitter](https://builder.aws.com/content/3EumjoZascWd1oZiEgL8ORlv3qE/timeouts-retries-and-backoff-with-jitter): retry at one point in the stack, limit the attempts, add jitter.
- Slurm's [sbatch](https://slurm.schedmd.com/sbatch.html), read on 2026-12-09 in the docs of Slurm 26.11: `--time` sets "a limit on the total run time of the job allocation".

## See also

- [loop.md](loop.md) — the loop that these retries and limits act on.
- [usage-guard.md](../usage-guard.md) — what reads the typed errors of settled calls.
- [observability.md](observability.md#errors-and-endings-that-a-job-definition-meets) — which of these errors a job definition's code can catch, which endings reach the scheduler-ending hook, and how yields and failures are logged apart.
