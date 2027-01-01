---
title: The loop of job iterations
summary: How the job scheduler runs a submitted job as a loop of job iterations, and what it saves and decides between them.
layer: architecture
status: [implemented, specified]
milestone: first-release
priority: must
components: [jobs]
tags: [background-jobs, iterable-jobs]
code:
  - procrastinate_iteration.definitions
related:
  - behavior/jobs.md
  - architecture/jobs/interfaces.md
  - architecture/jobs/retries-and-limits.md
  - architecture/usage-guard.md
  - architecture/setup.md
  - architecture/jobs/fairness.md
  - architecture/jobs/locks.md
  - architecture/jobs/testing.md
  - architecture/jobs/submit.md
  - architecture/jobs/observability.md
  - architecture/jobs/recovery.md
  - architecture/decisions/ITER-0001-procrastinate-as-the-job-queue-system.md
  - architecture/migrations.md
  - architecture/jobs/stopping-and-cancellation.md
  - architecture/jobs/releases.md
---

# The loop of job iterations

A job definition's code does one job iteration of the work at a time, and the [job scheduler](index.md) runs the job iterations in a loop inside one Procrastinate job.
Between job iterations the loop looks whether it should stop or make room, and at checkpoints it saves the submitted job's state.
Every reason to stop is a value that the loop reads itself between two job iterations ([Between two job iterations](#between-two-job-iterations)).
To make room, the loop yields: it ends its Procrastinate job and puts the rest of the submitted job back on the waiting list.
A submitted job therefore survives a deploy, a killed worker and a long wait, and continues where its saved state says, unless a job iteration that is not idempotent was cut in the middle ([Job iterations that are not idempotent](#job-iterations-that-are-not-idempotent)).
Because a job iteration can run more than once, every job iteration declares whether it is idempotent, and one that is not is never run again blindly.
The pattern is the iterable, or resumable, job.

## Context and scope

The loop is part of the [job scheduler](index.md), and the author of a [job definition](index.md#terms) writes only the job iterations.
The loop of a [fan-out child](workflows.md#fan-out-and-join) follows the same rules with the child's own record in place of the job record: its saved state, marker and counters are the child's.
What happens to a failed job iteration is in [retries-and-limits.md](retries-and-limits.md).
Who runs after a yield is in [fairness.md](fairness.md).
A workflow stage that is a single action, such as an intersection, has no loop: it is one Procrastinate job that runs to its end.
How a loop stops for a worker that is told to stop or for a cancel request is in [stopping-and-cancellation.md](stopping-and-cancellation.md).
What must survive a release, the saved state's version included, is in [releases.md](releases.md).
The [external service](index.md#the-boundary-of-the-job-scheduler), the [tenant](index.md#the-boundary-of-the-job-scheduler) and the [usage guard](../usage-guard.md#the-interface) below are part of the job scheduler's interface to the [host app](../glossary.md).

## Requirements fulfilled

- [Progress](../../behavior/jobs.md#progress): [Checkpoints and the slice](#checkpoints-and-the-slice) and [The saved state](#the-saved-state).
- [How it ends](../../behavior/jobs.md#how-it-ends): [Checkpoints and the slice](#checkpoints-and-the-slice).
- [Pacing](../../behavior/jobs.md#pacing): [Between two job iterations](#between-two-job-iterations) and [Yields](#yields).
- [A stop of the worker](../../behavior/jobs.md#a-stop-of-the-worker): [Between two job iterations](#between-two-job-iterations) and [Yields](#yields).
- [After a crash](../../behavior/jobs.md#after-a-crash): [Checkpoints and the slice](#checkpoints-and-the-slice) and [The saved state](#the-saved-state).

### Further requirements

> **Not built yet.**
> **Milestone:** `later`

- [Other endings](../../behavior/jobs.md#other-endings): [Job iterations that are not idempotent](#job-iterations-that-are-not-idempotent), [Single actions](#single-actions) and [The commit step](#the-commit-step).
- [Turns](../../behavior/jobs.md#turns): [Between two job iterations](#between-two-job-iterations) and [Voluntary yields](#voluntary-yields).
- [Cancelling](../../behavior/jobs.md#cancelling): [What the loop asks at a checkpoint](#what-the-loop-asks-at-a-checkpoint), [The commit step](#the-commit-step) and [Yields](#yields).
- [One change to a resource at a time](../../behavior/jobs.md#one-change-to-a-resource-at-a-time): [Between two job iterations](#between-two-job-iterations).
- [The limit for other jobs](../../behavior/jobs.md#the-limit-for-other-jobs): [Checkpoints and the slice](#checkpoints-and-the-slice).

## Building blocks

### A job iteration

- **A job iteration is preferably one call to an external service.**
  A response with status 429 then means that the job iteration did nothing.
  A job iteration makes several calls only when the external service needs them together.
  When a later call of such a job iteration fails, the whole job iteration runs again from the same state, its earlier calls included.
  A job iteration that reports which phase it reached, and continues from it, comes with the milestone `later`.
- **A job iteration may run more than once.**
  Procrastinate jobs run at least once ([ITER-0001](../decisions/ITER-0001-procrastinate-as-the-job-queue-system.md#consequences)).
  A job iteration that fails is run again, and after a rescue the job iterations since the last checkpoint run again ([recovery.md](recovery.md)).
  A 5xx or a timeout may also come after the external service applied the write.
  [Idempotent job iterations](#idempotent-job-iterations) below says what this requires of each job iteration.
- **A job iteration returns a new state.**
  A job iteration gets the submitted job's state, its tenant, its input and a [call recorder](#the-call-recorder).
  It returns the next state as a new value, without changing the one it got.
  The loop [checks the unknown fields](releases.md#changing-a-saved-state), and saves the returned one.
- **A longest job iteration time.**
  A job iteration, with the timeouts of its calls, fits inside the longest job iteration time, which is a setting.
  The loop runs each job iteration under an asyncio timeout of that length, because Procrastinate has no time limit per Procrastinate job.
  A job iteration that runs over gets an asyncio cancellation in the middle of whatever it awaits, and its code lets the cancellation through.
  The loop then handles the overrun as a [temporary error](retries-and-limits.md#typed-errors) whose outcome is "unknown", and settles the job iteration like any failed one.
  The existing rules therefore apply unchanged: an idempotent job iteration is retried and counts toward the [limit on temporary errors](retries-and-limits.md#limits-on-a-submitted-job), and one that is [not idempotent](#job-iterations-that-are-not-idempotent) ends the submitted job as failed.
  A hung call thus never keeps a worker slot, or a latency-sensitive job, busy with no end.
- **A longest single run time for Procrastinate jobs without a loop.**
  A [tick of a periodic task](periodic-tasks.md#a-tick) and a workflow's [single action](workflows.md#stages) have no job iterations.
  The **longest single run time**, a setting larger than the longest job iteration time, bounds them instead, because a single action such as an intersection may rightly take longer than one job iteration.
  Past it, the job scheduler cuts them as the loop cuts an overrunning job iteration: an asyncio cancellation, handled as a temporary error whose outcome is "unknown".
- **Short turns on the event loop.**
  A job iteration must not block the worker's event loop for long.
  Procrastinate's worker heartbeat runs in the same event loop, and a worker whose heartbeat stops for too long counts as stalled ([recovery.md](recovery.md#operational-notes)).
  Procrastinate 3.12.0's [`worker.py`](https://github.com/procrastinate-org/procrastinate/blob/3.12.0/procrastinate/worker.py#L517-L526) shows the heartbeat as a task of the worker's event loop (checked 2026-12-10).
  An event loop that is blocked for longer gets Procrastinate jobs that still run rescued, and it also delays the timeout above, which only fires when the event loop runs again.
  The same holds for a [single action](#context-and-scope) and for the [body of a periodic task](periodic-tasks.md#the-body).
  How a job definition or a body keeps heavy work off the event loop, such as with a thread or a process pool, is its own choice.
- **Nothing costly before the first job iteration.**
  Whatever a Procrastinate job does before its first job iteration runs again on every continuation.
  It therefore makes no call to an external service and reserves nothing with the usage guard, and a result that later job iterations need goes into the state.

### Idempotent job iterations

A job iteration is **idempotent** when running it twice leaves the same result as running it once.

- **Every job iteration declares whether it is idempotent.**
  The declaration is made explicitly when the job iteration is defined, and there is no default.
  The job scheduler's code chooses how it is expressed and under what names.
  In the first release, registering a job definition with a job iteration that is not idempotent raises an error at the start of the process, and so does registering one of the kind [batch job](queues-and-priorities.md#batch-jobs-and-latency-sensitive-jobs).
  Both come with the milestone `later`.
  Registering also refuses a job iteration that a subclass overrides without a declaration of its own.

- **The author answers for the declaration.**
  No automated check finds out whether a job iteration really is idempotent.
  Each job definition's design doc says, for each idempotent job iteration that writes, how it is made so.

- **The usual ways to make a write idempotent:**

  - Replace rather than add, such as replacing a document's rows instead of appending them.
  - Check before adding, such as reading the document's length or its [change marker](../glossary.md) before an append.
  - Write to a key rather than add a row, such as an upsert of the stored copy of a document.
  - Write with a version, as in optimistic concurrency control.
    The write names the version it expects, and the service applies it only if that version still holds, so a repeated write is refused instead of applied twice.

- **An idempotent job iteration is run again freely.**
  It is retried after a failure, and it runs again after a rescue, as any job iteration since the last checkpoint does.

#### Job iterations that are not idempotent

> **Not built yet.**
> **Milestone:** `later`

A job iteration that is not idempotent is allowed, and the loop never runs it again when its write may have happened.

- **The marker.**
  Before such a job iteration runs, the loop makes a checkpoint that also records in the job record that job iteration K is running and is not idempotent.
  After the job iteration has finished, the loop makes a checkpoint that saves its result and clears the marker in the same write.
- **A failure that proves nothing was written.**
  When the outcome of the [typed error](retries-and-limits.md#typed-errors) is "no effect", the job iteration is retried as usual.
  The yield clears the marker, and the next run records it again.
- **A failure whose outcome is unknown.**
  When the outcome of the typed error is "unknown", whatever its type, or when the job iteration raised an unexpected error, the submitted job's status becomes `failed`.
  The reason says that a change may have been only partly made.
- **A marker found by recovery.**
  A rescue, or the repair of a submitted job without a Procrastinate job, that finds the marker set ends it the same way ([recovery.md](recovery.md)).
  This covers a worker killed in the middle of the job iteration, and a Procrastinate job aborted at the end of the graceful timeout.
- **In a fan-out child.**
  An unknown outcome, or a marker that recovery finds, in a [fan-out child](workflows.md#fan-out-and-join) marks the child's input as failed with the same reason.
  The job definition's [failed-input handler](workflows.md#a-failed-input) then decides what the failed input means for the submitted job, except [under a cancel request](stopping-and-cancellation.md#the-status-after-the-last-child).

#### Single actions

> **Not built yet.**
> **Milestone:** `later`

A workflow's [single action](workflows.md#stages) has no job iterations, but it can run more than once in the same ways: after a failure, after a rescue, or after a cut at the longest single run time or at the end of the graceful timeout.

- **Every single action declares whether it is idempotent**, explicitly and with no default, as a job iteration does.
  The author answers for the declaration in the same way, in the job definition's design doc.
- **The same rules apply.**
  An idempotent single action is run again freely.
  Before a single action that is not idempotent runs, the job scheduler records the marker in the job record, and clears it with the checkpoint that saves the single action's result.
  A failure whose outcome is "no effect" is retried.
  A cut, an unknown outcome, an unexpected error, or a marker that recovery finds ends the submitted job as failed, with the reason that a change may have been only partly made.
- **A single action that calls an external service** gives its usage items, and the job scheduler reserves before it starts and settles after it, as for a [job iteration](#between-two-job-iterations).
  On "not now" the single action does not start, and the submitted job is put back until the retry time of the answer, as by a forced [yield](#yields).

### Checkpoints and the slice

In the first release, a checkpoint only saves, and the loop takes no locks and runs no single actions.
What the loop asks at a checkpoint and the slice come with the milestone `later`, as [What the loop asks at a checkpoint](#what-the-loop-asks-at-a-checkpoint) and [The slice](#the-slice) say.

- **Checkpoints.**
  A **checkpoint** comes once N job iterations or T seconds have passed since the last one, whichever comes first, and not after every job iteration.
  N and T are settings.
  At every checkpoint the loop saves the submitted job's state and its [progress summary](observability.md#progress) in the job record, in one write, whether it yields or not.
  The same write adds to the [running time](retries-and-limits.md#the-running-time-limit).
  Once the [limit on waiting](retries-and-limits.md#the-limit-on-waiting) is built, which has the milestone `later`, it also sets the time of the last progress when a job iteration or a single action has finished since the last such write.
  The loop applies the running time limit at each checkpoint, and when a Procrastinate job begins.
  A submitted job that never yields therefore loses at most the job iterations since its last checkpoint when its worker is killed.
  The loop also makes a checkpoint out of turn after the job iteration that ends a read or a submitted job's writes to a resource, and that checkpoint releases the lock ([locks.md](locks.md#release)).
  It makes one as well after a job iteration that returns a [commit step](#the-commit-step).

#### What the loop asks at a checkpoint

> **Not built yet.**
> **Milestone:** `later`

The loop asks the job scheduler these questions:

- Does the submitted job have a cancel request?
- Does a latency-sensitive job that has its permit wait for a worker slot?
  The loop asks this only when the submitted job's worker also serves the queue of that latency-sensitive job ([queues-and-priorities.md](queues-and-priorities.md#batch-jobs-and-latency-sensitive-jobs)).
- Does [another tenant's batch work wait](fairness.md#the-running-jobs-limits)?
  The loop asks this only for a batch job.

The questions about a waiting latency-sensitive job and another tenant's waiting batch work are the **signs that other work waits**.
Both are signs of tenants' work: a system Procrastinate job is no sign, and no submitted job yields for one ([queues-and-priorities.md](queues-and-priorities.md)).
The job scheduler answers from the job records, the permits and the waiting list, which are rows of its own.
It does not query Procrastinate's tables and does not ask the usage guard.

#### The slice

> **Not built yet.**
> **Milestone:** `later`

A submitted job's **slice** ends when it has run S job iterations or used D seconds in this Procrastinate job, whichever comes first.
S and D are settings.
A batch job that has used its slice yields at its next checkpoint while [another tenant's batch work waits](fairness.md#the-running-jobs-limits).
A submitted job that holds a write lock does not yield for its slice ([locks.md](locks.md#a-submitted-job-that-holds-a-write-lock)).

### The commit step

A job iteration or a single action may return a **commit step** with its new state: code of the job definition that the job scheduler runs inside the transaction of a checkpoint or of an ending.
It lets a job definition read and write the host app's own records in the same transaction as the saved state or the terminal status.
"Commit step" is a term of this design, and does not prescribe a name or a form in the code.
In the first release, a commit step answers only "go on".
These come with the milestone `later`: the answer "start over", the locks that a step names, the rule that a cancel request comes first, and the mark for work already done.

- **Which transaction.**
  The job scheduler makes a checkpoint at once, out of turn, and runs the step in its transaction before the state is saved.
  When the job iteration or single action is the submitted job's last, the transaction is the one that sets the terminal status.
  Either transaction first locks the row of the job record, in the first release too.
  The step gets the session of that transaction, and what it writes on that session commits with the checkpoint or the ending.
  What code that gets a session may do with it is in [Sessions and transactions](../setup.md#sessions-and-transactions).

- **What it may do.**
  It reads and writes the host app's own records on the session it gets, and may lock their rows.
  It may name [locks](locks.md#taking-locks) to take in the transaction, only on resources that the step itself made, so they are always free.
  It calls no external service, only reads and writes rows, and computes nothing that the job iteration could have computed before it.
  It can run more than once in one process, such as after [an error of the publishing hook](observability.md#progress) in an ending.
  So it changes nothing outside its transaction, such as a value in memory.

- **How long it may take.**
  A commit step has a timeout of its own, as long as the [longest job iteration time](#a-job-iteration), and running over it is handled as an overrun of the job iteration.

- **Its answers.**

  - **"Go on"**: the job scheduler saves the state together with what the step wrote, and after the last job iteration or single action it also sets the terminal status.
  - **"Start over"**: the submitted job [starts over](workflows.md#starting-over) in the same transaction, and the state is not saved.
    A submitted job that has reached the [limit on start-overs](retries-and-limits.md#the-limits-on-rate-limited-waiting-time-and-on-start-overs) ends as failed instead.
    A step that gives this answer writes nothing.
    Only a job definition whose design doc says so may give it.

- **A cancel request comes first.**
  Under its lock on the job record, the transaction reads the cancel request before the step runs.
  When one is set, the step does not run, and the submitted job stops as it does [after any cancel request](stopping-and-cancellation.md#cancellation).
  The exception is a step that the job definition marks as one that **records work already done**, such as a thing it has just created in an external service.
  Such a step also runs under a cancel request and never answers "start over", and the submitted job stops right after the step's transaction.
  When it belongs to the submitted job's last job iteration or single action, the submitted job ends as `succeeded`, since all its work is done.
  So each job definition that changes something in an external service ends with a commit step marked this way, and a job whose last change was made shows as done also under a cancel ([Cancelling](../../behavior/jobs.md#cancelling)).
  The reason for the exception is that a cancel undoes nothing in the external service, so without the record the host app would not know of what is there, and a later submitted job would create it a second time.
  A cancel that comes later waits for the transaction, and finds what it committed.

- **An error before the commit.**
  A job iteration or single action that returned a commit step is finished only once the step's transaction has committed.
  Any error that comes before rolls the transaction back, and is handled like the same error raised by the job iteration or single action, except an error of the publishing hook or of the count of done work, which is handled as [observability.md](observability.md#progress) says.
  A retry runs that job iteration or single action again, so the step's writes are not lost.

- **A commit whose result is not known,** such as after a broken connection: the loop reads the job record again to see whether the transaction was committed, so the step is not run a second time after its writes were saved.
  When it cannot read the job record, it writes nothing more, and the [recovery task](recovery.md#the-recovery-task) goes on from what was saved.

- **A stale worker** commits nothing, the step's own writes included, since the transaction carries the worker's [fencing token](locks.md#holder-and-fencing-token).

- **A fan-out child** may return a commit step, and its step never answers "start over".

### The saved state

- **Typed.**
  Each job definition's state is a typed model that validates its values and [keeps unknown fields](releases.md#the-base-models).
  Its schema version is covered in [releases.md](releases.md#the-saved-states-version).
- **Dumped and loaded at every checkpoint.**
  At every checkpoint the loop writes the state to its stored form and reads it back, and it goes on with the value it read.
  A state that cannot be stored, at a checkpoint or at a yield, is handled as [One retry mechanism](retries-and-limits.md#one-retry-mechanism) says.
  The state is also written and read back in tests, so a value that does not survive the stored form fails in a test and not after a continuation.
- **Saved at the end too.**
  The last job iteration returns the submitted job's final state.
  The ending saves it, with the [progress summary](observability.md#progress), in the transaction that sets the terminal status.
- **Made at the submit.**
  The first state comes from the input ([submit.md](submit.md#the-input-and-the-first-state)).
- **Settings frozen at the submit.**
  A setting that shapes how the submitted job steps through its items, such as a page size that a cursor depends on, is copied into the first state.
  A deploy that changes the setting does not make a running submitted job skip or repeat work.
- **Not printed.**
  Logs and progress messages never contain the saved state, because an external service's page token in it is treated like personal data.

### Cursors

A cursor names the last finished item by a stable ID or by the external service's own page token, and never by an offset.
This holds for submitted jobs that read as well as for those that write.
A job definition may state an exception in its design doc, together with what the exception costs.
An example is an external service that gives a list only by offset: an entry that is added or removed during the read can then make the job miss an entry or read one twice.
Each job definition's design doc says what the submitted job does when the external service rejects the cursor or the token has expired, such as a new scan that skips the items already done.

## Runtime

### Between two job iterations

The loop itself decides between two job iterations whether the next job iteration runs.
No signal, cancel request or other submitted job stops a job iteration that has started.
Only the timeout at the [longest job iteration time](#a-job-iteration) and Procrastinate's abort at the end of the graceful timeout cut one ([A worker that is told to stop](stopping-and-cancellation.md#a-worker-that-is-told-to-stop)).

In the first release, the loop takes no lock here, adds up no charged cost and reads nothing from the database at a checkpoint.
All of these come with the milestone `later`.

- **After every job iteration** the loop reads the worker's [stop flag](stopping-and-cancellation.md#a-worker-that-is-told-to-stop), which is a value in the worker's memory.
- **Before every job iteration that calls an external service** the loop calls the usage guard's `reserve` operation with the job iteration's usage items, which the job definition gives from the submitted job's state and input ([usage-guard.md](../usage-guard.md#the-calls)).
  On "go" the job iteration runs.
  On "not now" the loop yields, and the rest of the submitted job waits until the retry time of the answer.
- **After every job iteration that calls an external service** the loop calls `settle` with the reservation and the actual items, which the [call recorder](#the-call-recorder) holds.
  It settles a failed job iteration too, before it handles the error.
  It adds the charged cost that `settle` returns to the tenant's [decayed usage](fairness.md#the-order-of-turns).
- **The usage guard's operations `reserve`, `settle` and `report` run outside any transaction of the package.**
  The loop calls `reserve` before the job iteration, and `settle` or `report` after it and before the transaction of its checkpoint.
  The reason is in [The usage guard's calls](../setup.md#the-usage-guards-calls).
- **When Procrastinate aborts the Procrastinate job** in the middle of a job iteration, the loop still settles or reports what was noted, for at most 3 seconds, a fixed value, and then lets the cancellation through.
  A reservation that comes back while the abort is under way is settled with an empty list of actual items, since no call went out, so nothing is charged.
- **A job iteration that calls no external service** has no usage items, and the loop neither reserves nor settles for it.
  When a job iteration without usage items has noted calls all the same, the loop hands them to the usage guard's `report` operation, also when the job iteration failed.
- **Before a job iteration that starts a read or makes the submitted job's first write to a resource** the loop takes the lock that the job iteration needs ([locks.md](locks.md#taking-locks)).
- **At every checkpoint** the loop reads what needs the database: the submitted job's cancel request and the [signs that other work waits](#what-the-loop-asks-at-a-checkpoint).

### The call recorder

Each job iteration gets a **call recorder** and notes each of its calls to an external service there: the operation right before the call goes out, and, when the call fails, how it failed.
The code that calls the external service turns the service's own error into a [typed error](retries-and-limits.md#typed-errors) before the call recorder sees it, and the call recorder notes that error.
The loop settles what is noted, so the calls of a job iteration that raises or is cut are known too.
What the loop settles for a failed or cut call:

- **A typed error:** the call with that error.
- **Any other exception, or a cancellation other than the loop's own cut:** a call with an unknown result.
- **A call still open when the loop cuts the job iteration** at the [longest job iteration time](#a-job-iteration): the call with a temporary error whose outcome is "unknown".
- **No call noted by a job iteration that raised or was cut:** the reservation [without actual items](../usage-guard.md#reservations).

### Yields

To yield, the loop saves the submitted job's state after its last finished job iteration, puts the rest of it at the back of its tenant's waiting list and ends its Procrastinate job.
The submitted job is then pending again.
The Procrastinate job's permit is released in the same transaction, unless the submitted job holds a write lock and its wait is short ([locks.md](locks.md#a-submitted-job-that-holds-a-write-lock)), and its locks stay held.
The saved state always points behind the last finished job iteration, so the continuation starts with the job iteration after it and skips none.
A yield that has to wait sets the time before which the entry is not dispatched, and defers the tenant's [wake-up](fairness.md#the-dispatcher) for that time in the same transaction, unless an earlier one is pending.

The worker then writes the end of the Procrastinate job in Procrastinate, as after every Procrastinate job.
It tries a failed write up to 3 more times, after waits of 0.5, 1 and 2 seconds, since the recovery task does not look for an unfinished Procrastinate job of a live worker.

A **forced yield** is one the submitted job cannot avoid, and the loop makes it in these cases:

- The usage guard answers "not now" to the reserve of the next job iteration.
- The next job iteration needs a lock that is not free ([locks.md](locks.md#waiting-for-a-lock)).
- A call failed with a rate-limited or temporary error, or a job iteration raised an unexpected error, unless the job iteration is [not idempotent](#job-iterations-that-are-not-idempotent) and its outcome is unknown ([retries-and-limits.md](retries-and-limits.md)).
- The worker is told to stop.

A commit step that answers "start over" also ends the Procrastinate job, as [Starting over](workflows.md#starting-over) says.

When nothing competes with the submitted job, the loop makes only forced yields, and in the first release it makes no others.
A submitted job that meets none of their cases is one Procrastinate job from its first job iteration to its last.

A yield is not a failure: it uses no retry attempt, and the logs keep it apart from failures ([observability.md](observability.md)).

**A cancel request comes first at every yield**, whatever the reason for the yield.
The transaction of the yield locks the row of the job record and reads its cancel request.
When one is set, the submitted job does not go back to the waiting list, and stops as it does [after any cancel request](stopping-and-cancellation.md#cancellation).
It comes with the milestone `later`.

#### Voluntary yields

> **Not built yet.**
> **Milestone:** `later`

A **voluntary yield** makes room for other tenants' work or for latency-sensitive work, and the loop makes it only in these cases:

- The submitted job is a batch job and has used its slice while another tenant's batch work waits.
- A latency-sensitive job waits for a worker slot, and the submitted job is a batch job, which hands its worker slot over and keeps its read locks.

A submitted job that holds a write lock makes no voluntary yield, and after a forced yield it is dispatched first.
It keeps its permit only for a short wait ([locks.md](locks.md#a-submitted-job-that-holds-a-write-lock)).

## Settings and limits

The names and defaults of the settings that the first release reads are in [setup.md](../setup.md#settings-and-limits).

- **The longest job iteration time**: the timeout of each job iteration, read by the loop ([A job iteration](#a-job-iteration)).
- **The longest single run time**: larger than the longest job iteration time, the timeout of a tick and of a single action ([A job iteration](#a-job-iteration)).
- **The checkpoint interval**, N job iterations or T seconds: read by the loop after each job iteration ([Checkpoints and the slice](#checkpoints-and-the-slice)).

### Further settings

> **Not built yet.**
> **Milestone:** `later`

- **The slice**, S job iterations or D seconds: read at each checkpoint ([The slice](#the-slice)).

## Decisions

- [ITER-0001 — Procrastinate as the job queue system](../decisions/ITER-0001-procrastinate-as-the-job-queue-system.md)
- [ITER-0004 — Pydantic models for inputs and saved states](../decisions/ITER-0004-pydantic-for-inputs-and-saved-states.md)

## References

All were read on 2026-12-08.

- Shopify's job-iteration for Ruby, [how iteration works](https://github.com/Shopify/job-iteration/blob/v1.20.0/guides/iteration-how-it-works.md) and its [best practices](https://github.com/Shopify/job-iteration/blob/v1.20.0/guides/best-practices.md): one item per job iteration and a longest job iteration time.
  Its [guide to custom enumerators](https://github.com/Shopify/job-iteration/blob/v1.20.0/guides/custom-enumerator.md) gives the cursor rules.
- Rails' [Active Job continuations](https://github.com/rails/rails/blob/v8.1.4.1/activejob/lib/active_job/continuation.rb): checkpoints more often than the shutdown timeout, and code outside a step that runs again on every continuation.
- Sidekiq's [iterable jobs](https://github.com/sidekiq/sidekiq/wiki/Iteration): the state saved on a timer.

## See also

- [stopping-and-cancellation.md](stopping-and-cancellation.md) — how the loop stops for a worker that is told to stop and for a cancel request.
- [releases.md](releases.md) — the saved state's version, retired and renamed job definitions, and inputs across releases.
- [testing.md](testing.md) — the settings that let tests reach checkpoints and yields quickly.
- [interfaces.md](interfaces.md#what-a-job-definition-supplies) — everything a job definition gives the job scheduler.
