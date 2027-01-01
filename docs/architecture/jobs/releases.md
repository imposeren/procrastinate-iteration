---
title: Jobs across releases
summary: What of the job scheduler's work must survive a release and a rollback.
layer: architecture
status: [implemented, specified]
milestone: first-release
priority: must
components: [jobs]
tags: [background-jobs, iterable-jobs]
code:
  - procrastinate_iteration.definitions
related:
  - architecture/jobs/loop.md
  - architecture/jobs/recovery.md
  - architecture/jobs/observability.md
  - architecture/jobs/interfaces.md
  - architecture/migrations.md
  - architecture/decisions/ITER-0001-procrastinate-as-the-job-queue-system.md
  - architecture/jobs/job-record.md
  - architecture/jobs/schedules.md
---

# Jobs across releases

During a deploy, workers of two releases run side by side on the same job records and the same waiting list.
After a rollback, the older release's workers run submitted jobs that the newer release queued or saved.
A submitted job that one release queued or saved can therefore be read by the other.
This doc gives what each release keeps so that such a submitted job still runs: the [saved state](loop.md#the-saved-state)'s version, the registered names of job definitions, and the fields of a job definition's input.

## Context and scope

How long a release keeps to these rules is the [compatibility span](../migrations.md#the-compatibility-span), which the doc on migrations defines and this doc follows.
The saved state, the registered names and the input are the [host app](../glossary.md)'s, so the releases here are the host app's own.
The [saved state](loop.md#the-saved-state) itself, and when the loop writes it, are in [loop.md](loop.md).

## Requirements fulfilled

- [How it ends](../../behavior/jobs.md#how-it-ends): [The saved state's version](#the-saved-states-version).
- [Work across a new version of the host app](../../behavior/jobs.md#work-across-a-new-version-of-the-host-app): [The base models](#the-base-models), [The saved state's version](#the-saved-states-version), [A retired or renamed job definition](#a-retired-or-renamed-job-definition) and [A job definition's input across releases](#a-job-definitions-input-across-releases).

## Building blocks

### The base models

The package offers these base models, on which a job definition writes its input and its saved state ([ITER-0004](../decisions/ITER-0004-pydantic-for-inputs-and-saved-states.md)):

- **The base of a saved state** keeps a field that it does not know, and writes it back.
  An older worker that saves the state of a newer one therefore loses nothing.
- **The base of an input** ignores a field that it does not know, since an input is stored once and never written again.

Registering a job definition raises an error in these cases:

- Its input or its saved state is not built on its base.
- A model in either of them forbids unknown fields.
- Either holds a named tuple at any depth, since it refuses a value with one more field.
- A model in the saved state, at any depth, is not built on the base of a saved state, or is set to drop unknown fields.
  A dataclass or a `TypedDict` in it is refused too, since neither keeps an unknown field.
- An annotation in either cannot be resolved, so nothing can be said of what it holds.

### The saved state's version

Each [saved state](loop.md#the-saved-state) carries the schema version that its job definition gives.

- **A compatible change keeps the version,** as [Changing a saved state](#changing-a-saved-state) says for each case.
- **Only an incompatible change raises it,** such as a field that changes its type or its meaning.
- **The loop reads only the version that its job definition gives.**
  For any other version, it sets the submitted job's status to `failed` with the end cause `saved-state-version` ([observability.md](observability.md#the-end-cause)).
  In the first release, raising the version therefore ends every unfinished submitted job of the job definition.
  A host app that wants them to finish lets them end before it deploys the change.
- **A state of the right version that the typed model refuses** is an [unexpected error](retries-and-limits.md#one-retry-mechanism), and so is a stored input that its model refuses.

#### Changing a saved state

Workers of the release before and of the new one read and write the same states during a deploy.
So the author of a job definition keeps these rules, where a later release is one after the [compatibility span](../migrations.md#the-compatibility-span) has passed:

- **Adding a field:** it has a default, since an old state does not hold it.
- **Removing a field:** one release gives it a default and stops needing it, and a later one removes it.
- **Renaming a field:** one release reads both names and still writes the old one, and a later one writes the new name.
  The name that a model writes is always among those that it reads.
  When it is not, an input loses the value without an error, and a submit refuses the first state.
- **Adding a value to an enum:** one release only reads the new value, and a later one writes it, since a worker that does not know it refuses the whole state.
- **Making the next state:** a job iteration copies the state that it got and changes the copy, since a state built anew has lost the unknown fields.
- **Trusting an added field:** it may be out of date, since an older worker keeps it and goes on without changing it.
  The author stores beside it the cursor that it belongs to, and computes the field again when that cursor is not the state's.
- **Raising the version:** only for a change that none of these rules covers.

The loop checks the rule for the next state.
After each job iteration, the unknown fields of the returned state must have the same names as those of the state that the loop handed over.
A difference, such as a misspelled field or a state built anew, is an [unexpected error](retries-and-limits.md#one-retry-mechanism) of the job iteration that names the field.
The check covers the state and each model that a field holds directly, at any depth, when both states hold a model of the same class there.
So such a model is copied too, and models inside a list or a dict are not compared, since they come and go.
The first state has no state before it to compare with, so a submit raises an error when its first state holds an unknown field, at any depth, also in a model inside a list or a dict.

In Pydantic, the means are a field's default, `validation_alias` with `AliasChoices` for reading two names, `serialization_alias` for the name that is written, and `model_copy` for the next state.
The [check of stored examples](testing.md#stored-examples-of-earlier-releases) tests that the current models still read older data.

#### An upgrade of the saved state

> **Not built yet.**
> **Milestone:** `later`

When the job definition supplies an upgrade from the older version, the loop upgrades the state and goes on instead of ending the submitted job.

### A retired or renamed job definition

A deploy can remove or rename a job definition while its submitted jobs are pending, have yielded or wait for a rescue.
The job scheduler keeps its own registry of job definitions, so Procrastinate's handling of an unknown task does not cover this case.

- **A stable registered name.**
  Each job definition is registered under a name of its own, which the job record keeps.
  The name does not follow the code's module or class path, so moving code renames nothing.
  The job scheduler defers Procrastinate jobs under its own Procrastinate task names, which do not change with job definitions.

- **A name that is neither registered nor retired** is left alone: the submitted job keeps its status, and the job scheduler logs a warning each time it meets the name.
  During a deploy, an older process may meet a submitted job of a job definition that only the newer code has, and it must survive.
  At startup the worker also logs an error for each such name that a job record that has not ended carries.

  - The [dispatcher](fairness.md#the-dispatcher) of a process that does not know the name skips the entry.
  - A worker that does not know it ends the Procrastinate job and changes no record, so the run counts toward no limit.
    The [recovery task](recovery.md#the-recovery-task) then releases the permit and puts the submitted job back on the waiting list.
  - The limits that the recovery task applies still hold, since they need no job definition.

- **A stored value that only a newer release knows.**
  The dispatcher skips an [entry](fairness.md#the-waiting-list) whose kind is neither batch job nor latency-sensitive job, and logs a warning, like one of an unknown name.
  A read of a job record with an unknown status, pending reason or end cause raises a `ValueError`.

The first release knows neither earlier names nor retired job definitions.
There, a registered name stays registered, with its code, until no job record that has not ended carries it.

#### Earlier names and retired job definitions

> **Not built yet.**
> **Milestone:** `later`

- **A renamed job definition** lists its earlier names, and the job scheduler finds it under each of them.
- **A retired job definition** stays registered as retired, under its name, with no code.
  Wherever the job scheduler needs the job definition of a submitted job and finds it retired, it ends the submitted job: its status becomes `failed` with the end cause `retired-definition` ([observability.md](observability.md#the-end-cause)).
  That happens at dispatch, at the start of a Procrastinate job and in the recovery task's repairs, so no submitted job of a retired job definition stays pending.
  The exception is a submitted job with [a cancel that the recovery task finishes](stopping-and-cancellation.md#a-cancel-that-the-recovery-task-finishes).
  A submitted job with fan-out children ends as a whole, and not through its failed-input handler, because the handler is gone with the job definition.
  After the commit the job scheduler calls the base [scheduler-ending hook](observability.md#the-scheduler-ending-hook), which calls the host app's handler.

On every deployment, a retired name stays in the registry until no job record that has not ended carries it.
The startup log of an unknown name shows a name that was taken out too early.

### A job definition's input across releases

During a deploy, and after a rollback, workers of one release run submitted jobs that the other release queued: a newer worker meets inputs that the older code wrote, and after a rollback an older worker meets inputs of the newer code.
So a change to a job definition's name or input stays compatible for the [compatibility span](../migrations.md#the-compatibility-span):

- **A new field of the input is optional, with a default,** so an input that the release before queued still validates.
  The [base model of an input](#the-base-models) ignores a field that it does not know, so an input that a newer release queued still runs after a rollback.
- **A field is removed, or made required, only once the compatibility span after the release that made it optional has passed,** so no worker meets an input that its release cannot read.
- **A field is renamed, or an enum gets a new value,** as in [a saved state](#changing-a-saved-state).
- **A renamed job definition** keeps its [earlier names](#earlier-names-and-retired-job-definitions).
- **A job definition that goes away keeps its code** until no job record that has not ended carries its name, so its submitted jobs that are already queued finish.
  Only then is it [retired](#earlier-names-and-retired-job-definitions).

The database schema follows the same rule ([compatible schema changes](../migrations.md#compatible-schema-changes)).

## Decisions

- [ITER-0001 — Procrastinate as the job queue system](../decisions/ITER-0001-procrastinate-as-the-job-queue-system.md)
- [ITER-0004 — Pydantic models for inputs and saved states](../decisions/ITER-0004-pydantic-for-inputs-and-saved-states.md)

## See also

- [migrations.md](../migrations.md#the-compatibility-span) — the compatibility span and the same rule for the database schema.
- [loop.md](loop.md#the-saved-state) — what the saved state holds and when the loop writes it.
