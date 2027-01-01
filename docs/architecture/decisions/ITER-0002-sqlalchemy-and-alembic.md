---
title: "ITER-0002: SQLAlchemy in async mode on Psycopg 3, with Alembic revisions"
summary: The package does its database work through SQLAlchemy in async mode on Psycopg 3, and ships its tables as Alembic revisions.
layer: architecture
status: implemented
date: 2026-12-29
components: [storage]
tags: [adr, database, migrations, sqlalchemy, alembic]
related:
  - architecture/setup.md
  - architecture/migrations.md
  - architecture/decisions/ITER-0001-procrastinate-as-the-job-queue-system.md
---

# ITER-0002: SQLAlchemy in async mode on Psycopg 3, with Alembic revisions

## Context

The package keeps tables of its own in the host app's PostgreSQL database, next to Procrastinate's ([ITER-0001](ITER-0001-procrastinate-as-the-job-queue-system.md)).
Two choices belong together: how the package reads and writes its tables, and how those tables reach a host app's database and change later.

- A host app's own changes commit in one transaction with a job's, so the package's writes and the host app's have to share a transaction in a form that the host app's code uses anyway.
- The driver is Psycopg 3, the one that Procrastinate requires.
- The code is async, and strict Pyrefly checks its types ([PYCHK-0001](PYCHK-0001-prebuilt-python-checks.md)).
- A host app may have a migration tool of its own, or none.

## Options considered

For the database work:

1. **SQLAlchemy 2.1 in async mode.**
   Its `postgresql+psycopg` dialect runs on Psycopg 3 and picks its async form when the engine is made with `create_async_engine` ([SQLAlchemy's psycopg dialect at tag rel_2_1_10](https://github.com/sqlalchemy/sqlalchemy/blob/rel_2_1_10/lib/sqlalchemy/dialects/postgresql/psycopg.py), checked 2026-12-18).
   Its sessions are a common way for a host app to hold a transaction, and Procrastinate can queue a job on a session's connection (run with Procrastinate 3.12.0 on 2026-12-28).
   Models are typed, and in a trial on 2026-12-18 such code passed strict Pyrefly 1.4.0.
   It is a large dependency for a host app that does not use it.
2. **Plain Psycopg 3 with SQL written by hand.**
   One driver and no mapping layer.
   Every row type is written by hand, and a host app that uses SQLAlchemy has to hand over the raw connection of its session.

For the tables:

1. **Alembic revisions inside the package.**
   Procrastinate ships its own schema this way too, as a branch of the host app's migration history ([Procrastinate's migrations how-to at tag 3.12.0, "With Alembic"](https://github.com/procrastinate-org/procrastinate/blob/3.12.0/docs/howto/production/migrations.md), checked 2026-12-18).
   A host app with Alembic gets the package's changes with its own, and a command of the package can run the same revisions for a host app without it.
2. **Plain SQL scripts, with a thin Alembic wrapper around them.**
   No Alembic in the package's own code.
   A second way to migrate has to be kept: something must record which scripts have run.
3. **Models only, with the migrations written in each host app.**
   No history in the package.
   Every host app writes the package's migrations itself, and has to notice when one is due.

## Decision

SQLAlchemy 2.1 in async mode on Psycopg 3 for the database work, and Alembic revisions inside the package for its tables.
A session is the one thing that a host app and the package can share with no code of their own between them, and one set of revisions serves host apps with and without Alembic.

## Consequences

- SQLAlchemy and Alembic are dependencies of the package, also in a host app whose own code uses neither.
- The package depends on `sqlalchemy[asyncio]`, since SQLAlchemy 2.1 installs `greenlet` only with that extra, and its async mode does not import without it (run with SQLAlchemy 2.1.10 on 2026-12-29).
- The package accepts both up to their next major version: SQLAlchemy from 2.1.10 to below 3, and Alembic from 1.20.1 to below 2.
  A host app can then raise either one on its own, and a minor version that the package's tests did not run against can break the package.
- The sessions, and which transaction runs on whose, are in [setting the package up](../setup.md#sessions-and-transactions).
- The revisions, the command and the rules for later changes are in [migrations](../migrations.md).
- Procrastinate keeps a connection pool of its own in a worker, since its SQLAlchemy connector supports only Psycopg 2 ([Procrastinate's connector how-to at tag 3.12.0](https://github.com/procrastinate-org/procrastinate/blob/3.12.0/docs/howto/basics/connector.md), checked 2026-12-18).
- A column of a returned row that is read by name, such as `row.id`, is `Any` to the type checker, so rows are read through models or typed selects.
- Joining a transaction that is no SQLAlchemy session is not offered, and stays addable, since a later form can wrap a plain connection.
