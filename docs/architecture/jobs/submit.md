---
title: Submitting work to the job scheduler
summary: How work is handed to the job scheduler through one submit call, and how that call decides what happens to the work.
layer: architecture
status: [implemented, specified]
milestone: first-release
priority: must
components: [jobs, storage]
tags: [background-jobs, admission-control]
code:
  - procrastinate_iteration.scheduler.JobScheduler.submit
related:
  - architecture/jobs/interfaces.md
  - behavior/jobs.md
  - architecture/usage-guard.md
  - architecture/jobs/fairness.md
  - architecture/jobs/locks.md
  - architecture/jobs/observability.md
  - architecture/jobs/loop.md
  - architecture/decisions/ITER-0001-procrastinate-as-the-job-queue-system.md
  - architecture/jobs/stopping-and-cancellation.md
---

# Submitting work to the job scheduler

A [host app](../glossary.md) hands work to the [job scheduler](index.md) with one call, `submit`.
The call decides at once, in one transaction and before anything is queued, whether the submitted job is accepted.
An accepted submitted job is pending, first on its tenant's [waiting list](fairness.md#the-waiting-list), until a worker slot begins its Procrastinate job.
A submit that is not accepted says why: an earlier submitted job on the same target, too many submitted jobs, or a cost that is more than is left of a budget that is compared at submit.
A submitted job replaces an earlier submitted job on the same target only when the submit allows it, so the caller can have the person agree first.

## Context and scope

The job scheduler owns the submit call, its checks and the job record it creates.
Other docs own the rest:

