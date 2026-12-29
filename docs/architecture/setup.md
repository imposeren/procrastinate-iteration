---
title: Setting the package up
summary: What a project passes to the package, how its processes start and end with it, and how the two share the database.
layer: architecture
status: specified
milestone: first-release
priority: must
components: [jobs, storage]
tags: [background-jobs, configuration, database]
related:
  - behavior/jobs.md
  - architecture/migrations.md
  - architecture/usage-guard.md
  - architecture/jobs/index.md
  - architecture/jobs/interfaces.md
  - architecture/jobs/observability.md
  - architecture/jobs/queues-and-priorities.md
  - architecture/decisions/ITER-0001-procrastinate-as-the-job-queue-system.md
  - architecture/decisions/ITER-0002-sqlalchemy-and-alembic.md
  - guides/apply-the-migrations-with-alembic.md
  - guides/apply-the-migrations-without-alembic.md
---

# Setting the package up

Each process of a project that submits or runs jobs builds one [job scheduler](jobs/index.md) at its start.
It passes in its database engine, its usage guard and its settings, and enters the job scheduler as it enters its engine.
From then on, the package opens its own transactions on the project's engine, and joins the project's transaction where the project hands over a session.
A project that uses neither SQLAlchemy nor Alembic in its own code can use the package too.

## Context and scope

The package owns the job scheduler, everything that touches Procrastinate, and the transactions that it starts.
The project owns its processes, its engine, its logging configuration and the values of the settings.

**Relies on:** a PostgreSQL database in which the schemas of Procrastinate and of the package are applied ([migrations](migrations.md)).

**Leaves to other docs:**

