---
title: Stopping and cancellation
summary: How submitted jobs are stopped and cancelled, one at a time or all of a tenant's at once.
layer: architecture
status: [implemented, specified]
milestone: first-release
priority: must
components: [jobs]
tags: [background-jobs, iterable-jobs]
related:
  - architecture/jobs/loop.md
  - architecture/jobs/recovery.md
  - architecture/jobs/locks.md
  - architecture/jobs/interfaces.md
  - architecture/jobs/submit.md
  - architecture/jobs/observability.md
  - architecture/jobs/workflows.md
  - architecture/jobs/periodic-tasks.md
  - architecture/jobs/retries-and-limits.md
  - behavior/jobs.md
  - architecture/decisions/ITER-0001-procrastinate-as-the-job-queue-system.md
  - architecture/jobs/job-record.md
  - architecture/jobs/testing.md
  - architecture/setup.md
---

# Stopping and cancellation

A [loop of job iterations](loop.md) stops on purpose when its worker is told to stop, and when its submitted job has a cancel request.
Both are read by the loop between two job iterations, so neither cuts a job iteration in the middle.
A worker that is told to stop makes its loops yield once the running job iteration has ended, and their submitted jobs continue later from their saved state.
A job iteration that outlasts the graceful timeout is aborted instead ([A worker that is told to stop](#a-worker-that-is-told-to-stop)).
Cancelling comes with the milestone `later`, and the first release builds the stop of a worker.
A cancel request ends the submitted job as `cancelled`, except in the cases that [Cancellation](#cancellation) names.

## Context and scope

The loop, its [checkpoints](loop.md#checkpoints-and-the-slice) and its [yields](loop.md#yields) are in [loop.md](loop.md), and this doc gives what the loop does when it reads the stop flag or a cancel request.
A worker that is killed without a stop signal, and a Procrastinate job that Procrastinate aborts when the graceful timeout ends, are handled by [recovery.md](recovery.md).
Why a [host app](../glossary.md) cancels all of a tenant's submitted jobs is the host app's own: this doc gives the calls it uses.

## Requirements fulfilled

- [A stop of the worker](../../behavior/jobs.md#a-stop-of-the-worker): [A worker that is told to stop](#a-worker-that-is-told-to-stop).

### Further requirements

> **Not built yet.**
> **Milestone:** `later`

- [Other endings](../../behavior/jobs.md#other-endings): [Cancellation](#cancellation), [The status after the last child](#the-status-after-the-last-child) and [A cancel that the recovery task finishes](#a-cancel-that-the-recovery-task-finishes).
- [Cancelling](../../behavior/jobs.md#cancelling): [Cancellation](#cancellation), [A cancel while a fan-out is open](#a-cancel-while-a-fan-out-is-open), [The status after the last child](#the-status-after-the-last-child), [A cancel that the recovery task finishes](#a-cancel-that-the-recovery-task-finishes) and [Cancelling all of a tenant's submitted jobs](#cancelling-all-of-a-tenants-submitted-jobs).
- [Replacing the earlier job, or running both](../../behavior/jobs.md#replacing-the-earlier-job-or-running-both): [Cancellation](#cancellation).

## Runtime

### A worker that is told to stop

- **The stop flag.**
  The package's [worker run](../setup.md#a-worker) handles the stop signals SIGTERM and SIGINT itself, and the handler only sets the **stop flag** and asks the Procrastinate worker to stop.
  Setting the flag is the only code of the job scheduler that runs because of a signal.
  A worker that [ends by itself](../setup.md#a-worker) sets the flag too.
- **Read between job iterations.**
  The loop reads the stop flag after every job iteration, before it reserves for the next one and, at a checkpoint, before it reads the signs that other work waits.
  When the flag is set, the loop yields: the job iteration that was running has finished, and the next one does not start.
  The stop flag therefore never cuts a job iteration in the middle.
- **What Procrastinate does.**
  A Procrastinate worker that is asked to stop waits for its running Procrastinate jobs to end.
  Procrastinate has no documented sign that a running Procrastinate job gets before the timeout, and its code shows none, which is why the worker run keeps a flag of its own.
- **The graceful timeout is longer than the longest job iteration.**
  The worker run sets Procrastinate's `shutdown_graceful_timeout` from a setting.
  Its value is longer than the [longest job iteration time](loop.md#a-job-iteration) and shorter than the time that the worker's process or container gets to stop.
  A job iteration that keeps to the longest job iteration time therefore ends, and its loop yields, before the timeout ends.
  A [commit step](loop.md#the-commit-step) and the calls of the [publishing hook](observability.md#progress) come on top, so a host app whose steps or hook are slow sets a longer graceful timeout.
- **A job iteration that overstays.**
  The timeout at the longest job iteration time cuts a job iteration before the graceful timeout ends, as long as the event loop runs.
  A job iteration that blocks the event loop may still run when the graceful timeout ends.
  Procrastinate then aborts the Procrastinate job, which for an async task is an asyncio cancellation in the middle of a call.
  The loop does not turn this into a yield, and Procrastinate does not run it again, because the job scheduler's tasks have no Procrastinate retry strategy ([retries-and-limits.md](retries-and-limits.md#one-retry-mechanism)).
  The recovery task then handles the submitted job in its case "Submitted jobs without a Procrastinate job" ([recovery.md](recovery.md#the-recovery-task)), and a submitted job that it puts back continues from its last checkpoint.
- **A tick or a single action that outlasts the graceful timeout.**
  The graceful timeout is set against the longest job iteration time only, and the [longest single run time](loop.md#a-job-iteration) may be longer.
  A [tick](periodic-tasks.md#a-tick) or a [single action](workflows.md#stages) that still runs when the graceful timeout ends is therefore aborted like any Procrastinate job, and recovery handles it like any interrupted one.
  A single action's submitted job then goes through the same case of the recovery task, and a submitted job that it puts back runs the single action again from the checkpoint before it ([Single actions](loop.md#single-actions)).
  An aborted tick is handled as [periodic-tasks.md](periodic-tasks.md#a-tick) says.

Procrastinate's [shutdown page](https://github.com/procrastinate-org/procrastinate/blob/3.12.0/docs/howto/advanced/shutdown.md) gives the wait for running Procrastinate jobs, the timeout and the abort (checked 2026-12-08).
Procrastinate 3.12.0's [`worker.py`](https://github.com/procrastinate-org/procrastinate/blob/3.12.0/procrastinate/worker.py) and [`job_context.py`](https://github.com/procrastinate-org/procrastinate/blob/3.12.0/procrastinate/job_context.py) show that a running Procrastinate job gets no sign during the timeout, and that an async one is cancelled at once when it ends (checked 2026-12-09).
A worker that is killed without a stop signal is covered in [recovery.md](recovery.md).

### Cancellation

> **Not built yet.**
> **Milestone:** `later`

A person cancels a submitted job through the job scheduler's interface, which sets the cancel request in the job record.
A newer submitted job that supersedes one sets the same request, and starts only after that submitted job has ended ([locks.md](locks.md#a-second-submitted-job-on-the-same-target)).

- A pending submitted job is taken off the waiting list at once, and its status becomes `cancelled`.
- A running submitted job reads the request at its next checkpoint and stops there: the job iteration before that checkpoint has finished, and no further one starts.
  Its status becomes `cancelled`, except in the cases below, and its permit and locks are released in the same transaction.
- A running submitted job that yields before its next checkpoint reads the request in the transaction of the [yield](loop.md#yields), whatever the reason for the yield: a failed job iteration, a "not now" of the usage guard, a worker that is told to stop or any other.
  It then stops in the same way and does not go back to the waiting list, where it could otherwise wait until a limit ends it as failed.
- A submitted job with an open fan-out stops as [A cancel while a fan-out is open](#a-cancel-while-a-fan-out-is-open) says.

In these cases a submitted job with a cancel request does not end as `cancelled`:

- **All its work is done.**
  When its last job iteration or single action returns a commit step that [records work already done](loop.md#the-commit-step), its status becomes `succeeded`.
- **A change may be only partly made.**
  When a job iteration or single action that is [not idempotent](loop.md#job-iterations-that-are-not-idempotent) has an unknown outcome or raises an unexpected error, or when recovery finds its marker, the status becomes `failed` with the [end cause](observability.md#the-end-cause) `partly-made`.
  A fan-out child in which this happens under the request ends the submitted job the same way, once the fan-out has stopped ([The status after the last child](#the-status-after-the-last-child)).

After the terminal status is committed, the submitted job's [scheduler-ending hook](observability.md#the-scheduler-ending-hook) is called when the [table of endings](observability.md#the-endings) gives the ending to it.
Whichever ended the submitted job calls the hook: the operation that cancelled it at once, the worker that stopped it, or the recovery task that [finished the cancel](#a-cancel-that-the-recovery-task-finishes).
The job scheduler undoes nothing of what the submitted job did before it stopped ([Cancelling](../../behavior/jobs.md#cancelling)).

#### A cancel while a fan-out is open

> **Not built yet.**
> **Milestone:** `later`

A submitted job with an open [fan-out](workflows.md#fan-out-and-join) is `running` also while all its children wait, such as for a paused external service.
What a cancel request does therefore depends on whether a worker runs one of the children, which their child records say:

- **No worker runs a child.**
  The submitted job is cancelled at once, like a pending one: its children's entries are taken off the waiting list, and its status becomes `cancelled`.
- **A worker runs a child.**
  Each such child reads the request when its Procrastinate job begins and at each checkpoint, and stops there.
  A child that yields or marks its input under the request stops too: it does not go back to the waiting list, and it queues no next stage.
  Under a cancel request the [failed-input handler](workflows.md#a-failed-input) is not asked: an input that fails is only marked as failed, with its reason.
  The child after which no worker runs any other sets the submitted job's status in the same transaction, as [The status after the last child](#the-status-after-the-last-child) says.

The transaction that decides this locks the job record and the child records.
A child that begins at the same moment is either seen as running, or finds that no permit names it and [does nothing](locks.md#holder-and-fencing-token).

#### The status after the last child

> **Not built yet.**
> **Milestone:** `later`

When the fan-out has stopped under a cancel request, the last child or the recovery task ends the submitted job.
It reads the marks of the fan-out's inputs in the job record, the one it has just written included:

- **A change may be only partly made**: the status becomes `failed` with the end cause `partly-made`, when a mark as failed has the reason that a change may have been only partly made and holds no answer of the failed-input handler.
- **Otherwise** the status becomes `cancelled`.

A mark without an answer was made under the request.
A mark with one was made before it, and the [handler's answer](workflows.md#a-failed-input) has already said what that failure means for the submitted job.

The transaction that sets the status also removes the entries of the fan-out's children that are left on the waiting list.

#### A cancel that the recovery task finishes

> **Not built yet.**
> **Milestone:** `later`

A worker that dies cannot stop its submitted job itself, so the [recovery task](recovery.md) does it when it finds what the worker left: a stalled Procrastinate job that a permit still names, a submitted job without a Procrastinate job, or a lost fan-out child.
It reads the cancel request first, before it puts a submitted job back and before it applies a limit.
It follows the same rules as a worker that stops: [Cancellation](#cancellation), and for a fan-out child [A cancel while a fan-out is open](#a-cancel-while-a-fan-out-is-open).
These things differ:

- **The marker takes the place of the error.**
  The recovery task cannot see how the work broke off.
  When the job record or the child record holds the [marker of a job iteration that is not idempotent](loop.md#job-iterations-that-are-not-idempotent), a change may be only partly made.
  For a child, the recovery task then marks the input as failed with that reason.
- **A second reason to end the job may be there.**
  The submitted job or the child may also have reached the [limit on rescues](retries-and-limits.md#limits-on-a-submitted-job), or its [job definition may be retired](releases.md#earlier-names-and-retired-job-definitions).
  The cancel wins over both, and the marker wins over the cancel.

#### Cancelling all of a tenant's submitted jobs

> **Not built yet.**
> **Milestone:** `later`

A host app cancels all of a tenant's submitted jobs at once, such as before it deletes or blocks the tenant's work ([Cancelling](../../behavior/jobs.md#cancelling)).
`cancel_all` does this, and `all_stopped` tells when none of them still runs ([interfaces.md](interfaces.md)).

- **What it selects.**
  `cancel_all` takes the tenant and, optionally, a [label](submit.md#further-arguments), and selects the tenant's submitted jobs that have not ended and carry that label.
  A label can name, for example, one of the tenant's accounts at an external service, so that disconnecting this account cancels only the work that uses it.
- **One transaction.**
  It sets the cancel request of every selected submitted job in one transaction, with the end cause `cancelled-by-host-app` and the reason code that the caller gives, such as "account deleted".
  The job scheduler stores the reason code and never reads it.
  A host app that shows the reason in its job history words it from the reason code.
  Each submitted job then stops as a single call of the `cancel` operation would make it stop ([Cancellation](#cancellation)).
- **Hooks.**
  For each submitted job that it cancels at once, `cancel_all` calls the scheduler-ending hook after its commit.
  For each other one, the worker or the recovery task, whichever ends it, calls the hook after that commit, when the ending goes to the hook ([observability.md](observability.md#the-scheduler-ending-hook)).
  The hook gets the reason code with the end cause.
- **The host app blocks later submits.**
  `cancel_all` acts on the submitted jobs that exist when it commits, and the job scheduler keeps no flag that closes a tenant to new submits.
  The host app blocks its submits for the tenant before it calls `cancel_all`, because only the host app knows why.
- **`all_stopped`.**
  It answers, from the job records alone, whether every selected submitted job has a terminal status and no scheduler-ending hook of theirs is still due.
  The caller asks again until the answer is yes, and how it waits between two asks is its own choice.
  A running submitted job stops after at most one checkpoint interval and one [longest job iteration time](loop.md#a-job-iteration).
  A submitted job whose worker was killed stops when [the recovery task finishes the cancel](#a-cancel-that-the-recovery-task-finishes).

## Settings and limits

- **Procrastinate's `shutdown_graceful_timeout`**: set by the worker run from `worker_shutdown_timeout_seconds` ([setup.md](../setup.md#settings-and-limits)), within the bounds that [A worker that is told to stop](#a-worker-that-is-told-to-stop) gives.

## Decisions

- [ITER-0001 — Procrastinate as the job queue system](../decisions/ITER-0001-procrastinate-as-the-job-queue-system.md)

## References

All were read on 2026-12-08.

- Shopify's job-iteration for Ruby, [how iteration works](https://github.com/Shopify/job-iteration/blob/v1.20.0/guides/iteration-how-it-works.md): a stop that waits for the running job iteration.
- Sidekiq's [iterable jobs](https://github.com/sidekiq/sidekiq/wiki/Iteration): cancellation read by the loop.

## See also

- [loop.md](loop.md) — the loop of job iterations that reads the stop flag and the cancel request.
- [recovery.md](recovery.md) — a worker that is killed, and a Procrastinate job that is aborted when the graceful timeout ends.
- [interfaces.md](interfaces.md) — `cancel`, `cancel_all` and `all_stopped`.
