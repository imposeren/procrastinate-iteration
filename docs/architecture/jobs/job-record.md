---
title: The job record
summary: "The job scheduler's one record per submitted job: what it holds and its statuses."
layer: architecture
status: [implemented, specified]
milestone: first-release
priority: must
components: [jobs, storage]
tags: [background-jobs]
code:
  - procrastinate_iteration.submitted_jobs
related:
  - behavior/jobs.md
  - architecture/jobs/observability.md
  - architecture/jobs/workflows.md
  - architecture/jobs/loop.md
  - architecture/jobs/submit.md
  - architecture/decisions/ITER-0001-procrastinate-as-the-job-queue-system.md
  - architecture/jobs/stopping-and-cancellation.md
  - architecture/jobs/releases.md
---

# The job record

The [job scheduler](index.md) keeps one job record for each [submitted job](index.md#terms), across all its Procrastinate jobs and stages, apart from Procrastinate's tables.
It holds what the job scheduler knows about the submitted job, from its submit to its end: who it is for, its status, its saved state, its progress and why it ended.
A submitted job has one of the statuses in [Statuses](#statuses), some of them terminal.
A submitted job with fan-out children stays `running` while only its children wait, and each child keeps its own part in a child record.

## Context and scope

The job record is the job scheduler's own row in the [host app](../glossary.md)'s database, next to the waiting list, the permits and the locks ([fairness.md](fairness.md), [locks.md](locks.md)).
Procrastinate's tables hold the [Procrastinate jobs](index.md#terms) that are queued or running, and finished Procrastinate jobs until the [recovery task](recovery.md#the-recovery-task) deletes them.
The job scheduler reads none of them as a submitted job's state.
The first release deletes neither job records nor finished Procrastinate jobs, since the cleanup comes with the milestone `later`.
The job history reads only job records, through the [job scheduler's interface](interfaces.md).
The host app's own records, such as what a person sees of a submitted job's end, are not part of it.

## Requirements fulfilled

- [How it ends](../../behavior/jobs.md#how-it-ends): [Statuses](#statuses).
- [Waiting too long](../../behavior/jobs.md#waiting-too-long): [What it holds](#what-it-holds) and [Further fields](#further-fields).

### Further requirements

> **Not built yet.**
> **Milestone:** `later`

- [Job history](../../behavior/jobs.md#job-history): [Further fields](#further-fields), [Statuses](#statuses) and [How long a job record is kept](#how-long-a-job-record-is-kept).
- [Cancelling](../../behavior/jobs.md#cancelling): [Further fields](#further-fields) and [Statuses](#statuses).

## Building blocks

### What it holds

The job record holds:

- Its ID, a UUID of version 7 ([migrations.md](../migrations.md)), which is the submitted job's ID and the same for all of its Procrastinate jobs.
- Its job definition, by its [registered name](releases.md#a-retired-or-renamed-job-definition), its tenant, whether it is a batch job or a latency-sensitive job, and its queue.
- Whether it is watched, copied from its job definition at the submit.
- The [request ID](submit.md#the-call) of the web request that submitted it, when one did.
- Its status and, with a terminal status, its [end cause](observability.md#the-end-cause) with what the end cause carries.
- While it is pending, its [pending reason](fairness.md#the-pending-reason) once one is found, with the usage guard's reason code for the pending reason `usage-guard`.
- Its input, as the submit gave it ([a job definition's input across releases](releases.md#a-job-definitions-input-across-releases)).
- Its [saved state](loop.md#the-saved-state).
- Its [progress summary](observability.md#progress), watched or not.
- The counters that the [limits](retries-and-limits.md#limits-on-a-submitted-job) read, its running time among them, and the [last error](observability.md#the-end-cause) the submitted job met.
- Its last [fencing token](locks.md#holder-and-fencing-token), which each dispatch and each rescue raises.
- The number of its calls to external services, for the [log line of its end](observability.md#logs).
- The time it was submitted, which the [waiting time limit of latency-sensitive jobs](fairness.md#latency-sensitive-work-that-waits-too-long) counts from.
- Its target, which the [overlap rule](locks.md#a-second-submitted-job-on-the-same-target) looks for when another submitted job is submitted.

#### Further fields

> **Not built yet.**
> **Milestone:** `later`

The job record also holds:

- Whether it shows in the job history, copied from its job definition at the submit, so a record of a retired job definition still shows or stays hidden.
- Its [labels](submit.md#further-arguments).
- With a terminal status, whether its [scheduler-ending hook](observability.md#the-scheduler-ending-hook) is due, has run or was given up.
- With the status `failed`, whether the error that ended it was expected ([How long a job record is kept](#how-long-a-job-record-is-kept)).
- While a job iteration that is not idempotent runs, the [marker](loop.md#job-iterations-that-are-not-idempotent) that names it.
- Among its counters, the count of its [start-overs](workflows.md#starting-over), and the running time of its own stages and of its fan-out children.
- The time of its last progress, which the [limit on waiting](retries-and-limits.md#the-limit-on-waiting) counts from, and the mark that a long wait was logged.
- A cancel request, set when a person cancels the submitted job, a newer submitted job supersedes it or the host app [cancels all of the tenant's submitted jobs](stopping-and-cancellation.md#cancelling-all-of-a-tenants-submitted-jobs), with which of these it was.
- Its input identity, which an [overlap rule](locks.md#a-second-submitted-job-on-the-same-target) may compare when a second submitted job on the same target is submitted.
- For a submitted job that comes from a tick, the name of its periodic task and the period it was submitted for ([periodic-tasks.md](periodic-tasks.md#deduplication)).
- For a workflow, the [state of its stages and fan-outs](workflows.md).

### Statuses

Its statuses and what causes each move are below.
The first release has neither `cancelled` nor `refused`, and a move whose linked section has the milestone `later` comes with that section.

| Status | Meaning | Moves |
| -- | -- | -- |
| `pending` | The submitted job waits on the waiting list or in Procrastinate's queue. | To `running`, `cancelled` or `failed`, as [the moves of a pending submitted job](#the-moves-of-a-pending-submitted-job) say. |
| `running` | A worker runs the submitted job's job iterations. | To `pending`, as [the moves of a running submitted job](#the-moves-of-a-running-submitted-job) say. To `succeeded`, `failed` or `cancelled` when the submitted job ends. |
| `succeeded` | Terminal: the submitted job is done. | None. |
| `failed` | Terminal: the submitted job ended without finishing, and the record says why. | None. |
| `cancelled` | Terminal: a person cancelled the submitted job, a newer submitted job superseded it, or the host app cancelled the tenant's submitted jobs. | None. |
| `refused` | Terminal: the [host app's own submit](submit.md#the-call) was refused ([submit.md](submit.md#further-answers)). The record says why. | None: the record is created with this status. |

#### The moves of a pending submitted job

A pending submitted job moves to one of these statuses:

- `running` is set when a worker slot begins one of its Procrastinate jobs.
  When the [publishing hook](observability.md#progress) raises an error as the worker slot begins the Procrastinate job, the status `running` is undone, and the submitted job stays `pending` for its next try or becomes `failed` at a [limit](retries-and-limits.md#limits-on-a-submitted-job).
- `cancelled` is set when a person cancels it, a newer submitted job supersedes it or the host app cancels all of the tenant's submitted jobs.
- `failed` is set when the [limit on waiting](retries-and-limits.md#the-limit-on-waiting), the [waiting time limit of latency-sensitive jobs](fairness.md#latency-sensitive-work-that-waits-too-long) or the limit on rescues ends it, or when its job definition is retired ([releases.md](releases.md#earlier-names-and-retired-job-definitions)).
  It is also set when a worker slot begins one of its Procrastinate jobs and finds a [saved state's version](releases.md#the-saved-states-version) that it cannot read, or the [running time limit](retries-and-limits.md#the-running-time-limit) already reached.

#### The moves of a running submitted job

A running submitted job that has not ended moves to `pending`:

- When it [yields](loop.md#yields).
- When a finished stage or a join [queues the next stage](workflows.md#stages).
- When it [starts over](workflows.md#starting-over).
- When the recovery task [rescues it](recovery.md#stalled-procrastinate-jobs) or [puts it back on the waiting list](recovery.md#the-recovery-task).

### How long a job record is kept

> **Not built yet.**
> **Milestone:** `later`

Each job definition sets how long a job record of its submitted jobs is kept after each kind of ending ([interfaces.md](interfaces.md#what-a-job-definition-supplies)):

- **A success**: the status `succeeded`.
- **An expected error**: the status `failed` after an error that the job definition's own code catches, or one that the job definition names as expected, as Celery's `throws` option of a task does.
- **An unexpected error**: the status `failed` after any other failure, a limit that ends the submitted job included.

The loop marks whether an error was expected when it sets the status `failed`.
These kinds are about keeping only.
Here, a typed error counts as unexpected when the job definition's code does not catch it and the job definition does not name it.
The [retry mechanism](retries-and-limits.md#one-retry-mechanism) uses the word "unexpected" only for an exception that is not a typed error.
A record with the status `cancelled` or `refused` is kept as long as after an expected error.
A keeping time may be zero, which leaves the record to the next cleanup.
A job definition whose submitted jobs show in the [job history](../../behavior/jobs.md#job-history) sets no keeping time of zero.
For example, a job definition that reads the list of a person's documents from an external service each time a screen opens keeps no record after a success or an expected error, and keeps one longer after an unexpected error.
A job definition that sets no keeping time, and a retired one, get the default keeping times, which are settings above zero ([recovery.md](recovery.md#settings-and-limits)).
The [recovery task](recovery.md#the-recovery-task) deletes the records whose keeping time has passed.

### A submitted job with fan-out children

> **Not built yet.**
> **Milestone:** `later`

A submitted job with [fan-out children](workflows.md#fan-out-and-join) is `running` from the first child's start until the join, also while all its children wait or have yielded.
Only the children wait: the submitted job does not go back to `pending`, does not count again against the [submitted-jobs limit](fairness.md#the-submitted-jobs-limit) and has no pending reason.
Each child keeps whether it waits or a worker runs it, its saved state, its marker, its counters, the time of its last progress and its part of the progress in a [child record](workflows.md#fan-out-and-join) of its own, and not in the job record.
A yield, a rescue or a repair of one child changes that child's record and leaves the submitted job `running`.
A child whose input fails is different: the job definition's failed-input handler decides whether the submitted job goes on, and the shipped default fails the whole submitted job ([workflows.md](workflows.md#a-failed-input)).

## Decisions

- [ITER-0001 — Procrastinate as the job queue system](../decisions/ITER-0001-procrastinate-as-the-job-queue-system.md)

## See also

- [observability.md](observability.md#the-end-cause) — the end causes and what each carries.
- [recovery.md](recovery.md#the-recovery-task) — when the recovery task deletes a job record that has ended.