- The operations that a project calls, and what a job definition supplies: [interfaces.md](jobs/interfaces.md).
- What the usage guard is asked: [the usage guard's interface](usage-guard.md).
- What the package logs: [observability.md](jobs/observability.md#logs).

## Solution strategy

- **The project's engine carries the package's transactions.**
  The package needs no second pool of connections in a project that has an engine, and a project's writes can join a job's transaction ([ITER-0002](decisions/ITER-0002-sqlalchemy-and-alembic.md)).
- **Everything is passed in.**
  The package reads no environment variable and configures no logging, so it adds nothing to a project's configuration that the project did not name itself.
- **The project never imports Procrastinate.**
  The package builds Procrastinate's app and its connector, registers its tasks and runs its worker.

## Building blocks

### What a project passes in

- **Its SQLAlchemy async engine,** not in autocommit mode.
  A project without SQLAlchemy makes an engine from its database address, for the package alone.
- **The database address,** for Procrastinate's own connections in a worker.
  A process that only submits can leave it out, and the worker run raises an error without it.
- **The usage guard,** an object that implements [its interface](usage-guard.md).
- **The publishing hook,** optional ([progress](jobs/observability.md#progress)).
  Without one, nothing is published.
- **The settings object** ([Settings and limits](#settings-and-limits)).

### The registry of job definitions

Each [job definition](jobs/index.md#terms) registers itself with the job scheduler before the first submit or run.
A process that only submits needs the job definitions as much as a worker does, since a submit reads their target, their overlap rule and their usage items.

## Runtime

### The start and the end of a process

1. The process makes its engine and builds the job scheduler.
2. It imports the modules of its job definitions, which register them.
3. It enters the job scheduler, an async context manager.
   Entering makes the [startup check of the queues](jobs/queues-and-priorities.md#queues-and-priority-values).
   It checks nothing about the database, so a process that only submits or reads can start while its database is away.
4. On its way out, it leaves the job scheduler before it closes the engine, so no [dispatch](jobs/fairness.md#the-dispatcher) runs on a closed engine.

A dispatch that follows a caller's commit is a task that the job scheduler keeps.
Leaving the job scheduler waits for these tasks for at most 5 seconds, a fixed value, and then cancels what is left.
The [recovery task](jobs/recovery.md#the-recovery-task) makes up for a cancelled dispatch.

### A worker

A worker process enters the job scheduler in the same way and then calls the package's worker run, which serves the queues of its settings until the process is told to stop ([a worker that is told to stop](jobs/stopping-and-cancellation.md#a-worker-that-is-told-to-stop)).

**Before it takes a Procrastinate job,** the worker run checks that the database can be reached, and that the tables and columns which the package and Procrastinate need are there, whichever way they were applied.
A failed check makes it raise ([a database that cannot be used](#a-database-that-cannot-be-used)).

**When a worker ends by itself,** the worker run raises an error of the package.
Procrastinate 3.12.0 stops its worker when one of the worker's own tasks fails, such as a heartbeat that does not reach the database, and its run then returns as after a normal stop.
The worker run therefore treats every end without a stop signal as a failure, so whatever started the process sees it and can start it again.
Job iterations that still run get the graceful timeout, and the [recovery task](jobs/recovery.md#the-recovery-task) puts back a submitted job that was aborted at its end.

### A database that cannot be used

- **The worker run** raises errors of the package when [its check at the start](#a-worker) fails: one for a database that cannot be reached, and one for a database that is not migrated.
- **Any other call,** such as a submit or a read, raises the database's own error, as the project's own queries do.

What the process then does, such as waiting or ending, is the project's to decide.

## Concurrency and failure

### Sessions and transactions

The package reads and writes its tables, and queues Procrastinate jobs, on SQLAlchemy sessions (`AsyncSession`).

- **Transactions that the package starts** run on sessions that it opens on the project's engine.
  These are a submit without the caller's session, a checkpoint, an ending, a yield, a dispatch, a wake-up, a rescue and every repair of the recovery task.
- **Transactions that the project starts** take in what the project calls with its session handed over ([the forms of `submit`](jobs/interfaces.md#the-forms-of-submit)).
  The package never commits that session.
- **Code of the project that runs inside a transaction gets the session of that transaction.**
  This code is the [commit step](jobs/loop.md#the-commit-step), the publishing hook, and the code of a job definition that reads at a submit.
  What it writes on the session commits with the job.
- **Code that gets a session never commits it, rolls it back or closes it.**
  It may open a savepoint.
  In a transaction that the package starts, an error that this code raises rolls the transaction back.
  In a project's transaction, the error reaches the caller.
- **The isolation level is READ COMMITTED.**
  The package's own transactions use it, whatever the engine is set to.
  A `submit` with a caller's session of another level raises an error.
  At REPEATABLE READ, a transaction that has already read does not see what committed while it waited for [the lock on the target](jobs/submit.md#one-transaction), so two submits on one target would both be accepted.
- **Times come from `clock_timestamp()`,** and not from `now()`, which stands still inside a transaction.
- **A Procrastinate job is queued on the connection of the same session,** so it commits with the rows that name it.

Procrastinate's own calls in a worker, such as finding a stalled job, run on Procrastinate's pool and in transactions of their own.

### The dispatch after a caller's commit

After the commit of a caller's transaction in which a submit was accepted, the package runs the dispatcher in a session of its own.
It learns of the commit from the session's commit event, and the end of a savepoint does not count.
The caller's commit does not wait for the dispatch.
A dispatch that fails is logged, and the next run of the recovery task makes up for it.

A session that joins an outer transaction of its connection, as test fixtures often do, reports a commit although nothing is committed.
The dispatch then finds nothing.
What such a test does instead is in [the test runner](jobs/testing.md#the-test-runner).

### The usage guard's calls

What a usage guard records has to outlast a rollback of a job's transaction, so its calls get no session.
The package calls `check`, `reserve` and `settle` only while it holds no open transaction for the same work.
Otherwise each call could need a second connection of the pool while the first one waits, and enough dispatches at once would block each other until the pool's timeout.
`estimate` is the exception, since it runs in the transaction of the submit.

### Database connections

These are the connections that the package opens beside the project's own:

- **One connection of the engine's pool per transaction of the package,** for the time of that transaction.
  That is at most one per running Procrastinate job, plus one per dispatch after a submit.
- **Procrastinate's pool, in a worker only,** for fetching jobs, for its heartbeat and for its listener.
- **None beyond the engine's in a process that only submits.**

What the project's usage guard opens for itself never comes on top of a connection that the same work holds, except in `estimate` ([The usage guard's calls](#the-usage-guards-calls)).

## Settings and limits

The settings object has a default for each value.
Values are whole seconds or counts, unless the line says otherwise.
The names are those of the settings object, and a project that sets them from its environment picks its own variable names.
A setting that is read only by a section due in the milestone `later` is named in that section, and is not in this list.

- **`job_iteration_timeout_seconds`**, 30: the longest job iteration time ([a job iteration](jobs/loop.md#a-job-iteration)).
- **`job_single_run_timeout_seconds`**, 120: the longest single run time, for a tick.
- **`job_checkpoint_iterations`**, 10, and **`job_checkpoint_seconds`**, 5: the checkpoint interval ([checkpoints](jobs/loop.md#checkpoints-and-the-slice)).
- **`job_retry_first_delay_seconds`**, 2, **`job_retry_delay_growth`**, 2, **`job_retry_max_delay_seconds`**, 60, and **`job_retry_max_jitter_seconds`**, 1: the retry after a temporary error, of which the jitter also holds after a rate-limited one ([one retry mechanism](jobs/retries-and-limits.md#one-retry-mechanism)).
- **`job_max_temporary_errors`**, 5, **`job_max_runs_without_progress`**, 5, and **`job_max_rescues`**, 3: the limits that end a submitted job ([limits](jobs/retries-and-limits.md#limits-on-a-submitted-job)).
- **`latency_sensitive_job_max_wait_seconds`**, 600: the waiting time limit of latency-sensitive jobs ([waiting too long](jobs/fairness.md#latency-sensitive-work-that-waits-too-long)).
  It counts from the submit and also ends a job that a rescue made pending.
  So it stays above the running time limit of a latency-sensitive job plus one rescue, which comes about 95 seconds after a worker is killed.
- **`recovery_schedule`**, `* * * * *`, a cron expression, **`recovery_max_delay_seconds`**, 5, **`recovery_batch_size`**, 100, and **`recovery_max_rows_per_run`**, 1000: [the recovery task](jobs/recovery.md#the-recovery-task).
- **`worker_shutdown_timeout_seconds`**, 40: Procrastinate's `shutdown_graceful_timeout`.
  The process or container of the worker gets a longer time to stop than this.
- **`served_queues`**, `batch`, `latency-sensitive` and `system`: the queues that all workers together serve ([workers and queues](jobs/queues-and-priorities.md#workers-and-queues)).
- **`worker_slots`**, 4: a worker's number of worker slots, Procrastinate's `concurrency`.
  It is below the size of the engine's pool ([allowed values](#allowed-values)).
  With one slot, a tick of the recovery task or one tenant's job holds up everybody else's.
- **`worker_poll_interval_seconds`**, 1: Procrastinate's `fetch_job_polling_interval`.
  A Procrastinate job that is due at a later time, such as a retry or a wake-up, starts only at the next poll, so the interval stays below the first retry delay.

The running time limit is a value of each job definition.
Procrastinate's heartbeat keeps its defaults ([recovery.md](jobs/recovery.md)).

### Allowed values

A wrong value is refused at the start of a process, with an error that names the setting, and never later in a running worker.

**When the settings object is made,** it checks these:

- Every number is a whole number.
- `job_iteration_timeout_seconds`, `job_single_run_timeout_seconds`, `worker_shutdown_timeout_seconds` and `latency_sensitive_job_max_wait_seconds` are at least 1.
  So are both values of the checkpoint interval, the limits that end a submitted job, `job_retry_delay_growth`, `recovery_batch_size`, `recovery_max_rows_per_run`, `worker_slots` and `worker_poll_interval_seconds`.
- `job_retry_first_delay_seconds`, `job_retry_max_delay_seconds`, `job_retry_max_jitter_seconds` and `recovery_max_delay_seconds` are at least 0.
- `job_retry_first_delay_seconds` is at most `job_retry_max_delay_seconds`, and `recovery_batch_size` is at most `recovery_max_rows_per_run`.
- `job_iteration_timeout_seconds` is below `job_single_run_timeout_seconds` and below `worker_shutdown_timeout_seconds`.
- `served_queues` holds `system`.
- `recovery_schedule` is a cron expression of five fields that has a next time.
  An expression such as `0 0 31 2 *` is well formed and has none.

**When a job definition is registered,** its running time limit is at least 1 second.
That limit plus 95 seconds, the time of one rescue with the default settings, is below `latency_sensitive_job_max_wait_seconds`.

**When the worker run starts,** `worker_slots` is below the size of the engine's pool.
A pool without a fixed size, such as SQLAlchemy's `NullPool`, is not checked.

## Fixed in place and seams

- **The package imports nothing from a project,** and a project reaches it only through its interface ([the boundary](jobs/index.md#the-boundary-of-the-job-scheduler)).
- **SQLAlchemy sessions are the one way to join a transaction.**
  A form for another kind of connection can be added beside them, since it can wrap that connection in a session.

## Ways not taken

- **An engine that the package makes itself** from the database address: simpler for a project without SQLAlchemy, and a second pool of connections in every project that has an engine.
- **A dispatch left to the recovery task:** no listener on the caller's session, and a submitted job could wait up to a minute for its start.
- **A context manager of the package that opens the caller's transaction:** the dispatch needs no commit event, but the project's transactions are then the package's to open.

## Decisions

- [ITER-0001 — Procrastinate as the job queue system](decisions/ITER-0001-procrastinate-as-the-job-queue-system.md)
- [ITER-0002 — SQLAlchemy in async mode on Psycopg 3, with Alembic revisions](decisions/ITER-0002-sqlalchemy-and-alembic.md)

## References

- SQLAlchemy 2.1.10's commit event, savepoints, joined transactions and a second connection inside a transaction: run on 2026-12-29 with Psycopg 3.3.9 on PostgreSQL 18.
- READ COMMITTED for the package's own sessions on a project's engine, two submits at REPEATABLE READ, and a pool's size: run with SQLAlchemy 2.1.10 on PostgreSQL 18 on 2026-12-29.
- Procrastinate 3.12.0's worker after a failed heartbeat and with a wrong cron expression, for both of which its run returns without an error: run on 2026-12-29.
- Procrastinate 3.12.0's queueing on a session's connection, its poll of due jobs and its pool: run on 2026-12-28 on PostgreSQL 18.

## See also

- [How jobs run](../behavior/jobs.md) — what a project gets, in plain words.
- [Migrations](migrations.md) — how the package's tables reach the project's database.
- [Testing job definitions](jobs/testing.md) — the settings and helpers for tests.
