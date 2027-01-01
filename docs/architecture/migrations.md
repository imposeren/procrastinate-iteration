---
title: Migrations
summary: How the package's tables reach a host app's database and change from release to release, with and without Alembic in the host app.
layer: architecture
status: implemented
milestone: first-release
priority: must
components: [storage]
tags: [database, migrations, alembic, compatibility]
code:
  - procrastinate_iteration.migrations
related:
  - behavior/jobs.md
  - architecture/setup.md
  - architecture/versioning.md
  - architecture/jobs/releases.md
  - architecture/decisions/ITER-0001-procrastinate-as-the-job-queue-system.md
  - architecture/decisions/ITER-0002-sqlalchemy-and-alembic.md
  - guides/apply-the-migrations-with-alembic.md
  - guides/apply-the-migrations-without-alembic.md
---

# Migrations

The package ships its tables as Alembic revisions inside the installed package.
A [host app](glossary.md) with Alembic takes them into its own migration history as one more branch, and a host app without it runs the package's migration command.
Within one major version, a revision only adds to the schema, so different releases of the package can work on one database at the same time.

## Context and scope

- **Owns:** the package's tables as a whole, the revisions, the migration command, the rules that every revision follows, and the compatibility span.
- **Relies on** Alembic ([ITER-0002](decisions/ITER-0002-sqlalchemy-and-alembic.md)), and on Procrastinate's schema, which the host app applies with Procrastinate's own means.
- **Leaves** to the docs of [the job scheduler](jobs/index.md) what each table is for, and to the host app when a deployment applies the revisions.

## Requirements fulfilled

