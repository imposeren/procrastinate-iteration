---
title: How jobs run
summary: What a host app gets when it runs its long work as jobs of this package, in plain words.
layer: behavior
status: [implemented, specified]
milestone: first-release
priority: must
components: [jobs, usage-guard]
tags: [jobs]
related:
  - behavior/glossary.md
  - architecture/usage-guard.md
  - architecture/jobs/index.md
  - architecture/jobs/submit.md
  - architecture/jobs/job-record.md
  - architecture/jobs/interfaces.md
  - architecture/jobs/queues-and-priorities.md
  - architecture/jobs/fairness.md
  - architecture/jobs/locks.md
  - architecture/jobs/retries-and-limits.md
  - architecture/jobs/stopping-and-cancellation.md
  - architecture/jobs/loop.md
  - architecture/jobs/observability.md
  - architecture/jobs/periodic-tasks.md
  - architecture/jobs/recovery.md
  - architecture/jobs/releases.md
  - architecture/jobs/schedules.md
  - architecture/jobs/workflows.md
---

# How jobs run

A **job** is long work that a host app hands over to be done in the background, such as fetching a long list from another company's service.
The job runs in small steps, such as one page of that list at a time, and saves how far it got, so it can stop at any time and go on later from there.
It shows its progress, keeps to the other service's limits, survives a crash, and always ends with a result that the host app can read.

## What it does

The **host app** is the app that uses this package, and not a server.
Whoever runs the host app is called its **operator** here.
The **worker** is the program of the host app that runs its jobs in the background, apart from the program that a person talks to, such as a web server.
An **external service** is anything outside the host app that a job calls, such as another company's web API.
A **tenant** is the one whose work a job does, such as one user or one customer of the host app.
A **resource** is one thing that jobs read or change, such as one document.
A **step** is one small part of a job, such as fetching one page of a list.

The host app describes each kind of job once, and then starts jobs of that kind.
For each kind it says whether a person waits for the result on a screen, and whether a person watches the progress live.
The two are separate choices.
What a person sees of a job, and in which words, is the host app's own.

## Rules and limits

### Progress

The package keeps track of how far each job got.
For a job that a person watches, it also tells the host app of each saved change, so that the host app can show the progress live.

### What a waiting job waits for

For a job that waits, the package keeps one short reason once it has found one, such as that it waits for the time of its next try.
The reason is for the host app and its operator, and is not worded for the people who use the host app.

### Job history

> **Not built yet.**
> **Milestone:** `later`

The host app can show each tenant a history of the jobs of the kinds that it picks, with how each ended.
A finished job stays in the history for a limited time, which may differ by how it ended.

### How it ends

Each job ends as succeeded or as failed.
The host app can read which of the two it is, and for a failed job the reason.
A job ends as failed in these cases:

- Its calls to the external service keep failing.
- The worker is killed again and again while it runs the job, or the job is started again and again without finishing a step.
- It runs longer than its kind of job allows.
  Only the time in which a worker runs it counts, and no time that it waits.
