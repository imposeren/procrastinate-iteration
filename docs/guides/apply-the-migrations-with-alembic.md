---
title: Apply the migrations with Alembic
summary: Take the package's revisions into the migration history of a host app that uses Alembic.
layer: guides
status: implemented
milestone: first-release
priority: must
components: [storage]
tags: [guide, migrations, alembic]
related:
  - architecture/migrations.md
  - guides/apply-the-migrations-without-alembic.md
---

# Apply the migrations with Alembic

Use this guide in a [host app](../architecture/glossary.md) that already changes its database schema with Alembic.
At the end, `alembic upgrade heads` applies your own revisions, Procrastinate's and the package's.
Why it works this way: [architecture/migrations.md](../architecture/migrations.md).

## Before you start

- `procrastinate-iteration` is installed in the environment that runs Alembic.
  It brings Procrastinate and Alembic with it.
- Your own revisions have a branch label, such as `app`, since your history has more than one head after this guide.

## Steps

1. Add the two folders of revisions to `version_locations` in your `alembic.ini`, after your own:

   ```ini
   [alembic]
   path_separator = ;
   version_locations = %(here)s/versions;procrastinate.contrib.alembic:versions;procrastinate_iteration.migrations:versions
   ```

   `alembic heads` then lists three heads, `procrastinate` and `procrastinate_iteration` among them.

2. In your `env.py`, keep autogenerate away from the tables of both packages, since your models don't describe them:

   ```python
   def include_name(name, type_, parent_names):
       if type_ == "table":
           return not name.startswith("procrastinate_")
       return True


   context.configure(
       # ...
       include_name=include_name,
   )
   ```

   The start `procrastinate_` also covers this package's tables, whose names start with `procrastinate_iteration_`.

3. Apply everything:

   ```console
   alembic upgrade heads
   ```

4. From now on, name your own branch when you add a revision, such as `alembic revision --autogenerate --head app@head`.

After you raise the version of `procrastinate-iteration`, run `alembic upgrade heads` again.
Which versions you may skip is in [raising the package's version](../architecture/migrations.md#raising-the-packages-version).

## Check that it worked

- `alembic current` lists the head of each branch.
- `alembic revision --autogenerate` drafts no change to a table whose name starts with `procrastinate_`.

## If something goes wrong

- **"Multiple head revisions are present":** the command named no branch.
  Use `heads`, or a branch such as `app@head`.
- **A table exists already:** one of the two schemas was applied without Alembic before.
  Tell Alembic so, with `alembic stamp procrastinate@head` for a schema that Procrastinate's own command made, or `alembic stamp procrastinate_iteration@head` for one that [this package's command](apply-the-migrations-without-alembic.md) made.
  Each stamp assumes that the schema is up to date with the installed version.
- **To take the package's tables out again,** run `alembic downgrade procrastinate_iteration@base`.
  This deletes all job records.
