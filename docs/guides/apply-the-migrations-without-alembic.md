---
title: Apply the migrations without Alembic
summary: Create and update the package's tables in a host app that does not use Alembic, with the package's own command.
layer: guides
status: implemented
milestone: first-release
priority: must
components: [storage]
tags: [guide, migrations]
related:
  - architecture/migrations.md
  - guides/apply-the-migrations-with-alembic.md
---

# Apply the migrations without Alembic

Use this guide in a [host app](../architecture/glossary.md) that has no Alembic of its own.
At the end, your database holds the tables of Procrastinate and of `procrastinate-iteration`.
Why it works this way: [architecture/migrations.md](../architecture/migrations.md).

## Before you start

- `procrastinate-iteration` is installed.
  It brings Procrastinate with it.
- You have `psql` and the address of your database, such as `postgresql://user@host:5432/name`.
  `psql` and the command below both take a password that the address leaves out from the environment variable `PGPASSWORD`.

## Steps

1. In a database without Procrastinate's tables, apply Procrastinate's schema:

   ```console
   procrastinate schema --read | psql -v ON_ERROR_STOP=1 --single-transaction "$DATABASE_ADDRESS"
   ```

2. Apply the package's tables:

   ```console
   python -m procrastinate_iteration migrate "$DATABASE_ADDRESS"
   ```

   The command applies each revision that the database lacks, and does nothing when there is none.

After you raise the version of `procrastinate-iteration`, run step 2 again.
When the raise brings a newer Procrastinate, first apply that version's SQL scripts, as [Procrastinate's migrations how-to](https://github.com/procrastinate-org/procrastinate/blob/3.12.0/docs/howto/production/migrations.md) says.

## Check that it worked

```console
psql "$DATABASE_ADDRESS" -c '\dt procrastinate_*'
```

The list holds Procrastinate's tables, such as `procrastinate_jobs`, and the package's, whose names start with `procrastinate_iteration_`.

## If something goes wrong

- **Step 1 says that something exists already:** Procrastinate's schema is in the database.
  Nothing was changed, so go on with step 2.
- **Step 2 fails:** the revisions before the failed one stay applied.
  Remove the cause and run step 2 again.

## If you move to Alembic later

Follow [Apply the migrations with Alembic](apply-the-migrations-with-alembic.md), and run the two stamps that its last section names in place of the first upgrade.
