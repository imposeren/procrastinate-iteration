---
title: Interfaces of the job scheduler
summary: "The operations of the job scheduler that the host app calls, and what each job definition supplies."
layer: architecture
status: [implemented, specified]
milestone: first-release
priority: must
components: [jobs, usage-guard]
tags: [background-jobs]
code:
  - procrastinate_iteration.definitions
  - procrastinate_iteration.scheduler
  - procrastinate_iteration.submitted_jobs
related:
  - behavior/jobs.md
  - architecture/setup.md
  - architecture/jobs/submit.md
  - architecture/jobs/loop.md
  - architecture/jobs/observability.md
  - architecture/jobs/periodic-tasks.md
  - architecture/jobs/schedules.md
  - architecture/usage-guard.md
  - architecture/decisions/ITER-0001-procrastinate-as-the-job-queue-system.md
  - architecture/jobs/stopping-and-cancellation.md
  - architecture/jobs/releases.md
---

# Interfaces of the job scheduler

The [host app](../glossary.md) reaches the [job scheduler](index.md) through a few operations: make a submit, read a submitted job, list a tenant's submitted jobs, cancel one submitted job or all of a tenant's submitted jobs, learn when they have stopped, declare a periodic task, and write the schedules that people set.
Every step that queues work commits together with the job record, so the job record and the queued work never disagree.
Each [job definition](index.md#terms) supplies, in its design doc and code, what the job scheduler needs to run its submitted jobs: the job iterations, the saved state, usage items, resources and locks, limits and the rules for overlap, failed inputs and endings.

## Context and scope

This doc lists what crosses the job scheduler's [boundary](index.md#the-boundary-of-the-job-scheduler) in either direction, and links the docs that give each rule.
The usage guard, the publishing hook and the scheduler-ending handler are what the host app passes in when it [sets up the job scheduler](../setup.md#what-a-host-app-passes-in).
The handler comes with the milestone `later`.
The scheduler-ending hook itself is a method of each job definition ([observability.md](observability.md#the-scheduler-ending-hook)).

## Requirements fulfilled

- [Progress](../../behavior/jobs.md#progress): [Operations for the host app](#operations-for-the-host-app), `read` and the publishing hook.

### Further requirements

> **Not built yet.**
> **Milestone:** `later`

- [Job history](../../behavior/jobs.md#job-history): [Further operations](#further-operations), the list for the job history.
- [Cancelling](../../behavior/jobs.md#cancelling): [Further operations](#further-operations), `cancel` and `cancel_all`.

## Concurrency and failure

### Queueing commits with the job record

Queueing is one operation with the job record.
A new job record and its entry on the waiting list commit together.
Each later step that queues work commits with the job record: dispatch ([fairness.md](fairness.md#the-dispatcher)), a yield ([loop.md](loop.md#yields)), a rescue ([recovery.md](recovery.md#stalled-procrastinate-jobs)), the next stage of a workflow and a start-over ([workflows.md](workflows.md)).
A wake-up commits with the entry whose time it is due at.
The dispatch that follows a release may commit after the release, and never undoes it ([fairness.md](fairness.md#the-dispatcher)).
A job iteration's calls to an external service happen before this operation.

## Interfaces

### The modules

A host app imports each name from the public module of its topic, and each name has this one import path.
The package's root module exports nothing.

| Module | What it holds |
| -- | -- |
| `procrastinate_iteration.scheduler` | The job scheduler, with the operations that a host app calls. |
| `procrastinate_iteration.settings` | The [settings object](../setup.md#settings-and-limits). |
| `procrastinate_iteration.definitions` | What a [job definition](#what-a-job-definition-supplies) is made of. |
| `procrastinate_iteration.submitted_jobs` | The [answers of a submit](submit.md#the-answers), and what the [`read` operation](#operations-for-the-host-app) gives. |
| `procrastinate_iteration.usage_guard` | [The usage guard's interface](../usage-guard.md#the-interface), and the call recorder. |
| `procrastinate_iteration.publishing` | The form of the [publishing hook](observability.md#progress). |
| `procrastinate_iteration.job_context` | The context of the running job, for a host app's [logs](observability.md#logs). |
| `procrastinate_iteration.errors` | The [typed errors](retries-and-limits.md#typed-errors) of external calls, the errors that the package raises, and their common base `ProcrastinateIterationError`. |
| `procrastinate_iteration.testing` | The [test helpers](testing.md#test-helpers). Only a host app's tests import it. |

`procrastinate_iteration.migrations` is the place of the [Alembic revisions](../migrations.md#the-revisions), which a host app names in its Alembic configuration and does not import.
All private modules are in the folder `procrastinate_iteration/_internal/`.
Procrastinate is imported only in private modules.

### Operations for the host app

`submit`, `read`, `cancel`, `cancel_all`, `all_stopped` and `declare_periodic` name operations of this design.
They do not prescribe the names, signatures or form of the code that implements them.

- **`submit`** hands work over for a tenant, with its job definition and input.
  It answers at once that the submit is accepted or declined, would supersede an earlier submitted job, is to be confirmed for its cost, or is refused ([submit.md](submit.md)).
  It joins the caller's transaction or makes one of its own ([The forms of `submit`](#the-forms-of-submit)).

- **`read`** gives one submitted job by its ID, from its [job record](job-record.md):

  - Its ID, its job definition's registered name, its tenant and whether it is watched.
  - Its status and its progress summary.
  - While it is pending, its [pending reason](fairness.md#the-pending-reason), with the usage guard's reason code when it has one.
  - Once it has ended, its end cause and last error, in the job scheduler's terms.

  For an ID that no job record has, `read` gives none.

- **The list of a tenant's unfinished watched submitted jobs** gives the watched ones that have not ended, the oldest submit first, each with what `read` gives.
  In the first release its length is not bounded, since the [submitted-jobs limit](fairness.md#the-submitted-jobs-limit) comes with the milestone `later`.
  A host app uses it to bring a screen up to date when it connects.

`read` and the list take the caller's session, and only read on it.

In the other direction, the job scheduler calls the host app's **publishing hook**, if the host app passed one in.
It does so inside the transaction of every write of a watched submitted job's status, progress summary or ending, and hands the hook the job record's ID, its tenant and the session of that transaction ([observability.md](observability.md#progress)).
What code that gets a session may do with it is in [setup.md](../setup.md#sessions-and-transactions).

Whether an external service is paused is not asked here: a host app reads it from its own [usage guard](../usage-guard.md).

#### The forms of `submit`

**With the caller's session,** the submit is part of the caller's transaction:

- An accepted submit uses that session to write the job record and the entry on the waiting list.
  `submit` never commits it.
- The submitted job is saved when the caller commits, together with the caller's own changes, and a rollback of the caller drops it.
- The package runs the dispatcher [after the caller's commit](../setup.md#the-dispatch-after-a-callers-commit).

**Without a session,** `submit` opens one of its own on the host app's engine, commits, runs the dispatcher when the submit was accepted, and then answers.
A caller that has a session can use this form too, to submit before its own commit.
What follows for such a caller is also in the docstring of `submit`:

- The submitted job may start before the caller's data is committed, so its first job iteration may not find that data.
- The submitted job stays when the caller later rolls back.
- A caller whose submitted job needs its data submits after its own commit.
  A crash between the two then leaves the data without a submitted job.
- A caller that needs both or neither passes its session.
- A caller whose open transaction holds a submit on the same target would wait for itself, since the second submit waits until that transaction ends.
  Such a caller passes its session to both.

#### Further operations

> **Not built yet.**
> **Milestone:** `later`

- **`submit` with superseding allowed,** by an argument that is off by default, lets the new submitted job replace an earlier submitted job on the same target.
- **A list of a tenant's submitted jobs** for the job history: the tenant's [job records](job-record.md) that show in the job history, with their target, status and end cause.
  The job history reads only job records.
- **`cancel`** sets a submitted job's [cancel request](stopping-and-cancellation.md#cancellation), which the loop reads at each checkpoint and at every yield, and the recovery task before it repairs or ends the submitted job.
  It commits on its own and not with a transaction of the caller, and the [scheduler-ending hook](observability.md#the-scheduler-ending-hook) of a submitted job that it cancels at once is called after that commit.
  The host app decides which submitted jobs a person may cancel.
  The job scheduler itself cancels any submitted job it is given.
- **`cancel_all`** sets the cancel request of all of a tenant's submitted jobs that have not ended, optionally only those with one label, and **`all_stopped`** tells when none of them still runs ([stopping-and-cancellation.md](stopping-and-cancellation.md#cancelling-all-of-a-tenants-submitted-jobs)).
- **`declare_periodic`** declares a periodic task ([periodic-tasks.md](periodic-tasks.md#the-declaration)).
- **The operations on a schedule** set, change, disable, enable again, remove and read a schedule that a person sets ([schedules.md](schedules.md#the-operations-on-a-schedule)).

### What a job definition supplies

A job definition's design doc and code give the job scheduler the items below and those of [Further items](#further-items).
A job definition names its resources from the start, although the [locks](locks.md) that read them have the milestone `later`.

- The job iterations, each [declared idempotent or not](loop.md#idempotent-job-iterations), with how each idempotent one that writes is made so.
  A job definition with several job iterations also says which one runs next, from the submitted job's state and input.
- The typed model of its input, on the package's [base model](releases.md#the-base-models), and the code that makes the first saved state from an input ([submit.md](submit.md#the-input-and-the-first-state)).
- The typed [saved state](loop.md#the-saved-state), on its own base model, with its schema version, and the [cursor](loop.md#cursors) with what happens when the external service rejects it.
- Per job iteration or [single action](loop.md#single-actions) that calls an external service, its [usage items](../usage-guard.md#usage-items) from the submitted job's state and input before it runs.
  Its actual items, the failed calls included, are noted in the [call recorder](loop.md#the-call-recorder).
- For a job definition whose submitted jobs call an external service, the usage items of a whole submitted job, computed from the submitted job's input and, where the job definition needs it, from the host app's own stored records, which it reads on the session of the submit's transaction ([submit.md](submit.md#the-cost-check)).
- Optionally, a count of done work in its own units, such as records or pages, from the submitted job's state and input, and the total only when it knows the total ([observability.md](observability.md#progress)).
- The resources it reads and writes, each for the whole submitted job ([locks.md](locks.md#resources)).
- Its running time limit ([retries-and-limits.md](retries-and-limits.md#the-running-time-limit)).
- Optionally, **commit steps**, each code that runs in the transaction of a checkpoint or of an ending ([loop.md](loop.md#the-commit-step)).
- Its registered name ([releases.md](releases.md#a-retired-or-renamed-job-definition)), and an input that stays compatible across releases ([releases.md](releases.md#a-job-definitions-input-across-releases)).
- Whether it is a batch job or a latency-sensitive job, and whether it is watched, as the host app decides, and optionally its queue in place of the default for its kind ([queues-and-priorities.md](queues-and-priorities.md)).
- Its target, as text.
- Its **overlap rule**, which decides what a second submitted job on the same target does: one of the ready-made presets or a rule in its own code ([locks.md](locks.md#a-second-submitted-job-on-the-same-target)).
- How it handles the [errors and endings it meets](observability.md#errors-and-endings-that-a-job-definition-meets).

#### Further items

> **Not built yet.**
> **Milestone:** `later`

- For a job iteration of several calls, how it reports the phase it reached and how it continues from that phase ([loop.md](loop.md#a-job-iteration)).
- Where each read of a resource starts and ends, and where its first and its last write to each resource come ([locks.md](locks.md)).
- The locks its submitted jobs take, in order, with the reason why [no wait breaks the rule against deadlock](locks.md#no-deadlock).
- Where it checks a resource for [edits made outside the job scheduler](locks.md#edits-made-outside-the-job-scheduler), and what it does after one.
- Whether it skips a failed item and goes on, and for which permanent errors ([retries-and-limits.md](retries-and-limits.md#item-level-permanent-errors)).
- Optionally, its own limit on waiting, a time or "never" ([retries-and-limits.md](retries-and-limits.md#the-limit-on-waiting)).
- Whether one of its commit steps may answer "start over", and which of them record work already done ([loop.md](loop.md#the-commit-step)).
- Any earlier names it had ([releases.md](releases.md#earlier-names-and-retired-job-definitions)).
- Whether its submitted jobs show in the [job history](../../behavior/jobs.md#job-history), as the host app decides.
- How long a job record of its submitted jobs is kept after a success, an expected error and an unexpected error ([job-record.md](job-record.md#how-long-a-job-record-is-kept)).
- For an overlap rule that compares input identities, how the job definition computes the input identity, from the same sources as the usage items of a whole submitted job ([locks.md](locks.md#a-second-submitted-job-on-the-same-target)).
- When its submitted jobs may supersede, whether the host app's own submits of it allow superseding ([submit.md](submit.md#further-arguments)).
- For a job definition that a schedule may name, the builder of a scheduled submit's input, its own disabled reasons, and its own limits and checks on schedules ([schedules.md](schedules.md#what-a-schedulable-job-definition-supplies)).
- For a workflow with a fan-out, optionally a **failed-input handler**, which decides what a child's failed input means for the submitted job (without one, the shipped default fails the whole submitted job) ([workflows.md](workflows.md#a-failed-input)).
- For a workflow, optionally how many of a fan-out's children may run at once ([workflows.md](workflows.md#fan-out-and-join)).
- Optionally its own **scheduler-ending hook**, idempotent, in place of the base one that calls the host app's handler ([observability.md](observability.md#the-scheduler-ending-hook)).

## Decisions

- [ITER-0001 — Procrastinate as the job queue system](../decisions/ITER-0001-procrastinate-as-the-job-queue-system.md)
- [ITER-0004 — Pydantic models for inputs and saved states](../decisions/ITER-0004-pydantic-for-inputs-and-saved-states.md)

## See also

- [submit.md](submit.md) — the submit call in full: its arguments, checks and answers.
- [job-record.md](job-record.md) — what `read` and the job history read.
