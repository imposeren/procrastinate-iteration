---
title: Progress, endings and logs of submitted jobs
summary: "What submitted jobs report while they run and when they end: progress, end causes, errors and log lines."
layer: architecture
status: [implemented, specified]
milestone: first-release
priority: must
components: [jobs]
tags: [background-jobs, observability]
code:
  - procrastinate_iteration.publishing
  - procrastinate_iteration.job_context
  - procrastinate_iteration.submitted_jobs
related:
  - behavior/jobs.md
  - architecture/jobs/job-record.md
  - architecture/jobs/loop.md
  - architecture/jobs/recovery.md
  - architecture/jobs/retries-and-limits.md
  - architecture/jobs/submit.md
  - architecture/jobs/workflows.md
  - architecture/decisions/ITER-0001-procrastinate-as-the-job-queue-system.md
  - architecture/jobs/stopping-and-cancellation.md
  - architecture/jobs/releases.md
  - architecture/setup.md
---

# Progress, endings and logs of submitted jobs

Every submitted job keeps a small progress summary in its job record, whether a person watches it or not.
For a submitted job that a person watches, the job scheduler also tells the [host app](../glossary.md) of each change.
When a submitted job gets a terminal status, its job record keeps the end cause in the job scheduler's own terms.
A job definition handles the endings it meets in its own code, and the job scheduler calls its scheduler-ending hook for every ending that no code of the job definition sees.
The logs treat a yield as normal work and not as a failure, so the failures they show stay true.
They also show what goes wrong quietly, such as a slow job iteration or a write lock held too long.

## Context and scope

The [job scheduler](index.md) writes progress and logs for every job definition, and a job definition adds only what its job iterations know.
The publishing of progress and the scheduler-ending hook are part of the job scheduler's [interface to the host app](index.md#the-boundary-of-the-job-scheduler).
The host app may supply the publishing hook, which tells it of each change of a watched submitted job, and a scheduler-ending handler, which the scheduler-ending hook calls by default.
The job scheduler words nothing that a person sees: the host app turns end causes into what people see.
Other docs own the rest:

- Which submitted jobs are watched, and what a person sees of their progress and of their end, is the host app's to decide.
- How a job definition handles its endings, what it writes, such as a notification, and its words are in that job definition's design doc.
- How log lines leave the process is the host app's own logging configuration.
- The logs of budgets and of an external service with problems are the [usage guard](../usage-guard.md)'s.
- How a screen gets the current job states again after a lost connection, and what it shows meanwhile, is the host app's to design.
- How a published change reaches a screen is the host app's, behind the hook that it passes in.

No decision of the job scheduler reads a metric: its decisions read its own state, such as the decayed usage, the permits, the submitted jobs and the pending reasons.
These docs therefore name no metrics: which metrics are recorded, and with which tool, is the host app's choice.

## Requirements fulfilled

