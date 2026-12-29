---
title: The usage guard's interface
summary: The interface through which the job scheduler asks whether a call to an external service may go out now, and reports what each call used.
layer: architecture
status: specified
milestone: first-release
priority: must
components: [usage-guard]
tags: [rate-limiting, integration, background-jobs]
related:
  - behavior/jobs.md
  - architecture/setup.md
  - architecture/jobs/index.md
  - architecture/jobs/submit.md
  - architecture/jobs/loop.md
  - architecture/jobs/retries-and-limits.md
  - architecture/jobs/fairness.md
  - architecture/jobs/observability.md
  - architecture/jobs/periodic-tasks.md
---

# The usage guard's interface

The **usage guard** is the one part that says whether a call to an [external service](jobs/index.md#the-boundary-of-the-job-scheduler) may go out now, and that is told what each call really used.
The project supplies it and passes it to the [job scheduler](jobs/index.md).
This doc defines the interface between the two, which the job scheduler calls and every usage guard implements.
Its callers describe usage as [usage items](#usage-items), an operation and a count, and never as cost.
What an operation costs, the budgets, the pauses and the health of each external service stay inside the usage guard.

## Context and scope

The package defines the interface and calls it, and brings only a stand-in that always answers "go", for [tests](jobs/testing.md).
Every [job iteration](jobs/index.md#terms) and every workflow [single action](jobs/loop.md#single-actions) that calls an external service goes through the interface.
Every call that a [tick](jobs/periodic-tasks.md#a-tick) makes to one is reported to it.
A submitted job or a periodic task that calls no external service never uses it.
A project may ask the same usage guard for the calls that it makes outside the job scheduler, such as inside a web request.

The usage guard owns what a call costs and whether it may go out.
The job scheduler owns what a submitted job does with the answer: the reserve and the settle around a job iteration, the yield after a "not now", the [cost check](jobs/submit.md#the-cost-check) and the [order of turns](jobs/fairness.md#the-order-of-turns).
The typed errors belong to the job scheduler ([retries-and-limits.md](jobs/retries-and-limits.md#typed-errors)).
The usage guard reads them in what is settled and reported.

## Requirements fulfilled

- [Pacing](../behavior/jobs.md#pacing): [The calls](#the-calls), `check` and `reserve`.
- [Turns](../behavior/jobs.md#turns): [The calls](#the-calls) and [Reservations](#reservations), `settle`.
- [Cost of the work](../behavior/jobs.md#cost-of-the-work): [The calls](#the-calls), `estimate`.
- [An external service with problems](../behavior/jobs.md#an-external-service-with-problems): [The calls](#the-calls), `check` and `reserve`.

## Building blocks

### The interface

The interface lets a third party that restricts usage say whether a call may go out, and lets the caller tell it how much was used.
The job scheduler sees only usage items, a reservation and the answers below.

#### Who asks

Every call on the interface names who asks:

- The tenant, which only a `report` may leave out: for a tick's call, since a tick belongs to no tenant, and for a call that goes out before the tenant is known, such as one of a sign-in.
- Whether a person waits for the answer, which is true for a latency-sensitive job and for a call inside a web request, and false for a batch job and for a tick.
- A caller key, which the usage guard uses only to tell callers apart: the submitted job, the web request, or for a tick its periodic task's name and its period.

#### Usage items

A **usage item** is an operation code and a count, such as 12 calls of an operation that reads one page of a tenant's records.
The operation code names one sort of call to an external service, with the external service as its prefix, such as `crm.contacts_page`, and the usage guard knows what that operation costs.

A caller that does not know the count yet gives a count per unit, such as the pages of three lists.
The usage guard multiplies the count by what it expects per unit for that operation.
A caller sharpens its items as it learns more: once a submitted job knows how many records a list has, it gives the number of pages.

An operation that only sometimes happens, such as the refresh of an access token before the job iteration's own call, is no item before the job iteration.
When it happened, it is among the actual items, since `settle` charges the difference.

#### The calls

`estimate`, `check`, `reserve`, `settle` and `report` name operations of this design.
They do not prescribe the names, signatures or form of the code that implements them.

| Call | Asked | Answer |
| -- | -- | -- |
| `estimate` | Before a submitted job is accepted, by [who asks](#who-asks), with the usage items of the whole submitted job. | Whether the cost fits what is left of the budgets that are compared at submit, and a cost summary for a screen to show. It takes nothing. |
| `check` | Before a Procrastinate job is dispatched, by who asks, with the usage items of its next job iteration. | "Go", or "not now" with a retry time and a reason. It takes nothing. |
| `reserve` | Right before a job iteration, a single action or a call inside a web request, by who asks, with its usage items. | "Go" with a reservation, or "not now" with a retry time and a reason. It never waits. |
| `settle` | Right after the job iteration, the single action or the call, with the reservation and the actual items. | The cost that was charged, as a number. |
| `report` | After a call that went out without a reservation, by who asks, with the actual items: every call of a tick, and those that a project makes that way outside the job scheduler. | Nothing. |

- **No call gets a session of the job scheduler,** and `check`, `reserve` and `settle` are called outside any transaction of the package ([setup.md](setup.md#the-usage-guards-calls)).
  So a usage guard may use a connection of the same pool for them, and what it writes stays when a submitted job's transaction rolls back.
- **`estimate` is called inside the transaction of the submit.**
  A usage guard answers it without a connection of the same pool, or accepts that the submit then holds two.
- **`estimate` compares only what the usage guard chooses to compare at submit.**
  Which budgets those are is the usage guard's own rule, and the job scheduler does not know it.
  When none applies to the items, the answer is that the cost fits, and the cost summary is empty.
  A budget that only paces calls is never among them: it is asked per job iteration, through `check` and `reserve`.
- **The cost summary** of `estimate` is opaque to the job scheduler, which passes it on to the screen that asked.
  An empty summary means that there is no cost to show.
- **A cost that does not fit** leaves the decision to the job scheduler: its [over-cost policy](jobs/submit.md#the-over-cost-policy) decides whether a person is asked to confirm or the submit is refused.
- **The reason** of a "not now" is a short code, such as a low budget or an external service with problems.
  The job scheduler does not act on it: it keeps it in the job record beside the pending reason `usage-guard` ([fairness.md](jobs/fairness.md#the-pending-reason)) and writes it to the logs.
- **The `check` call is cheap and promises nothing.**
  It answers from the same state as the `reserve` call, so a Procrastinate job is not dispatched only to yield at once.
  A Procrastinate job that passed the check can still get a "not now" at its `reserve` call.
- **The charged cost** that `settle` returns is a number without a unit.
  The job scheduler adds these numbers per tenant to decide whose [turn](jobs/fairness.md#the-order-of-turns) is next, and knows nothing else about them.
  It does so once the turns are built, which have the milestone `later`.

#### Reservations

A **reservation** is the handle that a "go" from `reserve` returns.
It stands for the cost that the usage guard set aside for the items.

- **Settled once.**
  `settle` names the reservation and the actual items: the operations that were really called and how often.
  The usage guard charges the difference between what it set aside and what was used.
- **Failed calls are settled too.**
  The actual items include the calls that failed, each with its [typed error](jobs/retries-and-limits.md#typed-errors): rate limited, temporary or permanent.
  `report` carries them in the same way.
- **Settling never fails.**
  When more was used than is left, the usage guard keeps the debt, and later reserves get "not now" until it is covered.
- **A reservation that is never settled** keeps what was set aside as charged, and lapses after a time that the usage guard sets.
  This is what a killed worker leaves behind.

#### Errors of a usage guard

A usage guard answers and does not raise.
When it raises all the same, such as when its own store cannot be reached, the job scheduler lets no call go out on a guess:

- **`estimate`**: the error reaches the caller of the submit.
- **`check`**: the error is logged, and the entry waits for the first retry delay with the pending reason `retry-time`.
  The other entries go on.
- **`reserve`**: the job iteration does not run, and the error is handled as an [unexpected error](jobs/retries-and-limits.md#one-retry-mechanism).
- **`settle`**: the error is logged, and the submitted job goes on, since its call has been made.

A "not now" whose retry time is not in the future is taken as one second from now, so a submitted job never asks without a pause.

## See also

- [How jobs run](../behavior/jobs.md) — what a project gets of the pacing, in plain words.
- [Setting the package up](setup.md) — how the project passes its usage guard in, and outside which transactions it is called.
- [The loop of job iterations](jobs/loop.md#between-two-job-iterations) — the reserve and the settle around a job iteration.
