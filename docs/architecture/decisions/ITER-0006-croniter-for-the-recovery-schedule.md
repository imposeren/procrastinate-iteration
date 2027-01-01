---
title: "ITER-0006: croniter to check the recovery schedule"
summary: "The package checks its one cron expression, the schedule of the recovery task, with `croniter`, the library with which Procrastinate reads it."
layer: architecture
status: implemented
date: 2026-12-30
components: [jobs]
tags: [adr, python, background-jobs]
related:
  - architecture/setup.md
  - architecture/jobs/recovery.md
---

# ITER-0006: croniter to check the recovery schedule

## Context

The setting `recovery_schedule` holds a cron expression, by which Procrastinate starts the [recovery task](../jobs/recovery.md#the-recovery-task).
Procrastinate reads the expression only in a running worker.
With a wrong one, its worker stops there, and its run returns without an error ([setting the package up](../setup.md#references)).
A wrong value has to be refused at the start of the process instead ([allowed values](../setup.md#allowed-values)).
So something in the package has to tell a good expression from a bad one, also a well-formed one that never comes, such as `0 0 31 2 *`.

## Options considered

The facts are from PyPI, from the installed code of Procrastinate 3.12.0 and from runs on Python 3.11, all on 2026-12-30.

1. **[croniter](https://github.com/pallets-eco/croniter)**, version [8.0.1](https://pypi.org/project/croniter/8.0.1/), under the MIT license.
   Procrastinate reads its schedules with it and requires `croniter>=6.1`, so every host app with the package has it installed already.
   What it accepts is therefore exactly what the worker accepts later.
   It raises an error for a malformed expression, and another one when an expression has no next time.
2. **A check of our own:** no dependency to declare, and a second reader of cron expressions that can disagree with the one in the worker.
3. **No check:** a wrong expression shows only once a worker runs, as a worker that ends by itself.

## Decision

Option 1, `croniter`, as a direct dependency.
It is installed with Procrastinate anyway, and only the library that reads the expression later can say for certain that it will be read.

## Consequences

- The package declares `croniter>=6.1`, the range that Procrastinate 3.12.0 asks for, with no upper bound, since a narrower range would keep a host app from a version that Procrastinate accepts.
- The settings object asks `croniter` for the next time of the expression when it is made, and refuses an expression that has none.
- `croniter` also reads expressions of six and seven fields and names such as `@hourly`, and the settings object refuses these itself.
- When Procrastinate changes the library with which it reads schedules, the check changes with it.