- [Work across a new version of the host app](../behavior/jobs.md#work-across-a-new-version-of-the-host-app): [The migration command](#the-migration-command), [Compatible schema changes](#compatible-schema-changes) and [The compatibility span](#the-compatibility-span).

## Building blocks

### The tables

- **Their names** start with `procrastinate_iteration_`, the version table of [the migration command](#the-migration-command) included.
- **They are the package's own.**
  A host app reads jobs only through [the package's operations](jobs/interfaces.md), so the layout of a table can change with a revision and no caller.
- **No foreign key crosses to other tables.**
  The IDs of Procrastinate jobs are plain numbers, the tenant is text that the package does not interpret, and a host app's table holds a job's ID as a plain value.
- **The job record's ID** is a UUID of version 7, since it leaves the package, such as in a host app's web API.
  On Python 3.14 and later, `uuid7` of Python's `uuid` module makes it.
  On older versions, the package's own code makes it from the time in milliseconds and random bits, as [RFC 9562](https://www.rfc-editor.org/rfc/rfc9562) lays it out.
  Nothing relies on an order between two IDs of the same millisecond.
  The IDs of the other tables stay inside the package.
  They are `bigint`, or the rows are keyed by what they belong to.
- **A status and an end cause are stored as text,** not as an enum type of the database, so a new value changes no type.

### The revisions

- **A branch of their own.**
  The revisions have a base of their own and the branch label `procrastinate_iteration`.
- **Their IDs** start with `procrastinate_iteration_`.
  Alembic's version table holds IDs of at most 32 characters ([Alembic's `impl.py` at tag rel_1_20_1](https://github.com/sqlalchemy/alembic/blob/rel_1_20_1/alembic/ddl/impl.py), checked 2026-12-29), which leaves 8 after this start.
- **No revision names one of Procrastinate's.**
  No table here needs an object of Procrastinate's schema, and a revision that named one could run only where Alembic also sees Procrastinate's revisions, which the migration command does not.
- **Every revision has a downgrade** that undoes its upgrade.

### The migration command

`python -m procrastinate_iteration migrate` applies the package's revisions, for a host app without Alembic.

- **It runs the package's revisions alone,** and keeps the applied one in the version table `procrastinate_iteration_alembic_version`.
- **It takes the database address as its one argument,** in the form that [What a host app passes in](setup.md#what-a-host-app-passes-in) gives, since the package reads no environment variable of its own.
  Nothing that it prints holds the address.
- **It prints** one line per applied revision, or one line when there is none to apply.
- **Its exit status** is one of these:
  - 0: every revision is applied, or the database holds a revision of a newer release, as after a rollback of the host app, and the command then applies nothing and says so.
  - Not 0, with the error printed: a revision fails, the argument is missing, the database cannot be reached, or the wait for another run takes too long.
- **Two runs at the same time** follow one another, so the second finds nothing to apply.
  A run that waits for longer than 600 seconds, a fixed value, gives up with an error.
- **It touches nothing of Procrastinate's schema,** which the host app applies first with Procrastinate's own command.

### Compatible schema changes

A deploy can apply a revision while processes with the release before still run, and after a rollback the older code runs against the newer schema.
So a revision leaves a schema that the code of every earlier release of the same major version works with.

- **Only additions within one major version.**
  A revision adds tables, columns, indexes and constraints that the older code does not need to know of.
- **A new column is nullable, or has a non-volatile default.**
  PostgreSQL then rewrites no rows ([PostgreSQL 18's `ALTER TABLE`](https://www.postgresql.org/docs/18/sql-altertable.html), checked 2026-12-18), and older code that does not set the column still inserts rows.
- **An index on an existing table is built `CONCURRENTLY`,** which does not block writes to the table.
- **A foreign-key, `CHECK` or not-null constraint on an existing table is added `NOT VALID`, and validated in a later revision.**
- **A unique constraint on an existing table starts as a unique index,** and is then added with `USING INDEX`.
- **What removes, renames or narrows comes in a new major version.**
  The last release before that version already holds every addition that the removal needs, and its code no longer reads or writes what goes.
- **While the version is 0.x,** the minor version takes the place of the major one in these rules.

### The compatibility span

The **compatibility span** says which releases of the package work on one database at the same time:

- Any two releases of one major version.
- A major version and the last release before it.

While the version is 0.x, the minor version again takes the place of the major one.

The span covers the schema, and what the package itself writes into job records and Procrastinate jobs:

- The arguments of a Procrastinate job are IDs only, and a later release adds an argument only with a default.
- Each Procrastinate task of the package accepts and ignores arguments that it does not know.
- The names of the package's Procrastinate tasks stay the same.
- A new value of a status, a pending reason, an end cause or a limit is first read by a release of one major version, and only the next major version writes it.
  The reason is that any two releases of one major version work on one database, and an older process refuses a row with a value that it does not know.

For the input and the saved state of a job definition, the steps are the host app's own releases, and the span is at least one of them ([jobs across releases](jobs/releases.md)).

## Runtime

### In a host app with Alembic

The host app adds the package's folder of revisions to its `version_locations`, beside Procrastinate's.
`alembic upgrade heads` then applies every branch ([guide](../guides/apply-the-migrations-with-alembic.md)).

- **Autogenerate** does not know the package's tables, so the host app's Alembic environment leaves out every table whose name starts with `procrastinate_iteration_`.
  The filter that Procrastinate's docs give, for names that start with `procrastinate_`, covers them too.
- **A revision of the host app that needs one of the package's tables** names the package's revision as the one it depends on.

### In a host app without Alembic

The host app applies Procrastinate's schema, and then runs [the migration command](#the-migration-command) ([guide](../guides/apply-the-migrations-without-alembic.md)).
A host app that moves to Alembic later stamps `procrastinate_iteration@head` once, and does not use the command again.

### Raising the package's version

- **Within one major version,** a host app may skip releases.
- **To a new major version,** a host app goes through the last release before it: one release of the host app uses that release, and a later one uses the new major version.
  The code of each release of the host app then works with the schema of the next, and a rollback by one release works too.

## Concurrency and failure

- **A revision runs in one transaction,** except the kinds below, so a failed revision leaves nothing of itself behind.
  The migration command gives each revision a transaction of its own, so the revisions before the failed one stay applied, and a rerun starts at the failed one.
  In a host app with Alembic, the host app's Alembic environment decides whether the revisions of one run share a transaction.
- **A concurrent index build** cannot run in a transaction, so it runs in Alembic's `autocommit_block`.
  A failed build leaves an invalid index behind ([PostgreSQL 18's `CREATE INDEX`](https://www.postgresql.org/docs/18/sql-createindex.html), checked 2026-12-18), so the revision first drops an index of that name if one exists.
- **A large data change** is a revision of its own and commits its rows in batches, so that no transaction holds a table's rows locked for long.
  Each batch selects only rows that are not changed yet, so a rerun goes on where the failed one stopped.

## Ways not taken

- **Creating the tables from the models,** as SQLAlchemy's tutorials do with `create_all`: a schema made that way has no history, so it cannot be brought to a later form.
- **A dependency of the first revision on Procrastinate's revisions:** Alembic would order the two branches, and the migration command would have to load and stamp Procrastinate's revisions in a database that Procrastinate's own command filled.
- **A version 7 UUID from the database:** PostgreSQL has `uuidv7()` only from 18, and the package supports older versions.

## Decisions

- [ITER-0001 — Procrastinate as the job queue system](decisions/ITER-0001-procrastinate-as-the-job-queue-system.md)
- [ITER-0002 — SQLAlchemy in async mode on Psycopg 3, with Alembic revisions](decisions/ITER-0002-sqlalchemy-and-alembic.md)

## References

- Three branches in one history, one branch alone with a version table of its own, and the stamp of one branch: run with Alembic 1.20.1 and SQLAlchemy 2.1.10 on 2026-12-29.
- An argument that a Procrastinate task does not take ends the job as failed, and a task that takes any argument runs it: run with Procrastinate 3.12.0 on 2026-12-29.

## See also

- [Setting the package up](setup.md) — the engine and the sessions that work on these tables.
- [Versioning and releases](versioning.md) — what each part of a version means.
