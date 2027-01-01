---
title: Testing job definitions and the job scheduler
summary: The settings and helpers for the tests of job definitions, and what the job scheduler's own tests cover.
layer: architecture
status: [implemented, specified]
milestone: first-release
priority: must
components: [jobs, test-helpers]
tags: [background-jobs, testing]
code:
  - procrastinate_iteration.testing
related:
  - architecture/jobs/loop.md
  - architecture/jobs/locks.md
  - architecture/decisions/ITER-0003-pytest-for-tests.md
  - architecture/decisions/ITER-0001-procrastinate-as-the-job-queue-system.md
  - architecture/jobs/stopping-and-cancellation.md
---

# Testing job definitions and the job scheduler

The tests of a [job definition](index.md#terms) run its submitted jobs with settings small enough that every job iteration is a checkpoint, so a test reaches yields and continuations quickly.
The package offers these settings and further helpers as a public module.
The job scheduler's own tests cover the parts that no single job definition can test.
The package's tests run with `pytest` ([ITER-0003](../decisions/ITER-0003-pytest-for-tests.md)).
Whether a job iteration really is idempotent is not tested by the job scheduler: the job iteration's declaration is its author's responsibility ([loop.md](loop.md#idempotent-job-iterations)).

## Context and scope

The job scheduler owns the test settings, the test helpers and its own tests.
Each job definition's tests cover its job iterations and saved state, and replace the external service with a stand-in.

## Building blocks

### Settings in tests

- **Small settings.**
  The job iterations per checkpoint can be set to 1 in tests, so every job iteration is a checkpoint.
  So can those per [slice](loop.md#the-slice), once the slice is built, which has the milestone `later`.
- **The state goes through its stored form.**
  The loop dumps and loads the state at every checkpoint in tests too, so a value that does not survive the stored form fails in a test ([loop.md](loop.md#the-saved-state)).
- **One job record per submitted job of a test.**
  Each submitted job of a test gets its own job record, so no state leaks from one test to the next.

### Test helpers

A public module of the package gives the author of a job definition:

- **Settings for tests,** which make every job iteration a checkpoint, as [Settings in tests](#settings-in-tests) says, and set the first retry delay, its maximum and the jitter to 0, so a retry is due at once.
- **A check of stored examples,** which tests that the current models read older data ([Stored examples of earlier releases](#stored-examples-of-earlier-releases)).
- **A test runner,** which runs a submitted job in the test's own process ([The test runner](#the-test-runner)).
- **A usage guard** that always answers "go".

A [host app](../glossary.md)'s tests use them on the host app's own test database, in which the schemas of Procrastinate and of the package are applied ([migrations.md](../migrations.md)).

#### The test runner

The **test runner** takes the job scheduler and a submitted job's ID, and runs the submitted job until it ends, or until nothing of it is due.
It starts no Procrastinate worker and opens no pool of Procrastinate's.
It runs the dispatcher and the submitted job's Procrastinate jobs itself, one after another, and marks each as finished.
A test that waits for a later time, such as after a "not now", calls it again once that time has come.
It raises an error when no job record has the ID, as after a submit that the test did not commit.
When a submitted job is due and three runs of the dispatcher do not dispatch it, such as after errors of the database, it raises an error too, and the log has the cause.

It works with the usual ways to keep tests apart:

- **A test database whose changes are committed,** such as a new database for each test.
  The test builds the job scheduler on its engine as the host app does, enters it, submits, commits and calls the test runner.
- **An outer transaction that is rolled back after the test.**
  The test builds the job scheduler on its open `AsyncConnection` in place of the engine.
  The package then opens its sessions on that connection, with savepoints for its transactions, and starts no dispatch of its own after a commit.
  The test's own sessions use the same connection with `join_transaction_mode="create_savepoint"`.
  The test commits or closes its session before it calls the test runner, since one connection serves one session at a time.

The worker run refuses a job scheduler that is built on a connection.
A test of the worker run itself, or of two processes at once, therefore needs a database whose changes are committed.

#### Stored examples of earlier releases

A test helper checks that the current models of a job definition still read what earlier releases stored.

- **What the author keeps.**
  For each release of the host app whose jobs may still be unfinished, the author keeps one example of the input and one of the saved state, as JSON files beside the tests.
  The test that checks them names the schema version with which the saved state was written.
  The author writes an example's file from a model's JSON form when a release changes the input or the saved state, and never changes the file afterwards.
  An example goes once no job of its release can be unfinished, or once the version is raised.

- **What the helper checks.**
  It takes the job definition, the files of the examples and that schema version, and raises an error that names the example in these cases:

  - The current model refuses the input or the saved state.
  - The schema version that the test names is not the current one.
  - An unknown field that the helper adds to each model in the saved state is gone after a save.

- **What a job iteration's own test adds.**
  The helper gives back the read state with the unknown fields that it added.
  A test that runs a job iteration on that state, through the package's check of [the next state](releases.md#changing-a-saved-state), fails when the job iteration builds its state anew or misspells a field.

- **What it cannot check.**
  It runs no older code, so it does not show that the release before reads what the current one writes.
  The rules for [changing a saved state](releases.md#changing-a-saved-state) cover that direction.

### Tests of the job scheduler

The tests run against PostgreSQL 18, on Python 3.11, the lowest version that the package supports, and on Python 3.14 ([dev-environment.md](../dev-environment.md#the-test-services)).
Because the job scheduler imports nothing from a host app's code, they use job definitions, tenants, resources and a usage guard made for the tests ([the boundary](index.md#the-boundary-of-the-job-scheduler)).

The job scheduler's own tests cover what crosses job definitions, each once the section it tests is due:

- The check for an earlier submitted job and the answers "accepted" and "declined" of a submit, with the caller's session and without one ([submit.md](submit.md)).
- The dispatcher with the usage guard's check and the pending reason ([fairness.md](fairness.md)).
- A stale worker's writes that change nothing ([locks.md](locks.md#holder-and-fencing-token)).
- The reserve and the settle around a job iteration, and the yield after a "not now" ([loop.md](loop.md#between-two-job-iterations)).
- A [commit step](loop.md#the-commit-step) that answers "go on", and an error that the step raises.
- The publishing hook, called in the transaction of each write of a watched submitted job ([observability.md](observability.md#progress)).
- The rescue of a killed worker's Procrastinate job, and each repair of the recovery task ([recovery.md](recovery.md)).
- The queue and the `priority` value of each sort of Procrastinate job ([queues-and-priorities.md](queues-and-priorities.md)).
- Each limit that ends a submitted job ([retries-and-limits.md](retries-and-limits.md)).
- A stop flag that is set during a job iteration ([stopping-and-cancellation.md](stopping-and-cancellation.md#a-worker-that-is-told-to-stop)).

#### Tests of further parts

> **Not built yet.**
> **Milestone:** `later`

The tests also cover:

- The other answers of a submit, and a "would supersede" answer that changes nothing ([submit.md](submit.md#further-answers)).
- The running-jobs and submitted-jobs limits, and the order of turns ([fairness.md](fairness.md)).
- Read and write locks, writers before new readers, the rule against deadlock, and each answer and each preset of the overlap rule for a second submitted job ([locks.md](locks.md)).
- A submitted job that holds a write lock: no voluntary yield, the permit kept only for a short wait, and the dispatch ahead of other entries ([locks.md](locks.md#a-submitted-job-that-holds-a-write-lock)).
- A [commit step](loop.md#the-commit-step):
  - Each of its other answers.
  - A cancel request set before it, for a step that records work already done, also in the last job iteration, and for one that does not.
  - A lock on a resource that the step made.
- A [start-over](workflows.md#starting-over):
  - One from a loop of job iterations, one from a single action and one after a join.
  - One with a cancel, one with a superseding submit and one with a `cancel_all`, each set before it and after it.
  - One with a Procrastinate job left from an earlier pass.
  - One with a worker that dies before its commit, and one with a worker that dies after it.
  - One of a job definition whose commit step always answers "start over", which ends at the limit on start-overs.
  - One at that limit with a cancel request, which ends as cancelled.
- A job iteration that is not idempotent: its marker, its retry after an error whose outcome is "no effect", the failed submitted job after an unknown outcome or a marker that recovery finds, and an outcome that the code calling the external service sets in place of the default ([loop.md](loop.md#job-iterations-that-are-not-idempotent)).
- A cancel request that comes first at every yield and in the recovery task ([stopping-and-cancellation.md](stopping-and-cancellation.md#cancellation)).
- A periodic task: its declaration, a tick that finds a fresh lease and ends, a stale lease that is taken over and whose old holder changes nothing, each handling of missed periods, each answer of its overlap rule, and a body that runs twice for one period and submits each due item once ([periodic-tasks.md](periodic-tasks.md)).
- A batch job that does not yield for a tick or a wake-up that waits for a worker slot ([queues-and-priorities.md](queues-and-priorities.md)).
- The join ([workflows.md](workflows.md)):
  - Done and failed inputs.
  - Zero inputs.
  - A lost child.
  - A submitted job that is cancelled while a worker runs a child, one that is cancelled while all its children wait, and one whose last running child dies after the cancel.
  - A child whose change may be only partly made under a cancel request, when the last child ends the submitted job and when the recovery task does, and one whose handler had answered "skip the input" before the request.
  - The running time of the children in the running time of the submitted job.
  - A failed input with each answer of the failed-input handler, the shipped default included.
- The [limit on waiting](retries-and-limits.md#the-limit-on-waiting):
  - For a pending submitted job and for a running one.
  - For a fan-out child that has finished a job iteration and for one that has finished none.
  - For a submitted job of a job definition that says "never", and for a child of one.

## Decisions

- [ITER-0003 — pytest for tests](../decisions/ITER-0003-pytest-for-tests.md)
- [ITER-0001 — Procrastinate as the job queue system](../decisions/ITER-0001-procrastinate-as-the-job-queue-system.md)

## References

- Sessions, a queued and finished Procrastinate job, and rollback on one connection with an outer transaction, and the error of two sessions at once: run with SQLAlchemy 2.1.10 and Procrastinate 3.12.0 on PostgreSQL 18 on 2026-12-29.
- Temporal's [continue-as-new page](https://github.com/temporalio/documentation/blob/main/docs/develop/python/workflows/continue-as-new.mdx), read on 2026-12-08: a test hook that lowers a limit so that tests reach the continuation quickly.

## See also

- [loop.md](loop.md) — the checkpoints, the slice and the saved state that the settings in tests shrink.
