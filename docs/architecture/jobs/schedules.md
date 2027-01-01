---
title: Schedules that people set
summary: How the job scheduler keeps the schedules that people set, and submits work for the ones that are due.
layer: architecture
status: specified
milestone: later
priority: must
components: [jobs, storage]
tags: [background-jobs, schedules, data-model]
related:
  - behavior/jobs.md
  - architecture/jobs/index.md
  - architecture/jobs/periodic-tasks.md
  - architecture/jobs/interfaces.md
  - architecture/decisions/ITER-0001-procrastinate-as-the-job-queue-system.md
  - architecture/setup.md
  - architecture/jobs/releases.md
code: []
---

# Schedules that people set

A **schedule** is a record that says at which times work of one [job definition](index.md#terms) on one target is due for one [tenant](index.md#the-boundary-of-the-job-scheduler), such as "import the records of this folder every night at 03:00".
A person sets it, so it is stored data, unlike the schedule of a [periodic task](periodic-tasks.md), which is fixed when the worker starts.
One periodic task of the [job scheduler](index.md), the **schedule timer**, reads the due schedules at each tick and makes one [submit](submit.md) for each.
The job definition that a schedule names builds the input of that submit, and brings its own limits and its own reasons to disable a schedule.

## Context and scope

The job scheduler owns the schedule record, the operations that write it, the schedule timer and what a tick of it does.
A job definition that can be scheduled owns what [a schedulable job definition supplies](#what-a-schedulable-job-definition-supplies), and its design doc says it.

**Relies on:**

- [Periodic tasks](periodic-tasks.md), for the timer's lease, its ticks and their deduplication.
- The [submit](submit.md), whose checks every scheduled submit goes through.
- The job scheduler's registry of job definitions, for the [registered name](releases.md#a-retired-or-renamed-job-definition) that a schedule keeps.

**Offers:** [the operations on a schedule](#the-operations-on-a-schedule), for the [host app](../glossary.md)'s code that lets a person set one.

Not covered here:

- Work at set times that belongs to no tenant: it is a [periodic task](periodic-tasks.md), declared in code, and has no schedule record.
- Who may set a schedule, how many schedules a tenant may have and how often one may run: the design doc of the schedulable job definition.
- What a submitted job does differently when the schedule timer submitted it, and what a person is told about its ending: the design doc of its job definition.
- The stored form of a schedule rule, which is the code's to choose.

## Requirements fulfilled

- [Schedules](../../behavior/jobs.md#schedules): [The schedule](#the-schedule), [The next run time](#the-next-run-time), [The operations on a schedule](#the-operations-on-a-schedule), [The schedule timer](#the-schedule-timer), [A tick of the schedule timer](#a-tick-of-the-schedule-timer) and [Concurrency and failure](#concurrency-and-failure).

## Solution strategy

- **A record of its own, not fields of its target.**
  Every schedule sits in one store, whatever its kind of work, so one timer finds the due ones with one query, and the timer needs to know nothing of the targets.
- **The kind of work is a registered name.**
  A schedule names its job definition by the registered name that the job scheduler already keeps stable across renames and moves of code.
- **The input is built at the tick, and nothing of it is stored.**
  The job definition builds the input of a scheduled submit from the schedule's target and the due run time, so the input is current when the submit is made.
  A new schedulable kind of work costs one builder, and no data format.
- **The next run time moves before the submit.**
  A schedule therefore stops being due whatever happens to its submit, and no due run is submitted twice.
- **Limits belong to the job definition.**
  The schedule record and the timer check no limit: how many and how often is a rule of the kind of work, checked by its own code.

## Terms

- A **schedule** is the record that [the schedule](#the-schedule) describes.
  The schedule of a periodic task is a different thing: a cron expression that comes from a setting ([periodic-tasks.md](periodic-tasks.md#the-declaration)).
- The **schedule rule** of a schedule says at what local times it runs, such as once a day at a set hour.
- A schedule is **due** at a tick when it is enabled and its next run time is at or before the tick's timestamp.
  The **due run time** is the next run time that the tick found due.
- A **scheduled submit** is the submit that the schedule timer makes for a due schedule.
- A **schedulable job definition** is a job definition that supplies [what a scheduled submit needs](#what-a-schedulable-job-definition-supplies).

## Building blocks

### The schedule

A schedule holds:

- **Its ID**.
- **The tenant** whose work it starts, which every schedule has, since every submitted job belongs to one tenant.
- **The schedule rule**, with **the time zone** that the caller gives when the rule is set, which changes only when the rule is set again.
- **The next run time**, an instant ([the next run time](#the-next-run-time)).
- **The time it was first set**, which a change of its rule keeps, so that a job definition can order a tenant's schedules by age.
- **The disabled reason**, which is empty while the schedule is enabled.
- **The registered name** of its job definition.
- **The target** of the work, the same value as the target of the submitted jobs it starts ([locks.md](locks.md#a-second-submitted-job-on-the-same-target)).

These rules hold for every schedule:

- **At most one per job definition and target.**
  The store refuses a second one, so two requests that set one at the same time leave one schedule.
- **Deleted with its target.**
  The code that deletes a target removes its schedule in the same database transaction.
  The schedule record does not know where a target is stored.
- **Enabled or disabled.**
  A schedule with an empty disabled reason is enabled, and only an enabled schedule is ever due.
  A disabled schedule keeps its rule, its time zone, the time it was first set and its next run time as they were.
- **The disabled reasons** are short codes.
  The schedule timer sets one of its own, `unreadable-rule`, for a schedule whose stored rule it cannot read ([a tick of the schedule timer](#a-tick-of-the-schedule-timer)).
  Every other reason is the job definition's, and the job scheduler stores it without reading it.

### The next run time

The next run time is computed from the schedule rule in its time zone, whenever the rule is set, except when the caller asks that one already due stays ([the operations on a schedule](#the-operations-on-a-schedule)), whenever a schedule is enabled again, and whenever a tick takes a due run.

- A local time that the time zone skips or repeats gives one next run time, the one that [Schedules](../../behavior/jobs.md#schedules) says.
- A tick moves it to the first time of the rule after the tick's timestamp.
  A rule whose times are closer together than the ticks therefore runs once per tick at most, whatever limit its job definition checks.

### The operations on a schedule

The host app's code writes a schedule only through these operations.
Each is one write in the caller's database transaction, so the caller's own checks and the write commit together.

- **Set** makes the schedule of a job definition and a target, for a tenant, from a rule and a time zone.
  It writes the time it was first set and the next run time.
- **Change the rule** takes a new rule and time zone, and computes the next run time again.
  A caller that changes the rule to keep a limit may ask that a next run time that is already due stays as it is, so the due run is still made.
  It keeps the time the schedule was first set.
  It keeps the disabled reason too, with one exception: it clears `unreadable-rule`, since the new rule can be read.
- **Disable** sets a disabled reason, and changes only a schedule that is enabled, so a second disabling keeps the first reason.
- **Enable again** clears the disabled reason and computes the next run time from the rule.
  It refuses a schedule disabled as `unreadable-rule`, which has no rule to run by.
- **Remove** deletes the schedule.
- **The reads** give the schedule of a job definition and a target, the schedule with a given ID, and a tenant's schedules of one job definition.
  A caller that counts a tenant's schedules for a limit reads them with their rows locked until its transaction ends ([concurrency and failure](#concurrency-and-failure)).

### The schedule timer

The schedule timer is the one periodic task for all schedules, declared by the job scheduler itself like the [recovery task](recovery.md#the-recovery-task).
What the design doc of a periodic task says ([periodic-tasks.md](periodic-tasks.md#what-the-design-doc-of-a-periodic-task-says)), for the schedule timer:

- **Its schedule** comes from the setting of how often the timer runs ([settings and limits](#settings-and-limits)).
- **Missed periods: "catch up once".**
  The body works from the stored next run times, not from the span it gets, so missed periods collapse into one call, and each schedule that was due in them into one run.
- **Overlap rule: the preset "decline".**
  A scheduled submit never replaces or doubles the earlier work that the timer submitted on the same target.
- **What is due** is read from the stored schedules: every schedule that is [due](#terms) at the tick.
- **What it submits** is a submitted job of the job definition that the due schedule names, for the schedule's tenant and target.
  For an earlier submitted job that the timer did not submit, such as one a person started, that job definition's own overlap rule decides, with superseding not allowed ([periodic-tasks.md](periodic-tasks.md#the-overlap-rule)).
- **How a schedule stops being due**: the tick moves its next run time before it submits, whatever answer the submit gets.
- **How much a call does at most**: the most submits one tick makes ([settings and limits](#settings-and-limits)).
  The rest stay due for the next tick.

### What a schedulable job definition supplies

A job definition that a schedule may name supplies this, beside [what every job definition supplies](interfaces.md#what-a-job-definition-supplies):

- **The builder of a scheduled submit's input.**
  The schedule timer calls it with the schedule's ID, its target and the due run time.
  It answers with the input of the submit, or that this run is skipped, with a reason for the log.
  It reads only stored data, calls no [external service](index.md#the-boundary-of-the-job-scheduler), and is short, since it runs inside a tick.
  A job definition that treats a scheduled submitted job differently from one a person starts puts what it needs for that into the input, such as the schedule's ID and the due run time.
- **Its own disabled reasons**, each with the code that sets it and what enables the schedule again.
- **Its own limits and checks**, such as how many schedules a tenant may have and how often one may run.
  Its own code makes them before it calls [set, change the rule or enable again](#the-operations-on-a-schedule), and wherever else its design says, and takes whatever lock its counts need.

## Runtime

### A tick of the schedule timer

A tick follows the rules of [a tick](periodic-tasks.md#a-tick) and of [the body](periodic-tasks.md#the-body) of every periodic task.
It does this for each due schedule, the earliest next run time first:

1. **The move of the next run time.**
   It locks the schedule's row, moves [the next run time](#the-next-run-time) past the tick's timestamp by the rule that the row then holds, and commits.
   It does so only if the schedule is still enabled and its next run time is the one that the tick found due.
   A schedule that a person changed, or that was disabled or removed, meanwhile keeps that change, and the tick goes on with the next schedule.
   A change of the rule that kept the due next run time does not stop the run.
   Times missed, such as while no worker ran, therefore collapse into one run.
2. **The input.**
   It calls the builder of the schedule's job definition ([what a schedulable job definition supplies](#what-a-schedulable-job-definition-supplies)).
   When the builder answers that the run is skipped, the tick submits nothing for the schedule and writes nothing else, and the log keeps the reason.
   The schedule stays enabled and runs at its next run time, so nothing has to repair it when the cause of the skip ends.
3. **The submit.**
   It makes one submit, which counts as the [host app's own](submit.md#the-call) and not as a person's, for the schedule's tenant, with the schedule's job definition, its target and the built input.
   The submit goes through every check of the job scheduler, and its submitted job is the only work of the host app that the due run starts.

**The answers of the submit** mean what they mean for every periodic task ([the body](periodic-tasks.md#the-body)).
After each of them the schedule waits for its next run time, which step 1 already moved:

- **Accepted**: the submitted job is pending like any other.
- **Declined** or **would supersede**: an earlier submitted job on the target has not ended.
  Nothing is queued, and no job record is made.
- **Refused**: the job record has the status `refused`, and the job definition's [scheduler-ending hook](observability.md#the-scheduler-ending-hook) is called for it.

**A schedule rule that cannot be read.**
When step 1 cannot read a schedule's stored rule, the tick disables that schedule with the reason `unreadable-rule`, in a transaction of its own.
It logs the error with the tenant, the schedule's ID, its job definition and target, and the stored rule, submits nothing for it, and goes on with the next schedule.
A disabled schedule is not due, so the schedule does not come first again at every tick.

**Other errors on one schedule**, such as a builder or a submit that raises, or a registered name that the job scheduler finds retired or does not know, do not stop the tick either.
Each is logged like an unreadable rule, and the tick goes on with the next schedule.
That schedule's run is missed, since its next run time is already committed.

A tick makes at most a set number of submits ([settings and limits](#settings-and-limits)).
The schedules it does not reach keep their next run time, so they are still due at the next tick, and the earliest of them go first then.

## Concurrency and failure

- **A killed tick.**
  The next run time is committed before the submit, so a tick that is killed between the two misses that one run and never submits it twice.
- **A tick and a change of the schedule.**
  Each write of a tick locks one schedule's row and checks it again ([a tick of the schedule timer](#a-tick-of-the-schedule-timer), step 1), so a change, a disabling or a removal that commits first wins.
- **No lock per tenant.**
  The schedule timer and the operations on a schedule take no lock that spans a tenant's schedules.
  The one rule across schedules that the job scheduler keeps, at most one per job definition and target, is kept by the store.
- **Counts for a job definition's limits.**
  A job definition that limits how many enabled schedules a tenant has makes its counting operations wait for each other with a lock of its own.
  It reads the schedules it counts with their rows locked, so a tick's write to one of them waits for the count's transaction, and the count sees each schedule in one state.
  A tick only ever disables a schedule or moves its next run time, which can lower such a count and never raises it.

## Settings and limits

Both are values of the package's [settings object](../setup.md#settings-and-limits).

- **How often the schedule timer runs**: read by [the schedule timer](#the-schedule-timer)'s declaration.
  It bounds how late a scheduled submit is made, and how often a schedule runs at most ([the next run time](#the-next-run-time)).
- **The most submits one tick makes**: read by [a tick of the schedule timer](#a-tick-of-the-schedule-timer).

## Fixed in place and seams

- **One timer and one overlap rule for every schedule.**
  The preset "decline" holds for every schedulable job definition.
  A kind of work whose scheduled runs should replace or follow each other needs a periodic task of its own.
- **A new schedulable kind of work** adds a builder to its job definition, and its own code for limits and disabled reasons.
  The schedule record, the timer and the operations do not change.
- **A renamed job definition** is found under its earlier names, like its job records ([releases.md](releases.md#a-retired-or-renamed-job-definition)).
  The release of the host app that retires a schedulable job definition deletes its schedules.
- **The forms of schedule rule** that the package offers, such as daily or weekly, are the code's to choose.
  A job definition's limits may narrow them.

## Ways not taken

- **Schedule fields on the target's own record.**
  Each schedulable kind of work would need its own fields, its own query for what is due and its own timer.
- **Stored arguments with placeholders**, such as "the time this run is for".
  Stored values go stale, and placeholders are a small template language to design, check and migrate.
- **An import path as the kind of work.**
  A move or a rename of the code would break the stored schedules, which a registered name outlives.
- **The tenant as part of the target, or left out.**
  The target stays the same value as a submitted job's target, and the timer finds a tenant's schedules without knowing the kind of work.
  Timed work without a tenant is a periodic task.
- **One deferred submitted job per schedule at its due time.**
  A changed or removed schedule would need its deferred submitted job found and cancelled, and the job scheduler's submit takes no time to start at.
  A timer over the stored next run times needs neither.
- **Moving an unreadable schedule's next run time past the tick, and logging it.**
  The schedule would stay enabled and never run, and nobody would be told.

## Interfaces

- **The operations on a schedule**: set, change the rule, disable, enable again, remove, and the reads ([the operations on a schedule](#the-operations-on-a-schedule)).
- **The builder** of a schedulable job definition is called with the schedule's ID, its target and the due run time, and answers with an input or a skip ([what a schedulable job definition supplies](#what-a-schedulable-job-definition-supplies)).

## Operational notes

- **More processes.**
  The schedule timer is a periodic task, so whichever worker process takes a tick runs it, and one tick works at a time ([the lease](periodic-tasks.md#the-lease)).
  More worker processes therefore share the submitted jobs that a tick submits, and not the tick's own work.
  The operations on a schedule run in any process of the host app.
  What keeps them and a tick apart on one schedule, and what keeps a job definition's counts right, is in [concurrency and failure](#concurrency-and-failure), and the one schedule per job definition and target is kept by the store ([the schedule](#the-schedule)).
- **Load.**
  Each tick reads the schedules that are due, and each due schedule adds one write of its row, one call of a builder and at most one submit.
  This rests on few schedules being due at the same time.
  The warning that a tick took too long ([periodic-tasks.md](periodic-tasks.md#a-tick)) shows when that stops holding.
- **Logs.**
  Beside what every tick logs, the schedule timer logs each skipped run with the builder's reason, and each schedule it disables or fails on.

## Decisions

The timer runs on Procrastinate's periodic tasks:

- [ITER-0001 — Procrastinate as the job queue system](../decisions/ITER-0001-procrastinate-as-the-job-queue-system.md)

## See also

- [periodic-tasks.md](periodic-tasks.md) — how a periodic task is declared, and the rules of its ticks.
- [submit.md](submit.md) — the host app's own submit and its answers.
- [interfaces.md](interfaces.md#what-a-job-definition-supplies) — what every job definition supplies.
- [How jobs run](../../behavior/jobs.md#schedules) — what a host app gets of the schedules that its people set.