- [Progress](../../behavior/jobs.md#progress): [Progress](#progress).
- [How it ends](../../behavior/jobs.md#how-it-ends): [The end cause](#the-end-cause) and [The endings](#the-endings).

### Further requirements

> **Not built yet.**
> **Milestone:** `later`

- [Job history](../../behavior/jobs.md#job-history): [The end cause](#the-end-cause) and [The scheduler-ending hook](#the-scheduler-ending-hook).
- [Other endings](../../behavior/jobs.md#other-endings): [The end cause](#the-end-cause) and [The endings](#the-endings).

## Building blocks

### Progress

- **A progress summary in every job record.**
  Every job record keeps a small progress summary, watched or not:

  - The number of job iterations finished.
  - The number of Procrastinate jobs the submitted job has had so far.
  - The time of the last checkpoint.
  - Optionally, a count of done work in the job definition's own units, such as records or pages, with a total only when the job definition knows it.

  The summary is emptied when a submitted job [starts over](workflows.md#starting-over).
  Many submitted jobs do not know how much they have left, so a job definition may report the count alone, or nothing beyond the job iterations.
  The loop writes the summary in the same write as the saved state, so it costs no write of its own.
  It does so at a checkpoint ([loop.md](loop.md#checkpoints-and-the-slice)), at a yield and at the ending that follows the last job iteration.
  The job definition gives the count of done work from the state that this write saves and from the input.
  The submit does not ask for the count, so a submitted job has none before the first such write.

- **Live only for watched submitted jobs.**
  For a watched submitted job, the job scheduler also calls the host app's **publishing hook**, which can tell the host app's screens that something changed.
  For a submitted job that nobody watches, the job scheduler publishes nothing, and only the logs and the [limits](retries-and-limits.md#limits-on-a-submitted-job) read the summary.

- **The publishing hook.**
  A host app passes the hook in when it [sets up the job scheduler](../setup.md#what-a-host-app-passes-in), and without one nothing is published.
  The job scheduler calls it inside the transaction of every write of a watched submitted job's status, progress summary or ending, in a worker and in a process that submits.
  The hook gets the job record's ID, its tenant and the [session of that transaction](../setup.md#sessions-and-transactions), and nothing else, so what it writes or sends on that session commits with the change.
  The change is already written on the session, so the hook can read it there.

- **How long the hook may take.**
  A call of the hook has a timeout as long as the [longest job iteration time](loop.md#a-job-iteration).
  A write of the recovery task has a limit of its own for the hook, which is a setting, and the shorter of the two holds there.
  Running over it is an error of the hook.

- **An error of the publishing hook** never keeps a submitted job from ending.

  - In a submit, the error reaches the caller.
    A transaction that `submit` opened itself is rolled back, and a caller's own is the caller's to roll back.
  - When a Procrastinate job begins, or at a checkpoint, the write is rolled back, and the error is handled as an [unexpected error](retries-and-limits.md#one-retry-mechanism), also when it is a typed one.
  - In a yield, an ending or a write of the [recovery task](recovery.md#the-recovery-task), the write is rolled back, the error is logged, and the same write is made again without the hook.
    A [commit step](loop.md#the-commit-step) in that transaction runs again with it.
    When the hook broke a constraint of the host app that the database checks only at the commit, that counts as an error of the hook too.
    The host app is then not told of this one change, and finds it when it [reads](interfaces.md#operations-for-the-host-app) the submitted job.

- **An error of the job definition when it gives the count of done work** never keeps a submitted job from ending either.
  At a checkpoint it is handled as an [unexpected error](retries-and-limits.md#one-retry-mechanism).
  In a yield or an ending, the error is logged, and the count that was saved last stays.

- **Priority and progress are separate.**
  A watched submitted job is not a latency-sensitive job for that reason alone ([queues-and-priorities.md](queues-and-priorities.md#batch-jobs-and-latency-sensitive-jobs)).

- **No saved state in progress.**
  The progress summary, and so a progress message that a host app makes from it, never contains the submitted job's saved state ([loop.md](loop.md#the-saved-state)).

### The end cause

When the job scheduler commits a terminal status, it writes the submitted job's **end cause** in the same transaction: what ended the submitted job, in the job scheduler's own terms.
The job definition's code, the [scheduler-ending hook](#the-scheduler-ending-hook), the logs and the tests read it, and a person never sees it as it is.
Where the docs of this folder say that a submitted job ends "with the reason" X, X is its end cause.

In the first release, the end causes are `finished`, `permanent-error`, `limit` and `saved-state-version`.
The others come with the milestone `later`, together with the parts that they name.

| Status | End cause | What it carries |
| -- | -- | -- |
| `succeeded` | `finished` | A reason, and details of the job definition's own, when it gives them. The logs leave the details out. Items skipped for [item-level permanent errors](retries-and-limits.md#item-level-permanent-errors) stay in the job record. |
| `failed` | `permanent-error` | The [typed error](retries-and-limits.md#typed-errors): its reason, the item it concerns when it has one, and its outcome. |
| `failed` | `partly-made` | What found it: a job iteration that is [not idempotent](loop.md#job-iterations-that-are-not-idempotent) met an unknown outcome or an unexpected error, or recovery found its marker. Also the typed error, when there was one. |
| `failed` | `limit` | The limit's name, and the submitted job's last error. |
| `failed` | `failed-input` | The [failed input](workflows.md#a-failed-input), with the end cause of its failure from this table. |
| `failed` | `saved-state-version` | The [version of the saved state](releases.md#the-saved-states-version) that the loop cannot read. |
| `failed` | `deadlock-rule` | The lock whose wait [breaks the rule against deadlock](locks.md#no-deadlock). |
| `failed` | `retired-definition` | The registered name of the [retired job definition](releases.md#earlier-names-and-retired-job-definitions). |
| `cancelled` | `cancelled-by-person`, `superseded` or `cancelled-by-host-app` | For `superseded`, the newer submitted job ([locks.md](locks.md#a-second-submitted-job-on-the-same-target)). For `cancelled-by-host-app`, the caller's reason code ([`cancel_all`](stopping-and-cancellation.md#cancelling-all-of-a-tenants-submitted-jobs)). |
| `refused` | `submitted-jobs-limit` or `cost` | Nothing more ([submit.md](submit.md#further-answers)). |

The reason of the end cause `finished` is optional: the job definition gives it when its last job iteration or single action ends the submitted job.
The job record keeps it as it keeps a permanent error's reason.
The details of the end cause `finished` are JSON values, and the loop turns them into JSON before the transaction of the ending.
A value that is no JSON value is an [unexpected error](retries-and-limits.md#one-retry-mechanism) of the last job iteration, whose message names the key.

The names of the limits are those of [Limits on a submitted job](retries-and-limits.md#limits-on-a-submitted-job), and one of [fairness.md](fairness.md#latency-sensitive-work-that-waits-too-long):

- `temporary-errors` is for temporary errors in a row for the same job iteration.
- `runs-without-progress` is for Procrastinate jobs without progress.
- `rescues` is for rescues after a killed worker.
- `rate-limited-wait` is for rate-limited waiting time.
- `running-time` is for the running time limit.
- `start-overs` is for the limit on start-overs.
- `long-wait` is for the limit on waiting.
- `waiting-time` is for the waiting time limit of latency-sensitive jobs.

Of these limits, `rate-limited-wait`, `start-overs` and `long-wait` come with the milestone `later`.

The **last error** is the last error the submitted job met, which the job record keeps with the counters of the limits: a typed error's kind and outcome, "unexpected" for an [unexpected error](retries-and-limits.md#one-retry-mechanism), or "overrun" for a job iteration cut at the [longest job iteration time](loop.md#a-job-iteration).
It tells, for example, a limit reached through an external service's errors from one reached through the host app's own.
A submitted job that met no error has none.

### The scheduler-ending hook

> **Not built yet.**
> **Milestone:** `later`

- **What it gets.**
  For each ending that the [table of endings](#the-endings) gives to it, the job scheduler calls the job definition's **scheduler-ending hook** with the job record, its end cause and last error included.
  The hook writes the host app's own records, such as a notification, in the transaction that the job scheduler gives it, and gives nothing back that the job record keeps.
  It calls no external service, because such a call would pass by the [usage guard](../usage-guard.md#the-interface).

- **A method of every job definition.**
  The hook is a method of the job definition's base interface.
  The base method calls the host app's **scheduler-ending handler**, if the host app passed one in when it set up the job scheduler, as it passes in the usage guard, and does nothing otherwise.
  A job definition may override the method, and may call the base method for the endings it leaves to the host app's handler.

- **Due from the commit.**
  The transaction that commits an ending that the [table of endings](#the-endings) gives to the scheduler-ending hook also marks the hook as due in the job record.
  An ending that the job definition meets in its own code marks nothing.

- **After the commit.**
  The code that commits the terminal status calls the hook after that commit, and never inside it:

  - The submit, for `refused` and for a superseded submitted job that it cancels at once.
  - The `cancel` and `cancel_all` operations, for each submitted job they [cancel at once](stopping-and-cancellation.md#cancellation).
  - The worker, for the endings it sets in a Procrastinate job:
    - The limits on temporary errors, on Procrastinate jobs without progress, on rate-limited waiting time, on running time and on start-overs.
    - A saved-state version it cannot read.
    - A lock wait that breaks the rule against deadlock.
    - A cancel request that it reads at a checkpoint, whether a person, a newer submitted job or `cancel_all` set it.
    - The end of a submitted job whose [last child stops under a cancel request](stopping-and-cancellation.md#the-status-after-the-last-child).
  - The worker that marks a child's input as failed, or the recovery task that marks a child's input as failed, when the shipped default failed-input handler fails the submitted job or the job definition's own handler raises an error.
  - The dispatcher, the worker or the recovery task, whichever ends a submitted job of a [retired job definition](releases.md#earlier-names-and-retired-job-definitions).
  - The recovery task, for the endings it sets: the limit on waiting, the waiting time limit of latency-sensitive jobs, the limit on rescues, a marker it finds and a [cancel that it finishes](stopping-and-cancellation.md#a-cancel-that-the-recovery-task-finishes) ([recovery.md](recovery.md#the-recovery-task)).

  A hook that fails or is slow therefore never undoes or holds up the terminal status and the release of the permits and locks.

- **The hook's own transaction.**
  The job scheduler runs the hook in a transaction that first locks the job record and checks that the hook is still due.
  That transaction marks the hook as run and commits the host app's records that the hook wrote, both together.
  A hook that raises leaves the hook due, and its writes roll back.
  The job scheduler logs the failed call as a warning while attempts are left, and counts the attempt in the job record.

- **At least once, so idempotent.**
  A worker killed between the commit of the terminal status and the commit of the hook's transaction leaves the hook due, and the recovery task calls it again ([recovery.md](recovery.md#repairs-for-later-parts)).
  So the hook must be idempotent: what it writes is keyed by the submitted job's ID, such as at most one notification per submitted job.

- **A hook that keeps failing.**
  After a set number of failed attempts, which is a setting, the job scheduler marks the hook as given up and logs an error.
  The recovery task's cleanup deletes a job record only once its hook is no longer due ([recovery.md](recovery.md#repairs-for-later-parts)).

## Settings and limits

- **The longest time of a call of the publishing hook in the recovery task**: read by [Progress](#progress).
  Its name and default are in [setup.md](../setup.md#settings-and-limits).

### Further settings

> **Not built yet.**
> **Milestone:** `later`

- **The number of failed attempts of a scheduler-ending hook** after which it is given up ([The scheduler-ending hook](#the-scheduler-ending-hook)).

## Interfaces

### Errors and endings that a job definition meets

A job definition handles the endings of its submitted jobs in its own code where its code meets them.
It catches an error, decides what it means, and tells a person through the host app's own records, such as a notification, in its own words.
This section lists everything that reaches a job definition's code, and which endings reach the scheduler-ending hook instead.

#### In a job iteration

While a job iteration runs, these reach its code:

- **The typed errors.**
  The code that calls an external service raises them: rate limited, temporary and permanent, each with its outcome, and a permanent error with its reason and, when it concerns one, its item ([retries-and-limits.md](retries-and-limits.md#typed-errors)).
  A job iteration that lets one through, or raises it again after it has acted on it, leaves it to the [retry rules](retries-and-limits.md#one-retry-mechanism).
  A job iteration that handles one and returns its next state is a finished job iteration.
  It still reports the failed call with its typed error in its [actual items](loop.md#the-call-recorder).
- **Unexpected errors.**
  Any other exception, from its own code or from a library it calls, which the loop handles like a temporary error ([retries-and-limits.md](retries-and-limits.md#one-retry-mechanism)).
- **An asyncio cancellation.**
  A job iteration that runs over the [longest job iteration time](loop.md#a-job-iteration), or still runs when Procrastinate's graceful timeout ends ([stopping-and-cancellation.md](stopping-and-cancellation.md#a-worker-that-is-told-to-stop)), gets an asyncio cancellation in the middle of a call.
  Its code lets the cancellation through and never handles it as an error.

Nothing else reaches it.
The stop flag and a cancel request are values that the loop reads between job iterations, and neither raises an exception in a job iteration ([loop.md](loop.md#between-two-job-iterations)).
The job scheduler raises no exception of its own into a job iteration: the typed errors are its only exceptions that a job definition's code meets.
An idempotent job iteration may run more than once, so what it writes when it handles an error must be idempotent too ([loop.md](loop.md#idempotent-job-iterations)).

#### The endings

Each ending gives its job record a terminal status and an end cause, and reaches the job definition in one place at most.
In the first release, only the endings with an [end cause](#the-end-cause) of the first release happen, and the scheduler-ending hook is not called.
A host app [reads](interfaces.md) the endings that the table gives to the hook from the job record.

| Ending | End cause | Where the job definition meets it |
| -- | -- | -- |
| The last job iteration finishes. | `finished` | Its own last job iteration. |
| A permanent error that is not item-level. | `permanent-error` | The job iteration that met the typed error, before the loop ends the submitted job. |
| An unknown outcome or an unexpected error in a job iteration that is not idempotent. | `partly-made` | The job iteration that met the error. |
| The limit on temporary errors, on Procrastinate jobs without progress or on rate-limited waiting time. | `limit` | The scheduler-ending hook. The job iterations met only the errors on the way. |
| A fan-out child's failed input that the job definition's own [failed-input handler](workflows.md#a-failed-input) answers with "fail the job". | `failed-input` | That handler, in the transaction of the mark. The scheduler-ending hook is not called. |
| A fan-out child's failed input that the shipped default handler answers with "fail the job", or for which the job definition's own handler raises an error. | `failed-input` | The scheduler-ending hook. |
| A saved state whose version the loop cannot read. | `saved-state-version` | The scheduler-ending hook. |
| A lock wait that breaks the rule against deadlock. | `deadlock-rule` | The scheduler-ending hook. |
| The submitted job's job definition is retired. | `retired-definition` | The base scheduler-ending hook, since a retired job definition has no code. The base hook calls the host app's handler when the host app passed one in. |
| The running time limit, at a checkpoint or when a Procrastinate job begins. | `limit` with `running-time` | The scheduler-ending hook. |
| The limit on start-overs, when a [commit step](loop.md#the-commit-step) answers "start over" once more. | `limit` with `start-overs` | The scheduler-ending hook. |
| The limit on waiting, while the submitted job is pending. | `limit` with `long-wait` | The scheduler-ending hook. |
| The waiting time limit of a latency-sensitive job. | `limit` with `waiting-time` | The scheduler-ending hook. |
| Recovery gives up: the limit on rescues, or the marker of a job iteration that is not idempotent, found by a rescue or by the repair of a submitted job without a Procrastinate job. | `limit` with `rescues`, or `partly-made` | The scheduler-ending hook. |
| Under a cancel request, a fan-out child's change may be only partly made ([the status after the last child](stopping-and-cancellation.md#the-status-after-the-last-child)). | `partly-made` | The scheduler-ending hook. |
| A newer submitted job supersedes the submitted job, pending or running. | `superseded` | The scheduler-ending hook. |
| A person cancels the submitted job, pending or running. | `cancelled-by-person` | The scheduler-ending hook. |
| The host app cancels all of the tenant's submitted jobs, pending or running. | `cancelled-by-host-app` | The scheduler-ending hook. |
| The host app's own submit is refused by the submitted-jobs limit or by the cost check. | `submitted-jobs-limit` or `cost` | The scheduler-ending hook. |

Inside a fan-out, every failure of a child, recovery giving up on a child included, fails the child's input and goes to the failed-input handler, except [under a cancel request](stopping-and-cancellation.md#a-cancel-while-a-fan-out-is-open).
What a job definition's own handler may write, and what happens when it raises, is in [workflows.md](workflows.md#a-failed-input).
A submit that leaves no job record, and a tick of a periodic task, end no submitted job and reach neither.

## Operational notes

### Logs

The job scheduler logs through standard Python logging, under the logger name `procrastinate_iteration`.
The package configures no logging: the host app's configuration decides which levels are written and where the lines go.
A submitted job's start and end and most yields are lines of the level `INFO`, so a host app that writes the lines of libraries only at `WARNING` and above sets this logger to `INFO` to keep them.
Keeping the lines, and for how long, belongs to the host app's hosting and not to the package.
A line names a tenant only by its ID.
The lines about a used slice, a lock, a start-over, a refused or superseding submit, a retired job definition and the scheduler-ending hook come with the milestone `later`, together with the parts that they report on.

- **Yields apart from failures.**
  Each yield is logged with its reason, such as a used slice, a "not now" from the usage guard, a lock that is not free or a stop, and none is logged as an error.
  A yield for a used slice is logged as `DEBUG`, since it is part of almost every long submitted job, and every other yield as `INFO`.
  A [start-over](workflows.md#starting-over) is logged in the same way.

- **Submits that are not accepted.**
  A declined, refused or "would supersede" submit is logged with its reason, as `INFO`.

- **The pending reason.**
  Each change of a submitted job's [pending reason](fairness.md#the-pending-reason) is logged, with the usage guard's reason code after a "not now".

- **The end of a submitted job.**
  Each terminal status is logged with its end cause.
  The line also gives the number of the submitted job's calls to external services, which is the number of its [actual items](loop.md#the-call-recorder).
  An end whose cause points at the host app's code or its deployment is logged as an error, since whoever runs the deployment must then look.
  Every other end is logged as `INFO`, and these lines share one text.
  When the last error is "unexpected" and the process that writes the line caught it, an error line carries the exception with its traceback, so whoever runs the deployment sees where in the code it happened.
  An end that another process finds, such as by a rescue, has none.
  A line logged as an error has a fixed text for its problem, so that an error tracker that groups lines by their text does not take different problems for one issue.
  In the first release, these problems have a text of their own:

  - The saved state has a version that the loop cannot read.
  - The limit on rescues is reached.
  - Another limit is reached after an unexpected error.
  - Another limit is reached after an overrun.

  The end causes logged as an error:

  - `limit`, when the last error is "unexpected" or "overrun", or the limit is `rescues`, `start-overs` or `long-wait`.
  - `partly-made`, when an unexpected error caused it.
  - `saved-state-version` and `deadlock-rule`.
  - `failed-input`, when the end cause of the input's failure meets its condition in this list, or the job definition's failed-input handler raised an error.
    A child that waited too long does not count here, since the recovery task has already logged its end as an error ([recovery.md](recovery.md)).

- **Calls of the scheduler-ending hook.**
  A failed call is logged as a warning while attempts are left, since the next attempt may succeed, and a given-up hook as an error.

- **Unknown job definitions.**
  A name that is neither registered nor retired is logged as a warning when a running worker meets it, since a newer release may know it, and as an error when a worker finds it at its start ([releases.md](releases.md#a-retired-or-renamed-job-definition)).

- **The start of a submitted job.**
  A submitted job's start is logged once, as `INFO`, when its job record first gets the status `running`, however many Procrastinate jobs follow.

- **No saved state.**
  Log lines name the submitted job, its job definition and its counters, and never print the saved state, a cursor or a page token.
  Where a line carries an exception, the package keeps the values out of the errors of its own work: a state or an input that its model refuses, and a statement that the database refuses.
  The text of an exception that the host app's code or a library raises is not the package's, so a job iteration puts no such value into an error that it raises.

- **Constant messages.**
  The message of a line is a constant template with its values, such as IDs, counts and the name of a limit, as arguments.
  All lines of one event have the same message, except that the end of a submitted job has one message for each problem that is logged as an error.

- **Ids in the arguments of a Procrastinate job.**
  Procrastinate prints a Procrastinate job's call, with its arguments, into the text of its own log lines.
  So these arguments hold IDs, never names or personal data.

- **The submitted job's context on every line.**
  The package offers the **context of the running job** as a public value: the tenant, the job record's ID, the registered name of the job definition and the request ID that [submit](submit.md#the-call) kept.
  In a fan-out child's Procrastinate job it also holds the ID of the child's record, which comes with the milestone `later`.
  The loop sets the value at the start of each Procrastinate job of a submitted job, and it is empty while no such Procrastinate job runs.
  The host app's logging reads the value, such as in a filter or a formatter, and adds its fields to every line written meanwhile, so the lines of the host app's own code and of the libraries it calls carry them too.
  They stand beside the values that Procrastinate attaches to its own lines: the ID of the Procrastinate job and the task name.
  A host app leaves Procrastinate's other extras out, since they hold the job's arguments.
  When the lines of a web request carry the same request ID, a person's request can be followed into its submitted jobs.
  Procrastinate's [logging page](https://github.com/procrastinate-org/procrastinate/blob/3.12.0/docs/howto/production/logging.md) gives its extras and a log filter (checked 2026-12-10).

- **Errors of the host app's hook and usage guard.**
  An error of the [publishing hook](#progress) that does not reach a caller, and an [error of the usage guard](../usage-guard.md#errors-of-a-usage-guard), are logged as errors.
  So is a late error of a `settle` or `report` call that was cancelled at its time limit while [Procrastinate aborted the Procrastinate job](loop.md#between-two-job-iterations).

- **Job iterations and commit steps cut by the timeout.**
  A job iteration or a commit step that the [longest job iteration time](loop.md#a-job-iteration) cuts is logged as a warning, apart from the errors of its calls.

- **A write whose result is not known.**
  When a [commit step](loop.md#the-commit-step)'s transaction was committed although its commit raised an error, the error is logged as a warning.
  When the job record cannot be read to find out whether the transaction was committed, the error is logged as an error.

- **A write that failed before its submitted job was taken over** by another Procrastinate job is logged as an error, since no yield or ending carries it.

- **Repairs.**

  - A rescue that queues a new Procrastinate job is logged as a warning, since a worker died.
  - A submitted job that is put back on the waiting list is logged as `INFO`.
  - A part of the recovery task that ran out of its time is logged as a warning.
  - A failure to list the stalled Procrastinate jobs is logged as an error, by its classes only when its text could show the [database address](../setup.md#what-a-host-app-passes-in).

- **The end of a Procrastinate job that cannot be written.**
  When the last try of [the write](loop.md#yields) fails too, the error is logged as an error, by the error's classes only.

- **The end of a worker.**
  The classes of an error that ends a worker are logged as a warning when the raised error leaves out its cause ([setup.md](../setup.md#a-worker)), since the raised error already tells the host app of the end.
  An error that comes up while the worker stops is logged as an error, since nothing raises it.

- **A long hold of a write lock.**
  A submitted job that has held a write lock longer than the longest hold is logged as a warning ([locks.md](locks.md#a-submitted-job-that-holds-a-write-lock)).

- **Superseded submitted jobs.**
  A submitted job that a newer submitted job supersedes is logged with the newer submitted job ([locks.md](locks.md#a-second-submitted-job-on-the-same-target)).

## Decisions

- [ITER-0001 — Procrastinate as the job queue system](../decisions/ITER-0001-procrastinate-as-the-job-queue-system.md)

## References

All were read on 2026-12-08.

- Shopify's job-iteration [changelog](https://github.com/Shopify/job-iteration/blob/v1.20.0/CHANGELOG.md): cursor values left out of the default logs since v1.18.1.
- Sidekiq's [pull request 7104](https://github.com/sidekiq/sidekiq/pull/7104): interruptions had been counted as failures in its statistics.

## See also

- [retries-and-limits.md](retries-and-limits.md#limits-on-a-submitted-job) — the counters in the job record that the limits read.
- [recovery.md](recovery.md#repairs-for-later-parts) — how the recovery task calls a scheduler-ending hook that is still due.
