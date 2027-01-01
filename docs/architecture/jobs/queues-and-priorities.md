---
title: Queues and priorities
summary: Which Procrastinate queue and priority each job gets, and which worker services serve which queues.
layer: architecture
status: [implemented, specified]
milestone: first-release
priority: must
components: [jobs]
tags: [background-jobs]
related:
  - behavior/jobs.md
  - architecture/jobs/fairness.md
  - architecture/jobs/locks.md
  - architecture/jobs/loop.md
  - architecture/jobs/periodic-tasks.md
  - architecture/usage-guard.md
  - architecture/decisions/ITER-0001-procrastinate-as-the-job-queue-system.md
---

# Queues and priorities

Every [Procrastinate job](index.md#terms) goes to a Procrastinate queue, which says which workers may take it, and carries a Procrastinate `priority` value, which says which of the Procrastinate jobs a worker may take runs first.
Each job definition names its queue, by default the batch queue or the latency-sensitive queue, and system Procrastinate jobs go to the reserved system queue.
A latency-sensitive job should start soon, for example because a person waits for its result, and runs ahead of batch work.
A batch job may wait behind other work, for example a bulk import.
A batch job on a worker that also serves the latency-sensitive job's queue hands its worker slot over at its next checkpoint, unless it holds a write lock.
One worker can serve every queue, and a bigger setup adds worker services for some queues.

## Context and scope

This doc gives the queues, the `priority` values and the differences between batch jobs and latency-sensitive jobs.
Other docs give the rest:

- The permits and the limits per tenant, which decide when a Procrastinate job may be queued at all, are in [fairness.md](fairness.md).
- Which work is latency-sensitive is the [host app](../glossary.md)'s to decide, in each job definition.
- How a worker service is deployed is the host app's own.

## Requirements fulfilled

- [Pacing](../../behavior/jobs.md#pacing): [Queues and priority values](#queues-and-priority-values) and [Batch jobs and latency-sensitive jobs](#batch-jobs-and-latency-sensitive-jobs).

### Further requirements

> **Not built yet.**
> **Milestone:** `later`

- [Jobs that nobody waits for](../../behavior/jobs.md#jobs-that-nobody-waits-for): [Batch jobs and latency-sensitive jobs](#batch-jobs-and-latency-sensitive-jobs).
- [A limit on waiting jobs](../../behavior/jobs.md#a-limit-on-waiting-jobs): [Batch jobs and latency-sensitive jobs](#batch-jobs-and-latency-sensitive-jobs).

## Building blocks

### Queues and priority values

The `priority` value is a whole number, and of two Procrastinate jobs that a worker may take, the one with the larger number runs first.
This section is the one place that gives the numbers, and the other docs of this folder name a priority by its number here.

The first release has latency-sensitive jobs and system Procrastinate jobs only, with 20 and 30 as fixed values.
The settings for the values, batch jobs, write locks, a queue that a submit names and batch pools come with the milestone `later`.

| Procrastinate job | Default queue | Default `priority` value |
| -- | -- | -- |
| Of a latency-sensitive job | `procrastinate_iteration.latency` | 20 |
| A system Procrastinate job: a tick of a periodic task, the recovery task's included, or a wake-up | `procrastinate_iteration.system` | 30 |

- **The default names** start with the package's name.
  So they never equal a queue of a host app that [uses Procrastinate directly](../setup.md#using-procrastinate-directly).
- **The length of a queue's name** is at most 40 bytes, also for a queue that a job definition names.
  Procrastinate notifies its workers on a channel named `procrastinate_queue_v1#` plus the queue's name, and PostgreSQL refuses a channel name above 63 bytes.
- **A submitted job's queue.**
  Each job definition names its queue, and the default depends on its kind.
  The queue decides only which workers take the submitted job's Procrastinate jobs: the kind still decides the `priority` value, the permits and the limits ([fairness.md](fairness.md#permits)).
  Every Procrastinate job on a queue other than the system queue belongs to a submitted job with a permit.
- **Every named queue is served.**
  A setting, the **served queues**, lists the queues that the setup's worker services serve together.
  What the settings object checks of the list is in [Allowed values](../setup.md#allowed-values).
  Registering refuses a job definition that names the system queue or a queue with a name that is too long.
  When a process of the host app enters the job scheduler, the job scheduler checks that every job definition's queue is in the list, and a failed check stops the start.
- **The system queue** holds the system Procrastinate jobs: the ticks of [periodic tasks](periodic-tasks.md#a-tick), the recovery task's among them, and the [wake-ups](fairness.md#the-dispatcher).
  They belong to no tenant, take no permit and are short.
- **A worker that serves several queues** takes the Procrastinate job with the largest `priority` value across them, and of equal ones the one that was deferred first.
  One worker that serves every queue orders all Procrastinate jobs as one queue would.
  A system Procrastinate job then takes the next worker slot that becomes free, ahead of batch and latency-sensitive work.
  No running submitted job yields for it: [batch jobs yield only for user work](#batch-jobs-and-latency-sensitive-jobs).

#### Further priority values and queues

> **Not built yet.**
> **Milestone:** `later`

The numbers are defaults that settings can change, and the gaps between them leave room for a value in between.

| Procrastinate job | Default queue | Default `priority` value |
| -- | -- | -- |
| Of a batch job | `procrastinate_iteration.batch` | 10 |
| Of a submitted job that holds a write lock, batch or latency-sensitive ([locks.md](locks.md#a-submitted-job-that-holds-a-write-lock)) | Its submitted job's queue | 30 |

- One [submit](submit.md#further-arguments) may name another queue than its job definition's for its submitted job.
- Once batch pools are built, the job scheduler also checks that each served queue but the system queue belongs to exactly one [batch pool](fairness.md#permits).
- A worker also checks that its own queues are in the list of served queues.

### Batch jobs and latency-sensitive jobs

The first release has latency-sensitive jobs only.
Batch jobs come with the milestone `later`, and with them the limits per tenant and the hand-over of a worker slot.

Latency-sensitive work runs as a submitted job too, and not inside the web request that asks for it, so the retries and the progress have one code path.
A call that the host app makes inside a web request itself is no submitted job ([index.md](index.md)).
The submit answers with the submitted job's ID, and the host app gets the result through the [job record](job-record.md) and the [publishing hook](observability.md#progress).
A watched submitted job, whose progress shows live, does not become a latency-sensitive job for that reason alone.

When no other latency-sensitive job is ahead of it, a latency-sensitive job waits at most until one running Procrastinate job on a worker slot that serves its queue gives up its slot.
A running Procrastinate job, such as another latency-sensitive job's, gives it up at its end or at a forced yield.
With several latency-sensitive jobs, the wait grows with their number.
Waits for a lock, a permit or a paused external service come on top of the wait for a worker slot.

#### How the two kinds differ

> **Not built yet.**
> **Milestone:** `later`

|  | Batch job | Latency-sensitive job |
| -- | -- | -- |
| Queue and default `priority` value ([Queues and priority values](#queues-and-priority-values)) | The batch queue, 10. | The latency-sensitive queue, 20, so on a worker that serves both queues it takes the next free worker slot ahead of batch work. |
| Running-jobs limit per tenant | The [running-jobs limit](fairness.md#the-running-jobs-limits), which applies only while another tenant's batch work waits. | A small [limit of its own](fairness.md#the-running-jobs-limits), which always applies. |
| Submitted-jobs limit per tenant | Its own [limit on pending batch jobs](fairness.md#the-submitted-jobs-limit). | Its own limit on pending latency-sensitive jobs ([A limit on waiting jobs](../../behavior/jobs.md#a-limit-on-waiting-jobs)). |
| A usage guard that keeps a low budget for latency-sensitive work, which is the host app's choice | Gets "not now" and yields, so what is left goes to latency-sensitive work. | Goes on while the budget covers the call. |
| A latency-sensitive job waits for a worker slot | Hands its worker slot over when its worker serves that job's queue too: it yields at its next checkpoint, unless it [holds a write lock](locks.md#a-submitted-job-that-holds-a-write-lock). | Goes on. |
| Locks | Takes, keeps and waits for them by the rules of [locks.md](locks.md). | The same rules: it also waits while a lock it needs is not free. |

A Procrastinate job whose submitted job holds a write lock gets `priority` 30, above latency-sensitive work, whether its submitted job is a batch job or a latency-sensitive job ([locks.md](locks.md#a-submitted-job-that-holds-a-write-lock)).

A batch job yields only for user work: for a latency-sensitive job that waits for a worker slot, and for another tenant's batch work that waits ([loop.md](loop.md#yields)).
It does not yield for a system Procrastinate job, which waits for a free worker slot unless a worker of its own serves the system queue ([Workers and queues](#workers-and-queues)).

The hand-over of a worker slot and the locks are separate things.
A batch job that yields to latency-sensitive work gives up its worker slot and keeps every read lock it holds.
A latency-sensitive job that needs a lock which a batch job holds therefore still waits for it ([locks.md](locks.md#waiting-for-a-lock)).

These Procrastinate jobs give up their worker slot for a waiting latency-sensitive job at other times:

- A running batch job that holds no write lock gives it up at its next checkpoint.
- A running submitted job that holds a write lock gives it up at the first checkpoint after it has released the lock, or at a forced yield.
- A running [single action](loop.md#context-and-scope), a workflow stage with no loop (such as a long calculation), gives it up at its end.

While latency-sensitive jobs keep every worker slot that serves a batch job's queue busy, that batch job waits ([ITER-0001](../decisions/ITER-0001-procrastinate-as-the-job-queue-system.md#consequences)).

### Workers and queues

Each worker service names its number of worker slots in its [settings](../setup.md#settings-and-limits).
In the first release one worker serves every queue, and worker services with queues of their own come with the milestone `later`.

- A small setup runs one worker that serves every queue.
- Every worker defers the ticks of every periodic task, whichever queues it serves, and Procrastinate's database defers each tick once.
  Procrastinate 3.12.0's [`worker.py`](https://github.com/procrastinate-org/procrastinate/blob/3.12.0/procrastinate/worker.py) shows that the part of a worker that defers periodic tasks does not look at the worker's queues (checked 2026-12-10).

#### Further worker services

> **Not built yet.**
> **Milestone:** `later`

Each worker service names the queues it serves in its settings.

- A bigger setup runs further worker services, each with its own queues and worker slots.
  The system queue is the strongest candidate for a worker that serves nothing else, because ticks and wake-ups then never wait behind Procrastinate jobs.
  A worker for the latency-sensitive queue alone keeps a latency-sensitive job from waiting behind batch work.
  A queue that a job definition names gets a worker service of its own, or joins one that serves other queues.
- The batch permits follow the worker slots that serve the queues of batch jobs, less the slots that other Procrastinate jobs there use while they run ([fairness.md](fairness.md#permits)).
  The end of any Procrastinate job on those slots runs the dispatcher, so a freed slot is given out at once ([the dispatcher](fairness.md#the-dispatcher)).

## Settings and limits

- **The served queues**, the queues that the setup's worker services serve together: checked at startup, in [Queues and priority values](#queues-and-priority-values).

### Further settings

> **Not built yet.**
> **Milestone:** `later`

- **The `priority` value of each sort of Procrastinate job**, a setting with the defaults in the tables: read by [Queues and priority values](#queues-and-priority-values).

## Decisions

- [ITER-0001 — Procrastinate as the job queue system](../decisions/ITER-0001-procrastinate-as-the-job-queue-system.md)

## See also

- [fairness.md](fairness.md#permits) — the permits that a Procrastinate job needs before it reaches its queue.
- [Setting the package up](../setup.md#settings-and-limits) — the settings of a worker, its queues and its worker slots.
