---
title: Setting the package up
summary: What a host app passes to the package, how its processes start and end with it, and how the two share the database.
layer: architecture
status: implemented
milestone: first-release
priority: must
components: [jobs, storage]
tags: [background-jobs, configuration, database]
code:
  - procrastinate_iteration.scheduler
  - procrastinate_iteration.settings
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

Each process of a [host app](glossary.md) that submits or runs jobs builds one [job scheduler](jobs/index.md) at its start.
It passes in its database engine, its usage guard and its settings, and enters the job scheduler as it enters its engine.
From then on, the package opens its own transactions on the host app's engine, and joins the host app's transaction where the host app hands over a session.
A host app that uses neither SQLAlchemy nor Alembic in its own code can use the package too.

## Context and scope

The package owns the job scheduler, its own Procrastinate app and tasks, and the transactions that it starts.
The host app owns its processes, its engine, its logging configuration and the values of the settings.

**Relies on:** a PostgreSQL database in which the schemas of Procrastinate and of the package are applied ([migrations](migrations.md)).

**Leaves to other docs:**

- The operations that a host app calls, and what a job definition supplies: [interfaces.md](jobs/interfaces.md).
- What the usage guard is asked: [the usage guard's interface](usage-guard.md).
- What the package logs: [observability.md](jobs/observability.md#logs).

## Solution strategy

- **The host app's engine carries the package's transactions.**
  The package needs no second pool of connections in a host app that has an engine, and a host app's writes can join a job's transaction ([ITER-0002](decisions/ITER-0002-sqlalchemy-and-alembic.md)).
- **Everything is passed in.**
  The package reads no environment variable and configures no logging, so it adds nothing to a host app's configuration that the host app did not name itself.
- **The package sets up its own Procrastinate app.**
  It builds the app and its connector, registers its tasks and runs its worker, so a host app needs nothing of Procrastinate for its submitted jobs.
  A host app may also [use Procrastinate directly](#using-procrastinate-directly) for other jobs.

## Building blocks

### What a host app passes in

- **Its SQLAlchemy async engine,** not in autocommit mode.
  A host app without SQLAlchemy makes an engine from its database address, for the package alone.
- **The database address,** for Procrastinate's own connections in a worker.
  It is a `libpq` URI or connection string, as Psycopg takes it, and not SQLAlchemy's form with `+psycopg`.
  A process that only submits can leave it out, and the worker run raises an error without it, or with one that it cannot read.
  The address may hold a password, so no error message, log line or `repr` of the package holds it.
  A driver's message that may repeat the address is not passed on.
  The errors of the host app's own engine are another matter: they are logged as they are, and their text can name the host, the port and the user, but not the password.
- **The usage guard,** an object that implements [its interface](usage-guard.md).
- **The publishing hook,** optional ([progress](jobs/observability.md#progress)).
  Without one, nothing is published.
- **The settings object** ([Settings and limits](#settings-and-limits)).

### The registry of job definitions

The host app registers an instance of each [job definition](jobs/index.md#terms) with the job scheduler, at the import of a module or in a function, and before the process enters the job scheduler.
The instance holds what the job definition needs of the host app, such as the client of an external service, and one instance serves every submitted job of the process.
A process that only submits needs the job definitions as much as a worker does, since a submit reads their target, their overlap rule and their usage items.

## Runtime

### The start and the end of a process

1. The process makes its engine and builds the job scheduler.
2. It registers [its job definitions](#the-registry-of-job-definitions).
3. It enters the job scheduler, an async context manager.
   Entering makes the [startup check of the queues](jobs/queues-and-priorities.md#queues-and-priority-values).
   It checks nothing about the database, so a process that only submits or reads can start while its database is away.
4. On its way out, it leaves the job scheduler before it closes the engine, so no [dispatch](jobs/fairness.md#the-dispatcher) runs on a closed engine.

A call in the wrong phase raises an error of the package:

- Registering a job definition once the job scheduler was entered, since the startup check of the queues would miss it.
- A submit or a worker run before the job scheduler is entered, or after it was left.

A read works in every phase, since it only reads on the caller's session.

A dispatch that follows a caller's commit is a task that the job scheduler keeps.
Leaving the job scheduler waits for these tasks for at most 5 seconds, a fixed value, and then cancels what is left.
It gives the cancelled ones up to one more second to return their connections, before the host app closes the engine.
The [recovery task](jobs/recovery.md#the-recovery-task) makes up for a cancelled dispatch.

### A worker

A worker process enters the job scheduler in the same way and then calls the package's worker run, which serves the queues of its settings until the process is told to stop ([a worker that is told to stop](jobs/stopping-and-cancellation.md#a-worker-that-is-told-to-stop)).

**Before it takes a Procrastinate job,** the worker run checks that the database can be reached, and that the tables and columns which the package and Procrastinate need, and the functions that Procrastinate calls, are there, whichever way they were applied.
It makes this check once, for at most 5 seconds, a fixed value.
A failed check makes it raise ([a database that cannot be used](#a-database-that-cannot-be-used)).

**When a worker ends by itself,** the worker run raises an error of the package.
Procrastinate 3.12.0 stops its worker when one of the worker's own tasks fails, such as a heartbeat that does not reach the database, and its run then returns as after a normal stop.
The worker run therefore treats every end without a stop signal as a failure, so whatever started the process sees it and can start it again.
An error that the worker raised is attached as the cause.
When its text could show the database address, no cause is attached, and a line of the log gives only the names of its classes.
An error of one of the worker's own tasks has no cause attached, since Procrastinate itself logs it.
The loops yield as at a stop, and job iterations that still run get the graceful timeout, and the [recovery task](jobs/recovery.md#the-recovery-task) puts back a submitted job that was aborted at its end.

### A database that cannot be used

- **The worker run** raises errors of the package when [its check at the start](#a-worker) fails: one for a database that cannot be reached or that refused the check, such as for a missing permission, and one for a database that is not migrated.
  The first carries the class name of the database's error, which tells the two cases apart.
  The second says whose schema lacks something, Procrastinate's or the package's.
- **Any other call,** such as a submit or a read, raises the database's own error, as the host app's own queries do.

What the process then does, such as waiting or ending, is the host app's to decide.
If a host app waits, it calls the worker run again after a pause, on the same entered job scheduler, after either error of the check.
Between two such calls, a stop signal is the host app's to handle.

## Concurrency and failure

### Sessions and transactions

The package reads and writes its tables, and queues Procrastinate jobs, on SQLAlchemy sessions (`AsyncSession`).

- **Transactions that the package starts** run on sessions that it opens on the host app's engine.
  These are a submit without the caller's session, a checkpoint, an ending, a yield, a dispatch, a wake-up, a rescue and every repair of the recovery task.
- **Transactions that the host app starts** take in what the host app calls with its session handed over ([the forms of `submit`](jobs/interfaces.md#the-forms-of-submit)).
  The package never commits that session.
- **Code of the host app that runs inside a transaction gets the session of that transaction.**
  This code is the [commit step](jobs/loop.md#the-commit-step), the publishing hook, and the code of a job definition that reads at a submit.
  What it writes on the session commits with the job.
- **Code that gets a session never commits it, rolls it back or closes it.**
  This code may open a savepoint.
  The package raises an error when the commit step or the publishing hook has ended the session's transaction.
  The package also raises an error when one of the two has caught an error of the database and gone on, since PostgreSQL then commits nothing of the transaction.
  In a transaction that the package starts, an error that this code raises rolls the transaction back.
  In a host app's transaction, the error reaches the caller.
- **The isolation level is READ COMMITTED.**
  The package's own transactions use it, whatever the engine is set to.
  A `submit` with a caller's session of another level, or in autocommit mode, raises an error.
  At REPEATABLE READ, a transaction that has already read does not see what committed while it waited for [the lock on the target](jobs/submit.md#one-transaction), so two submits on one target would both be accepted.
- **Times come from `clock_timestamp()`,** and not from `now()`, which stands still inside a transaction.
- **A Procrastinate job is queued on the connection of the same session,** so it commits with the rows that name it.

Procrastinate's own calls in a worker, such as finding a stalled job, run on Procrastinate's pool and in transactions of their own.

### The dispatch after a caller's commit

After the commit of a caller's transaction in which a submit was accepted, the package runs the dispatcher in a session of its own.
It learns of the commit from the session's commit event, and the end of a savepoint does not count.
The caller's commit does not wait for the dispatch.
One task per commit dispatches the tenants of the transaction in turn.
A dispatch that fails is logged, and the next run of the recovery task makes up for it.
An error with one tenant does not keep the next from its dispatch.

A session that joins an outer transaction of its connection, as test fixtures often do, reports a commit although nothing is committed.
The dispatch then finds nothing.
What such a test does instead is in [the test runner](jobs/testing.md#the-test-runner).

### The usage guard's calls

What a usage guard records has to outlast a rollback of a job's transaction, so its calls get no session.
The package calls `check`, `reserve`, `settle` and `report` only while it holds no open transaction for the same work.
Otherwise each call could need a second connection of the pool while the first one waits, and enough dispatches at once would block each other until the pool's timeout.
`estimate` is the exception, since it runs in the transaction of the submit.

### Database connections

These are the connections that the package opens beside the host app's own:

- **One connection of the engine's pool per transaction of the package,** for the time of that transaction.
  That is at most one per running Procrastinate job, plus one for the dispatches after each commit of a submit.
- **Procrastinate's pool, in a worker only,** for fetching jobs, for its heartbeat and for its listener.
- **None beyond the engine's in a process that only submits.**

What the host app's usage guard opens for itself never comes on top of a connection that the same work holds, except in `estimate` ([The usage guard's calls](#the-usage-guards-calls)).

## Settings and limits

The settings object has a default for each value.
Values are whole seconds or counts, unless the line says otherwise.
The names are those of the settings object, and a host app that sets them from its environment picks its own variable names.
A setting that is read only by a section due in the milestone `later` is named in that section, and is not in this list.

- **`job_iteration_timeout_seconds`**, 30: the longest job iteration time ([a job iteration](jobs/loop.md#a-job-iteration)).
  It also sets the timeouts of a [commit step](jobs/loop.md#the-commit-step) and of a call of the [publishing hook](jobs/observability.md#progress).
- **`job_single_run_timeout_seconds`**, 120: the longest single run time, for a tick.
- **`job_checkpoint_iterations`**, 10, and **`job_checkpoint_seconds`**, 5: the checkpoint interval ([checkpoints](jobs/loop.md#checkpoints-and-the-slice)).
- **`job_retry_first_delay_seconds`**, 2, **`job_retry_delay_growth`**, 2, **`job_retry_max_delay_seconds`**, 60, and **`job_retry_max_jitter_seconds`**, 1: the retry after a temporary error, of which the jitter also holds after a rate-limited one ([one retry mechanism](jobs/retries-and-limits.md#one-retry-mechanism)).
- **`job_max_temporary_errors`**, 5, **`job_max_runs_without_progress`**, 5, and **`job_max_rescues`**, 3: the limits that end a submitted job ([limits](jobs/retries-and-limits.md#limits-on-a-submitted-job)).
- **`latency_sensitive_job_max_wait_seconds`**, 600: the waiting time limit of latency-sensitive jobs ([waiting too long](jobs/fairness.md#latency-sensitive-work-that-waits-too-long)).
  It counts from the submit and also ends a job that a rescue made pending.
  So it stays above the running time limit of a latency-sensitive job plus one rescue, which comes about 95 seconds after a worker is killed.
- **`lock_wait_timeout_seconds`**, 1: the longest wait of a statement of the package for a lock of the database, in the transactions of [the dispatcher](jobs/fairness.md#the-dispatcher) and of [the recovery task](jobs/recovery.md#the-recovery-task).
  A statement that waits longer fails, and the next run of the recovery task makes up for its work.
- **`usage_guard_timeout_seconds`**, 5: the longest time of one call of the usage guard ([errors of a usage guard](usage-guard.md#errors-of-a-usage-guard)).
- **`recovery_publishing_hook_timeout_seconds`**, 5: the longest time of one call of the [publishing hook](jobs/observability.md#progress) in the recovery task.
  Where `job_iteration_timeout_seconds` is shorter, that limit holds.
- **`recovery_schedule`**, `* * * * *`, a cron expression, **`recovery_max_delay_seconds`**, 5, **`recovery_batch_size`**, 100, and **`recovery_max_rows_per_run`**, 1000: [the recovery task](jobs/recovery.md#the-recovery-task).
- **`worker_shutdown_timeout_seconds`**, 40: Procrastinate's `shutdown_graceful_timeout`.
  The process or container of the worker gets a longer time to stop than this.
- **`served_queues`**, `procrastinate_iteration.batch`, `procrastinate_iteration.latency` and `procrastinate_iteration.system`: the queues that all workers together serve ([workers and queues](jobs/queues-and-priorities.md#workers-and-queues)).
- **`worker_slots`**, 4: a worker's number of worker slots, Procrastinate's `concurrency`.
  It is below the size of the engine's pool ([allowed values](#allowed-values)).
  With one slot, a tick of the recovery task or one tenant's job holds up everybody else's.
- **`worker_poll_interval_seconds`**, 1: Procrastinate's `fetch_job_polling_interval`.
  A Procrastinate job that is due at a later time, such as a retry or a wake-up, starts only at the next poll, so the interval stays below the first retry delay.

The running time limit is a value of each job definition.
Procrastinate's heartbeat keeps its defaults ([recovery.md](jobs/recovery.md)).

### Allowed values

A wrong value is refused at the start of a process, with an error that names the setting, and never later in a running worker.
The error does not show the value.

**When the settings object is made,** it checks these:

- Every number is a whole number.
- `job_iteration_timeout_seconds`, `job_single_run_timeout_seconds`, `worker_shutdown_timeout_seconds` and `latency_sensitive_job_max_wait_seconds` are at least 1.
  So are both values of the checkpoint interval, the limits that end a submitted job, `job_retry_delay_growth`, `recovery_batch_size`, `recovery_max_rows_per_run`, `worker_slots` and `worker_poll_interval_seconds`.
- `lock_wait_timeout_seconds`, `usage_guard_timeout_seconds` and `recovery_publishing_hook_timeout_seconds` are at least 1.
  For the first, 0 would mean no limit in PostgreSQL.
- `job_retry_first_delay_seconds`, `job_retry_max_delay_seconds`, `job_retry_max_jitter_seconds` and `recovery_max_delay_seconds` are at least 0.
- `job_retry_first_delay_seconds` is at most `job_retry_max_delay_seconds`, and `recovery_batch_size` is at most `recovery_max_rows_per_run`.
- `job_iteration_timeout_seconds` is below `job_single_run_timeout_seconds` and below `worker_shutdown_timeout_seconds`.
- `served_queues` holds `procrastinate_iteration.system`.
- `recovery_schedule` is a cron expression of five fields that has a next time.
  An expression such as `0 0 31 2 *` is well formed and has none.

**When a job definition is registered,** its running time limit is at least 1 second.
That limit plus 95 seconds, the time of one rescue with the default settings, is below `latency_sensitive_job_max_wait_seconds`.

**When the worker run starts,** `worker_slots` is below the size of the engine's pool.
A pool without a fixed size, such as SQLAlchemy's `NullPool`, is not checked.

## Fixed in place and seams

- **The package imports nothing from a host app,** and a host app reaches it only through its interface ([the boundary](jobs/index.md#the-boundary-of-the-job-scheduler)).
- **SQLAlchemy sessions are the one way to join a transaction.**
  A form for another kind of connection can be added beside them, since it can wrap that connection in a session.

### Using Procrastinate directly

A host app may use Procrastinate directly next to the package, for jobs that are no submitted jobs.
Both then work in the same database, on the same tables of Procrastinate.

- **An app and a worker process of its own.**
  The host app makes its own Procrastinate `App`, registers its tasks there, and runs a worker of that app in a process of its own.
- **Named queues that are not the package's.**
  The host app names a queue for each of its tasks and passes these queues to its worker, since a worker without named queues takes the jobs of every queue.
  None of them is one of the [served queues](jobs/queues-and-priorities.md#queues-and-priority-values).
  Two workers that share a queue mark each other's jobs as failed, since each lacks the other's tasks.
- **Its own stalled jobs only.**
  A recipe that retries stalled jobs, such as the one on Procrastinate's [page on stalled jobs](https://github.com/procrastinate-org/procrastinate/blob/3.12.0/docs/howto/production/retry_stalled_jobs.md), filters them by the names of the host app's own tasks.
  The package [rescues its own](jobs/recovery.md#stalled-procrastinate-jobs).
- **A version within the package's range.**
  Both use the one Procrastinate that is installed, so the host app's version stays within [the range that the package admits](decisions/ITER-0001-procrastinate-as-the-job-queue-system.md#consequences).

## Ways not taken

- **An engine that the package makes itself** from the database address: simpler for a host app without SQLAlchemy, and a second pool of connections in every host app that has an engine.
- **A dispatch left to the recovery task:** no listener on the caller's session, and a submitted job could wait up to a minute for its start.
- **A context manager of the package that opens the caller's transaction:** the dispatch needs no commit event, but the host app's transactions are then the package's to open.

## Decisions

- [ITER-0001 — Procrastinate as the job queue system](decisions/ITER-0001-procrastinate-as-the-job-queue-system.md)
- [ITER-0002 — SQLAlchemy in async mode on Psycopg 3, with Alembic revisions](decisions/ITER-0002-sqlalchemy-and-alembic.md)
- [ITER-0006 — croniter to check the recovery schedule](decisions/ITER-0006-croniter-for-the-recovery-schedule.md)

## References

- SQLAlchemy 2.1.10's commit event, savepoints, joined transactions and a second connection inside a transaction: run on 2026-12-29 with Psycopg 3.3.9 on PostgreSQL 18.
- READ COMMITTED for the package's own sessions on a host app's engine, two submits at REPEATABLE READ, and a pool's size: run with SQLAlchemy 2.1.10 on PostgreSQL 18 on 2026-12-29.
- Procrastinate 3.12.0's worker after a failed heartbeat and with a wrong cron expression, for both of which its run returns without an error: run on 2026-12-29.
- Procrastinate 3.12.0's [`worker.py`](https://github.com/procrastinate-org/procrastinate/blob/3.12.0/procrastinate/worker.py), read on 2026-12-30: a job whose task the worker's app lacks fails, and a worker without named queues takes the jobs of every queue.
- Procrastinate 3.12.0's queueing on a session's connection, its poll of due jobs and its pool: run on 2026-12-28 on PostgreSQL 18.

## See also

- [How jobs run](../behavior/jobs.md) — what a host app gets, in plain words.
- [Migrations](migrations.md) — how the package's tables reach the host app's database.
- [Testing job definitions](jobs/testing.md) — the settings and helpers for tests.