- The rule for a second submitted job on the same target is in [locks.md](locks.md#a-second-submitted-job-on-the-same-target).
- The submitted-jobs limit is in [fairness.md](fairness.md#the-submitted-jobs-limit).
- What the work costs is the [usage guard](../usage-guard.md)'s answer, and this doc says only what the job scheduler does with it.
- What a person sees of a refusal is the host app's to decide.

## Requirements fulfilled

- [Starting the same work again](../../behavior/jobs.md#starting-the-same-work-again): [The checks](#the-checks), [The answers](#the-answers) and [A submit that would supersede](#a-submit-that-would-supersede).

### Further requirements

> **Not built yet.**
> **Milestone:** `later`

- [How it ends](../../behavior/jobs.md#how-it-ends): [Further answers](#further-answers).
- [Cost of the work](../../behavior/jobs.md#cost-of-the-work): [The cost check](#the-cost-check), [The over-cost policy](#the-over-cost-policy) and [Further answers](#further-answers).
- [A limit on waiting jobs](../../behavior/jobs.md#a-limit-on-waiting-jobs): [The checks](#the-checks) and [Further answers](#further-answers).
- [Asking before replacing](../../behavior/jobs.md#asking-before-replacing): [Further arguments](#further-arguments) and [A submit that would supersede](#a-submit-that-would-supersede).

## Terms

The words of these docs follow the batch schedulers ([References](#references)).
Work is **submitted**, **dispatched** to Procrastinate and **cancelled**.
What **pending** and **starts** mean is in the overview's [Terms](index.md#terms).
"Schedule" is kept for the times that a person sets for work ([schedules.md](schedules.md)).

## Building blocks

### The call

`submit` names the job definition and the tenant, and gives the submitted job's input.
It also says who asks: a person, or the host app itself.
The **host app's own submit** is one that no person asks for at that moment, such as the submit for a schedule that is due.
In the first release nothing reads who asks.
Every submit says it all the same, so no caller changes when the [over-cost policy](#the-over-cost-policy) comes.

It takes these optional arguments:

- **The caller's session,** by which the submit joins the caller's transaction ([the forms of `submit`](interfaces.md#the-forms-of-submit)).
- **The request ID** of the web request that makes the submit, which the host app supplies and the job record keeps.
  The job scheduler only adds it to the [log lines](observability.md#logs) of the submitted job.
  A submit that no web request makes, such as one from a tick, has none.

#### The input and the first state

Before the checks, `submit` validates the input with the job definition's [typed model](releases.md#the-base-models).
An input that the model refuses is a programming error: it raises, and it is not one of the [answers](#the-answers).
For an accepted submit, the job definition makes the first [saved state](loop.md#the-saved-state) from the input, in the transaction of the submit.
The [dispatcher](fairness.md#the-dispatcher) needs that state before the submitted job starts, since the usage items of the first job iteration come from it and from the input.

#### Further arguments

> **Not built yet.**
> **Milestone:** `later`

A person's submit may carry the person's confirmation of the cost.

`submit` also takes an argument by which the caller allows superseding, which is off by default.
Only with superseding allowed may the new submitted job replace an earlier submitted job on the same target.
The argument's name and form are the code's to choose.
A person's submit allows superseding only after the person has agreed to replace the earlier work, as [Asking before replacing](../../behavior/jobs.md#asking-before-replacing) says.
The host app's own submit allows it as its job definition says ([interfaces.md](interfaces.md#further-items)).
A submit from the tick of a periodic task does not carry the argument: its periodic task's own overlap rule decides about that periodic task's earlier work, and it never supersedes other work ([periodic-tasks.md](periodic-tasks.md#the-overlap-rule)).

`submit` also takes these optional arguments, which the job record keeps:

- **A queue** in place of the one that the job definition names ([queues-and-priorities.md](queues-and-priorities.md)).
  It must be a queue that some worker serves, and never the system queue.
  A submit that names another queue is a programming error: it raises, and it is not one of the [answers](#the-answers).
  The override holds for every Procrastinate job of this submitted job.
- **Labels**, short strings that the job scheduler stores with the submitted job and never reads.
  [`cancel_all`](stopping-and-cancellation.md#cancelling-all-of-a-tenants-submitted-jobs) can select a tenant's submitted jobs by one of them.
  A host app may, for example, give a submitted job a label for each account at an external service that its work uses.

### The checks

The call makes these checks, in this order:

1. **An earlier submitted job on the same target.**
   The job scheduler looks for a submitted job of the same tenant and the same job definition on the same target that has not ended.
   When it finds one, it asks the job definition's overlap rule, which answers that the new submitted job is declined, supersedes the earlier one, is allowed beside it, or is allowed and starts after it ([locks.md](locks.md#a-second-submitted-job-on-the-same-target)).
   A submitted job that would supersede the earlier one does so only when the submit allows superseding.
   A submitted job that is allowed beside the earlier one, or after it, passes this check.
2. **The submitted-jobs limit.**
   The tenant may have only a limited number of pending submitted jobs of the new submitted job's kind, batch or latency-sensitive ([fairness.md](fairness.md#the-submitted-jobs-limit)).
   A submitted job that supersedes a pending submitted job takes its place and is not refused by this limit.
   A submitted job that is allowed beside an earlier one, or after it, counts like any new submitted job.
3. **The cost check.**
   A submitted job that costs more than is left of a budget that is compared at submit is not accepted as it is: it is to be confirmed or refused ([The cost check](#the-cost-check)).

The first check that does not pass gives the answer, and the later checks are not made.

The first release makes the first check with the preset "decline" as the only overlap rule, and makes the third as [The cost check](#the-cost-check) says.
The submitted-jobs limit and superseding have the milestone `later`.

### The answers

| Answer | When | What the call changes |
| -- | -- | -- |
| Accepted | Every check passes. The answer names the new submitted job by its ID. | A job record with the status `pending` and an entry on the tenant's waiting list. |
| Declined | An earlier submitted job on the same target is not replaced, by the overlap rule's answer. The answer names it. | Nothing. |

#### Further answers

> **Not built yet.**
> **Milestone:** `later`

| Answer | When | What the call changes |
| -- | -- | -- |
| Accepted, supersedes | Every check passes, the submit allows superseding, and the submitted job replaces an earlier submitted job, which the answer names. | As for accepted, with the entry naming the earlier submitted job, and the cancel request of the earlier submitted job. |
| Would supersede | The submitted job would replace an earlier submitted job on the same target, and the submit does not allow superseding. The answer names the earlier submitted job. | Nothing. |
| Confirm the cost | A person's submit without a confirmation costs more than is left, and the over-cost policy is to ask. The answer carries the cost summary. | Nothing. |
| Refused | At the submitted-jobs limit, for any submit. Or the cost is more than is left, for the host app's own submit or a person's under the over-cost policy "refuse". The answer gives the reason. | Nothing for a person's submit. For the host app's own submit, a job record with the terminal status `refused` and the reason. |

A submit may also be accepted while an earlier submitted job on the same target is still pending or running, after the overlap rule's answer "allow both", with or without "after the earlier one".
For a submitted job that starts after the earlier one, the entry on the waiting list names the earlier submitted job.

The job history shows a refused submitted job of the host app's own submit when its job definition shows its submitted jobs there, because it lists job records ([interfaces.md](interfaces.md)).
After the commit, the submit calls the job definition's [scheduler-ending hook](observability.md#the-scheduler-ending-hook) for that submitted job, and for a superseded submitted job that it [cancels at once](stopping-and-cancellation.md#cancellation).

### The cost check

Each job definition whose submitted jobs call an external service gives the usage items of a whole submitted job ([interfaces.md](interfaces.md#what-a-job-definition-supplies)).
The job scheduler passes them to the usage guard's `estimate` operation, which answers whether the cost fits what is left and gives a cost summary for the caller to show ([usage-guard.md](../usage-guard.md#the-calls)).
The job scheduler does not read the summary.

The usage guard's rule decides which budgets `estimate` compares.
Examples are a quota that resets at a set time and a budget that the host app gives a tenant.
For work that is covered only by a budget that paces calls, the cost always fits and the summary is empty, so the cost check never asks and never refuses.

A job definition that gives no usage items for a whole submitted job has no cost check.

The first release calls `estimate` and has no over-cost policy, so a usage guard used with it always answers that the cost fits.
When one answers that the cost does not fit, the submit raises an error, and no job record is made.

#### The over-cost policy

> **Not built yet.**
> **Milestone:** `later`

When the cost does not fit, the job scheduler applies the rule of [Cost of the work](../../behavior/jobs.md#cost-of-the-work) for such a submitted job:

- **A person's submit** follows the **over-cost policy**, which has these values:

  - **Ask**, the default: the submit is answered with a request to confirm, and no job record is made.
    The submitted job is accepted when the submit comes again with the confirmation.
  - **Refuse**: the submit is refused with the reason that the work costs more than is left, and no job record is made.

- **The host app's own submit**, such as work that a schedule starts, is refused, whatever the policy.

The job scheduler reads the over-cost policy by tenant in one place, as it reads the [limits per tenant](fairness.md#settings-and-limits), so a value per tenant can take the place of one setting for all without a change to these rules.

## Runtime

### A submit that would supersede

> **Not built yet.**
> **Milestone:** `later`

A caller that acts for a person submits first without superseding allowed.
When the answer is "would supersede", the caller submits again with superseding allowed once the person has agreed ([Asking before replacing](../../behavior/jobs.md#asking-before-replacing) says what the person is asked).
That submit decides again from the start, because the earlier submitted job may have ended or the budget may have changed in between.
It may therefore be accepted without superseding, declined, answered with a request to confirm the cost, or refused.

The host app's own submit that gets "would supersede" ends there, like a declined one, and leaves no job record.
For a periodic task's tick, either answer means that the item is already being handled by a submitted job that the periodic task did not submit ([periodic-tasks.md](periodic-tasks.md#the-overlap-rule)).

## Concurrency and failure

### One transaction

The checks and everything an answer changes commit together: the job record, its entry on the waiting list and the cancel request of a superseded submitted job.
With the caller's session, this is the caller's transaction, and the caller's own changes commit with it.
Without one, it is a transaction that `submit` opens and commits ([the forms of `submit`](interfaces.md#the-forms-of-submit)).

- **The lock on the target.**
  The transaction locks the job definition's target for the tenant until it ends, so two submits on the same target decide one after the other.
- **No lock on the earlier submitted job's record.**
  `submit` reads that record without a row lock, and only a submit that supersedes has to lock it.
  A caller may hold a lock on a row that the [commit step](loop.md#the-commit-step) of the earlier submitted job also writes, and that commit step locks its job record first, so a lock on the record here could end in a deadlock.
  The answer "declined" may then name a submitted job that ends a moment later, which does no harm.
- **The dispatch comes after the commit.**
  A submit defers nothing in Procrastinate.
  After the commit of an accepted submit, the [dispatcher](fairness.md#the-dispatcher) runs in a transaction of its own ([setup.md](../setup.md#the-dispatch-after-a-callers-commit)).

## Settings and limits

> **Not built yet.**
> **Milestone:** `later`

- **The over-cost policy**, by tenant: read by [The over-cost policy](#the-over-cost-policy).
- **The submitted-jobs limits** per kind of submitted job: read by the submitted-jobs limit check in [The checks](#the-checks), and set as [fairness.md](fairness.md#the-submitted-jobs-limit) says.

## Decisions

- [ITER-0001 — Procrastinate as the job queue system](../decisions/ITER-0001-procrastinate-as-the-job-queue-system.md)
- [ITER-0004 — Pydantic models for inputs and saved states](../decisions/ITER-0004-pydantic-for-inputs-and-saved-states.md)

## References

Both were read on 2026-12-09, in the docs of Slurm 26.11.

- Slurm's [sbatch](https://slurm.schedmd.com/sbatch.html): the vocabulary of submitted, pending and running jobs.
- Slurm's [resource limits](https://slurm.schedmd.com/resource_limits.html): a submission beyond the limit on submitted jobs is denied at submit.

## See also

- [fairness.md](fairness.md) — what happens to a pending submitted job: the waiting list, the limits per tenant and the dispatcher.
- [locks.md](locks.md#a-second-submitted-job-on-the-same-target) — the overlap rule, its answers and its presets.
- [How jobs run](../../behavior/jobs.md#asking-before-replacing) — what the host app asks a person before their earlier work is replaced.
- [usage-guard.md](../usage-guard.md) — the usage items and the `estimate` call.