- It meets something that can never be done, such as a change to a document that was deleted.
- A new version of the host app cannot read what the job saved, as [Work across a new version of the host app](#work-across-a-new-version-of-the-host-app) says.
- It waits longer than allowed, as [Waiting too long](#waiting-too-long) says.

#### Other endings

> **Not built yet.**
> **Milestone:** `later`

- A job that was [cancelled](#cancelling) ends as cancelled.
- A job that the host app started on its own, with no person asking for it at that moment, can be refused before it runs, as [Cost of the work](#cost-of-the-work) and [A limit on waiting jobs](#a-limit-on-waiting-jobs) say.
- A job that broke off in the middle of a change that cannot safely be repeated ends as failed.
  The reason then says that the change may have been only partly made.
- A job that had to begin its work again from the start too many times, because the data that it works from kept changing, ends as failed.
  A job may begin again ten times, unless the host app sets another number.
- A kind of job may skip an item that can never be done, and go on with the rest.

### Pacing

Before each step for which the host app has said which calls to external services it will make, the package asks code of the host app whether they may go out now.
That code answers "go", or "not now" with a time.
After a "not now" the job waits until that time, and other jobs go on meanwhile.
The calls of any other step go out unasked, and the package tells the host app's code of them afterwards.
A call that fails for a reason that may pass, such as a lost connection, is tried again after a delay that grows with each failure.
When the external service itself says how long to wait, the job waits that long.

#### Jobs that nobody waits for

> **Not built yet.**
> **Milestone:** `later`

A kind of job may also be one whose result no person waits for on a screen, such as a nightly import.
Jobs that a person waits for go ahead of such jobs.
Until this is built, a host app can describe only kinds of job that a person waits for.

### Turns

> **Not built yet.**
> **Milestone:** `later`

When several tenants have jobs, they take turns.
The next turn goes to the tenant whose jobs have used the external services least lately.
A job that has waited long moves ahead, so nobody's job waits forever.

### Cost of the work

> **Not built yet.**
> **Milestone:** `later`

An external service may give a fixed amount of use, such as an amount per day, and a host app may give each tenant such an amount too.
A job that costs more than is left is handled this way:

- When a person starts it, the job is not started yet, and the host app gets the cost, so that it can ask the person first.
  When the host app's rules forbid going over, the job is refused.
- When the host app starts it on its own, it is refused.

A service that only limits how fast it is called never makes a job ask or be refused for its cost.

### A limit on waiting jobs

> **Not built yet.**
> **Milestone:** `later`

Each tenant can have only a limited number of jobs waiting at a time.
Jobs that a person waits for on a screen have a limit of their own, so a long list of other jobs never blocks them.
At the limit, a new job is refused at once.

### Cancelling

> **Not built yet.**
> **Milestone:** `later`

The host app can cancel any job, while it waits and while it runs, and all jobs of one tenant at once, such as before it deletes the tenant.
Which jobs a person may cancel is the host app's to decide.
A running job stops within a few steps, and what it did before it stopped stays done.
These cancelled jobs end in another way:

- A job that had already made its last change ends as succeeded.
- A job that broke off in the middle of a change that cannot safely be repeated ends as failed, and the reason says that the change may have been only partly made.

### One change to a resource at a time

> **Not built yet.**
> **Milestone:** `later`

While a job changes a resource, any other job that reads or changes that resource waits.
Several jobs can read a resource at the same time, and a change waits until they are done.
The rule also holds between jobs of different tenants.

### Starting the same work again

The host app may start a job while an earlier job of the same kind on the same thing, for the same tenant, has not ended.
The "thing" is what the host app names for each job, such as the list to import.
The new job is then declined, which means that it is not started and leaves no record, and the host app learns which earlier job is still under way.

#### Replacing the earlier job, or running both

> **Not built yet.**
> **Milestone:** `later`

A kind of job may choose one of these other rules:

- The new job replaces the earlier one, which is cancelled.
- Both run, and their changes to one resource take turns.

A kind of job may also decide between these rules by whether the new job has the same input as the earlier one.

### Asking before replacing

> **Not built yet.**
> **Milestone:** `later`

A new job replaces an earlier one only when the host app allows it for that start.
Without that, the host app is told that the new job would replace an earlier one, and nothing changes.
So the host app can ask the person first and then start the job again.
The package then decides anew, since the earlier job may have ended in the meantime.

### An external service with problems

The host app can pause all calls to an external service that keeps failing or that asks for a break.
It does so by answering "not now" when the package asks, as [Pacing](#pacing) says.
Jobs that need the service then wait, and go on by themselves after the pause.
A pause alone makes no job fail, and only a wait beyond [Waiting too long](#waiting-too-long) does.

### Waiting too long

A job that a person waits for on a screen has a time limit of ten minutes, unless the host app sets another.
The time counts from the moment the host app started the job, which is when the person asked for it.
Once that time has passed, the job ends as failed if it waits and does not run, also when it never got to run.
The reason is that it waited too long.

#### The limit for other jobs

> **Not built yet.**
> **Milestone:** `later`

Every other job may wait only for a limited time without getting further.
Finishing a step counts as getting further, and a failed call that is tried again does not.
The limit is three days, unless the host app sets another.
A kind of job may have a limit of its own, or none.

### A stop of the worker

When the operator stops the worker, such as for an update, each running job finishes its current step, saves how far it got and waits.
It goes on when a worker runs again.

### After a crash

When a worker is killed in the middle of a job, such as by a crash of its machine, the package finds the job.
The job goes on by itself from the last point that it saved, within a few minutes once a worker runs again.
It may repeat the steps since that point, so the host app writes each step so that running it twice does no harm.
A job whose worker is killed again and again ends as failed.

### Work across a new version of the host app

Jobs that wait or run while the host app is updated go on in the new version.
They also go on when the host app returns to the version before.
The host app keeps a few rules for this when it changes a kind of job, such as that a new field of the job's input has a default ([jobs across releases](../architecture/jobs/releases.md)).
A change that breaks these rules, such as one that gives a saved value another meaning, ends the unfinished jobs of that kind as failed.

### Schedules

> **Not built yet.**
> **Milestone:** `later`

The people who use a host app can have it start a job at set times, such as every night at 03:00.

- **The times are local times,** in the time zone that is set with the schedule.
  A time that does not exist on the day the clocks go forward runs at the first time after it, and a time that comes twice runs once.
- **Missed times are not made up one by one.**
  When a schedule missed one or more times while no worker ran, it runs once, and then goes on at its next time.
- **A schedule never replaces work.**
  When an earlier job on the same thing has not ended, that time is skipped.
- **A schedule can be disabled,** and keeps its times until it is enabled again or removed.
  A schedule that the package can no longer read is disabled with that reason, and has to be set again.
- **How often a schedule may run, and how many a tenant may have,** is the host app's to limit.

## What it does not do

- It shows nothing on a screen and sends no notification.
  The host app does both, from what the package tells it.
- It does not decide what a call to an external service costs, nor when such a service is paused.
  The host app does, and the package asks it.
- It does not undo what a failed job did before it ended.

## See also

- [The job scheduler](../architecture/jobs/index.md) — how the package keeps these rules.
- [The usage guard's interface](../architecture/usage-guard.md) — how the package asks whether a call may go out now.
- [Setting the package up](../architecture/setup.md) — what a host app passes in, and which values it can set.
