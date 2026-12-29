---
title: "ITER-0004: Pydantic models for inputs and saved states"
summary: A job definition writes its input and its saved state as Pydantic models, which the package validates, stores as JSON and reads back.
layer: architecture
status: specified
decision: accepted
date: 2026-12-29
components: [jobs, storage]
tags: [adr, python, background-jobs]
related:
  - architecture/jobs/loop.md
  - architecture/jobs/submit.md
  - architecture/jobs/interfaces.md
  - architecture/jobs/releases.md
---

# ITER-0004: Pydantic models for inputs and saved states

## Context

A project hands each job an input, and each kind of job saves a state of its own ([the saved state](../jobs/loop.md#the-saved-state)).
The package stores both as JSON and reads them back, often in another process and sometimes in another release of the project.
The form in which a project writes them is a part of the package's public interface, so it is hard to change later.
It has to meet these needs:

- **Validation.**
  A wrong input raises at the submit, and a wrong state fails near the code that made it.
- **Data that two releases share.**
  Workers of two releases read and write the same saved states during a deploy, so an old worker must not lose what a new one added ([jobs across releases](../jobs/releases.md)).
- **Common types survive JSON,** such as a time with its zone, a UUID or a set.
- **Few and stable dependencies,** since a project has to accept each one, at a version that also fits its own code.

## Options considered

The facts are from each project's docs at the tag, from PyPI, and from a run of all three on Python 3.11, all on 2026-12-29.

1. **[Pydantic](https://github.com/pydantic/pydantic)**, version [2.14.4](https://pypi.org/project/pydantic/2.14.4/).
   A model checks its values when it is made and when it is read back.
   It [ignores unknown fields by default](https://github.com/pydantic/pydantic/blob/v2.14.4/docs/concepts/models.md#extra-data), and its JSON form brought a time, a UUID and a set back unchanged.
   Its [version policy](https://github.com/pydantic/pydantic/blob/v2.14.4/docs/version-policy.md) promises no intended breaking change within version 2.
   It is the largest of the three: a compiled core of about 2 MB and three small packages.
   A change through `model_copy(update=...)` is not checked.

   Runs of old and new models on each other's data, with Pydantic 2.12.0 and 2.14.4 on Python 3.11 and 3.14, showed this:

   - New code reads an old state when the added field has a default, and fails without one.
   - Old code reads a new state.
     With `extra="ignore"` its save drops the new field, and the new code then silently gets the default.
     With `extra="allow"` the field survives the save.
   - `extra="allow"` holds for one model only, so a model inside it needs the setting too.
   - Old code fails on a new value of an enum.
   - A rename works with `validation_alias=AliasChoices(...)`, and an upgrade step with `model_validator(mode="before")`.
   - A model's settings and the types of its fields can be read from its class, so the package can refuse a wrong model when a job definition is registered.

2. **[`msgspec`](https://github.com/msgspec/msgspec)**, version [0.23.0](https://pypi.org/project/msgspec/0.23.0/).
   It has no dependencies and a compiled package of about 0.2 MB.
   It brought the same types back unchanged.
   It ignores unknown fields or forbids them, and has [no setting to keep them](https://github.com/msgspec/msgspec/blob/0.23.0/docs/structs.rst), so an old worker's save drops a new field.
   It [checks values only when it reads data](https://github.com/msgspec/msgspec/blob/0.23.0/docs/structs.rst), and not when code makes a model, so a wrong state is found only when it is read back.
   It has no version 1.0, so any release may change its interface.

3. **Standard dataclasses, with functions of the job definition that dump and load them.**
   No dependency, and a project may use any library behind the functions.
   A dataclass checks no value and raises on an unknown field.
   So every job definition has to write the checks, the handling of unknown fields and the JSON form of each type, and the package cannot see whether it did.

## Decision

Option 1, Pydantic.
It is the only option that checks a value both when it is made and when it is read back, and the only one that keeps unknown fields without code in each job definition.
That is worth its size in a package that already brings SQLAlchemy.

## Consequences

- Pydantic is a dependency of the package, also in a project that does not use it otherwise, in the range `>=2.12,<3`.
- A job definition writes its input and its saved state on the package's [base models](../jobs/releases.md#the-base-models).
- Pydantic itself accepts a misspelled field name in a saved state, as it does any unknown field, so the loop [checks for one](../jobs/releases.md#changing-a-saved-state) after each job iteration.
  In a model inside a list or a dict, a misspelled name stays unnoticed.
- The loop dumps and loads the state at every checkpoint, which also checks a value that `model_copy` let through.
- A move to Pydantic 3 is a new major version of the package.
  A project can install Pydantic 3 only with that version, and it then changes its own models in the same step.
