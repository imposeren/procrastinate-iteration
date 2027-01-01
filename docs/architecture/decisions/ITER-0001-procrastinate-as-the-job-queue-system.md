---
title: "ITER-0001: Procrastinate as the job queue system"
summary: The package runs its jobs on Procrastinate, a job queue in the host app's own PostgreSQL database.
layer: architecture
status: implemented
date: 2026-12-29
components: [jobs, storage]
tags: [adr, background-jobs, postgresql, python]
related:
  - architecture/jobs/index.md
  - architecture/jobs/queues-and-priorities.md
  - architecture/migrations.md
  - architecture/decisions/ITER-0002-sqlalchemy-and-alembic.md
---

# ITER-0001: Procrastinate as the job queue system

## Context

The package runs long jobs in small steps that save their progress ([how jobs run](../../behavior/jobs.md)).
Under its own rules it needs a job queue system, which keeps the work that is ready, hands it to workers and wakes them.
That system has to meet these needs:

- **Async Python.**
  A job calls the same async code as the rest of a host app, without a second, synchronous copy of it.
- **One transaction with the host app's data.**
  Queueing a piece of work commits together with the job's record and with the host app's own changes, or not at all.
- **No further service.**
  A host app that has a PostgreSQL database runs no store or broker beside it.
- **Priorities and periodic jobs.**
  Work that a person waits for goes ahead of other work, and the package's own upkeep starts at set times.
- **A maintained, stable project.**
  The queue's tables lie in the host app's database, so its interface and its schema must not change often.

## Options considered

The versions and release dates are from PyPI, and the other facts from each project's repository and docs, all checked 2026-12-08.

1. **[Procrastinate](https://github.com/procrastinate-org/procrastinate)**, version [3.12.0](https://pypi.org/project/procrastinate/3.12.0/) of 2026-11-19.
   A job queue that lives in PostgreSQL, with async tasks and an async worker.
   It has per-job [priorities](https://github.com/procrastinate-org/procrastinate/blob/3.12.0/docs/howto/advanced/priorities.md), [locks](https://github.com/procrastinate-org/procrastinate/blob/3.12.0/docs/howto/advanced/locks.md), [retries](https://github.com/procrastinate-org/procrastinate/blob/3.12.0/docs/howto/advanced/retry.md) and [periodic jobs](https://github.com/procrastinate-org/procrastinate/blob/3.12.0/docs/howto/advanced/cron.md) that the workers start.
   It has no chains or groups of jobs, no progress field and no turns between tenants, so those are the package's own work.
   It needs the Psycopg 3 driver, and its schema changes with its releases.
2. **[PgQueuer](https://github.com/janbjorge/pgqueuer)**, version [2.3.1](https://pypi.org/project/pgqueuer/2.3.1/) of 2026-12-04. The close second.
   Also a queue in PostgreSQL, and it works with the `asyncpg` driver.
   It is younger and changes fast, with four releases in the 17 days before the check, which goes against the need for a stable project.
3. **[SAQ](https://github.com/tobymao/saq)**, version [0.26.5](https://pypi.org/project/saq/0.26.5/) of 2026-10-29.
   Async, with a progress field built into each job.
   It has a single main maintainer, which goes against the need for a maintained project.
4. **[Taskiq](https://github.com/taskiq-python/taskiq)**, version [0.13.0](https://pypi.org/project/taskiq/0.13.0/) of 2026-09-26.
   Async, with brokers for several stores.
   Periodic jobs need a separate process, Taskiq's Redis brokers have no priorities, and those brokers are a further service.
5. **[Celery](https://github.com/celery/celery)**, version [5.7.0](https://pypi.org/project/celery/5.7.0/) of 2026-11-05.
   The best-known Python job system.
   Its workers are synchronous, periodic jobs need a separate process, and it needs a broker.

Ruled out early:

- **[`arq`](https://github.com/python-arq/arq)** is in maintenance-only mode, as its README says.
- **[Dramatiq](https://github.com/Bogdanp/dramatiq)** offers nothing here that the options above lack.
- **Temporal** and **Hatchet** each bring a server and storage of their own.

## Decision

Option 1: Procrastinate on the host app's PostgreSQL.

- **It meets every need above.**
  Work is queued in the transaction that writes the job's record, and no service joins the database.
- **It is the steadier of the two PostgreSQL queues.**
  The need for a stable project decides between it and PgQueuer.

A host app reaches the package's jobs through the package alone.
It may also [use Procrastinate directly](../setup.md#using-procrastinate-directly) for jobs of its own.
The package has no layer for another job queue system.
How jobs are built on the queue is in [Background jobs](../jobs/index.md).

## Consequences

- **Jobs run at least once.**
  The queue does not prevent a second run of work whose worker was killed.
  Every job iteration therefore declares whether it is idempotent ([the loop of job iterations](../jobs/loop.md#idempotent-job-iterations)).
- **The package owns the scheduling on top of the queue.**
  Procrastinate orders its queue by priority and arrival.
  It has no turns between tenants, no lock that lasts longer than one of its jobs, no workflows and no progress.
  All of these are the package's code and tables.
- **What a trial of the queue's order showed.**
  In a run of Procrastinate 3.12.0 on 2026-12-08, jobs that one tenant queued up front ran ahead of a later tenant's, whatever lock they carried, so turns cannot come from the queue itself.
  A job that queues its rest at the back lets tenants alternate, and a higher-priority entry starts as soon as a running one ends.
- **Priorities can starve other work.**
  While higher-priority jobs keep every worker slot busy, lower-priority jobs wait, as Procrastinate's [priorities page](https://github.com/procrastinate-org/procrastinate/blob/3.12.0/docs/howto/advanced/priorities.md) warns (checked 2026-12-08).
- **The admitted versions are narrow.**
  The package calls Procrastinate's job manager and not only its documented tasks.
  So it admits only the minor versions of Procrastinate that its tests ran against, at first 3.12, and an upgrade of Procrastinate beyond them waits for a release of the package.
- **Psycopg 3 is the database driver,** since Procrastinate depends on it.
- **A worker needs direct PostgreSQL connections.**
  Procrastinate wakes its workers through PostgreSQL's LISTEN/NOTIFY, which needs a session that stays open.
  Behind a connection pooler, either the worker connects around it, or LISTEN/NOTIFY is turned off and the worker polls.
- **The queue loads the host app's database.**
  Queue traffic and the package's bookkeeping run on the server that holds the host app's data.
- **Procrastinate's schema is applied apart from the package's** ([migrations](../migrations.md)).
