---
title: Workflows
summary: How the job scheduler composes a submitted job of several stages itself, under one job record, with work that runs side by side inside a stage.
layer: architecture
status: specified
milestone: later
priority: must
components: [jobs, storage]
tags: [background-jobs, workflows]
related:
  - behavior/jobs.md
  - architecture/jobs/job-record.md
  - architecture/jobs/loop.md
  - architecture/jobs/locks.md
  - architecture/jobs/recovery.md
  - architecture/jobs/observability.md
  - architecture/decisions/ITER-0001-procrastinate-as-the-job-queue-system.md
  - architecture/jobs/stopping-and-cancellation.md
---

# Workflows

Some work has several stages, such as fetching the documents that need it from an external service, then merging them, then writing the result.
Procrastinate has no built-in chains or groups of Procrastinate jobs, so the [job scheduler](index.md) composes stages itself, under one job record.
A stage that is done queues the next one, or the first one when the submitted job has to begin its work again, and a stage may fan out into children that run side by side and join when every input is done or has failed.
What a failed input means for the submitted job is decided by a handler of the job definition, and without one the whole submitted job fails.
The pattern is a fan-out whose join runs a completion callback.
[References](#references) names the system whose lessons the join follows.

## Context and scope

The job scheduler owns the stages, the fan-out and the join.
A workflow's design doc says which stages it has and, when it supplies a [failed-input handler](#a-failed-input), what that handler answers for which failures.
A stage's own work follows the same rules as any submitted job: a [loop of job iterations](loop.md) or a single action.

## Requirements fulfilled

- [Progress](../../behavior/jobs.md#progress): [Starting over](#starting-over).
- [How it ends](../../behavior/jobs.md#how-it-ends): [Fan-out and join](#fan-out-and-join), "The child record" and "The mark", and [A failed input](#a-failed-input).
- [Other endings](../../behavior/jobs.md#other-endings): [Starting over](#starting-over) and [A failed input](#a-failed-input).
- [Cancelling](../../behavior/jobs.md#cancelling): [Starting over](#starting-over) and [Cancellation](#cancellation).
- [One change to a resource at a time](../../behavior/jobs.md#one-change-to-a-resource-at-a-time): [Fan-out and join](#fan-out-and-join).
- [The limit for other jobs](../../behavior/jobs.md#the-limit-for-other-jobs): [Starting over](#starting-over), the counters, and [Fan-out and join](#fan-out-and-join), "The child record".

## Building blocks

### Stages

- **A sequence of stages under one job record.**
  A stage is a loop of job iterations, such as fetching many documents, or a single action, such as merging them or creating a document.
  A stage that is done queues the next stage through the [waiting list](fairness.md#the-waiting-list), so within one [pass](#starting-over) the stages only go forward.
  The transaction that writes the entry sets the submitted job's status to `pending`.
  A stage whose [commit step](loop.md#the-commit-step) answers "start over" queues the first stage in place of the next one.
- **Only the inputs that need it are fetched.**
  A stage fetches only the inputs that its job definition needs fresh, and uses the stored copies of the others, as the job definition's design doc says.
- **A single action is its own Procrastinate job.**
  A stage that is one long action is a [Procrastinate job](index.md#terms) of its own, so the progress before it is saved before it begins.
- **A single action's limits.**
  A single action runs under the [longest single run time](loop.md#a-job-iteration), declares whether it is idempotent, and is cut, retried and recovered by the rules in [loop.md](loop.md#single-actions).
- **State and data in the database.**
  The job record holds the workflow's state.
  A stage passes data to the next one as stored copies in the database, and not as queue arguments.

### Starting over

A submitted job **starts over** when it begins its work again from its first stage, as the same submitted job and with the same input.
It does so when something that its work rests on has changed.
It always starts over from the first stage, never from one in between.
A **pass** is one run of a submitted job's stages, from the first stage on.
A submitted job that starts over begins a new pass.

A stage asks for it through a [commit step](loop.md#the-commit-step) that answers "start over".
The transaction of that commit step then compares the count of start-overs in the job record with the [limit on start-overs](retries-and-limits.md#the-limits-on-rate-limited-waiting-time-and-on-start-overs).

**At the limit** the submitted job does not start over.
The same transaction ends it, as [any limit ends a submitted job](retries-and-limits.md#limits-on-a-submitted-job).

**Below the limit** the transaction does this:

1. It raises the count of start-overs.
2. It clears the work of the pass.
   The saved state becomes empty, as after a submit, and so does the state of the stages and fan-outs, the failed-input handler's answers included.
   The child records are deleted, and the [progress summary](observability.md#progress) and the list of skipped items are emptied.
3. It releases every lock of the submitted job, a write lock included, and gives its permit back.
   An entry or a permit that still names one of its children is removed.
4. It puts one entry for the first stage at the back of the tenant's waiting list, with no time to wait for, and sets the status `pending`.

The Procrastinate job then ends and the dispatcher runs, as after a yield that gives its permit back.
The locks are released because the first stages of the new pass may fan out, and a child must not wait for a read lock behind a write lock that its own submitted job holds.
No fan-out is open at that point, since a child's commit step never answers "start over" and a stage after a join runs only once every input is marked.

**What stays:**

- **The job record**, with its ID, input, input identity, target, tenant, labels, request ID, time of the submit, and the periodic task and period of a tick's submit.
  Whatever names the submitted job, such as a later submitted job that waits for it, therefore still names the work that is under way.
- **The submitted job as one that has not ended.**
  No end cause is written and no [scheduler-ending hook](observability.md#the-scheduler-ending-hook) is called.
- **What the pass stored outside the job record**, such as fetched copies.
  Its calls stay charged with the usage guard.

**The counters.**
Starting over resets no counter of the job record.

- The running time goes on, so the [running time limit](retries-and-limits.md#the-running-time-limit) bounds all passes of a submitted job together.
  The time of the children is in it as well.
- The count of start-overs goes up by one, so the [limit on start-overs](retries-and-limits.md#the-limits-on-rate-limited-waiting-time-and-on-start-overs) ends a submitted job that starts over again and again.
- The rescues and the rate-limited waiting time stay the totals of the submitted job.
- The time of the last progress is set, since a commit step follows a finished job iteration or single action.
  The [limit on waiting](retries-and-limits.md#the-limit-on-waiting) therefore counts from the start-over.
- The [waiting time limit of latency-sensitive jobs](fairness.md#latency-sensitive-work-that-waits-too-long) goes on counting from the submit.
- A fan-out child of the new pass has a new child record, with counters from zero.

**No cost check.**
The [cost check](submit.md#the-cost-check) belongs to the submit, and the submitted job was accepted.
The new pass reserves for each job iteration like any other, and waits after a "not now".

**Work left from the earlier pass** changes nothing.
The submitted job's own stages have [one entry or one live Procrastinate job](fairness.md#the-waiting-list), which is the one that started over, and every child has marked its input.
A Procrastinate job of the earlier pass that still turns up, from a worker that was taken for dead or by a rescue, holds no permit, and [one without a permit does nothing](locks.md#holder-and-fencing-token).
A child of the new pass for the same input has a Procrastinate job and a permit of its own, so the two are never taken for each other.

**A worker that dies** before the commit leaves the submitted job as it was at its last checkpoint, and after the rescue the job iteration or single action and its commit step run again.
After the commit of a start-over, the job record is pending with an entry for the first stage, and the rescue of the dead worker's Procrastinate job changes no record and raises no count of rescues.

**A cancel, a superseding submit and `cancel_all`** write the same job record, whose row the transaction holds locked.
One that commits first has set the cancel request, which wins: the commit step does not run.
One that comes later, before a worker begins the first stage of the new pass, finds a pending submitted job and cancels it at once.
After that, the submitted job stops like any running one ([cancellation](stopping-and-cancellation.md#cancellation)).
Since starting over makes no new submitted job, none can appear after `cancel_all` has committed.

### Fan-out and join

- **The fan-out.**
  A stage that fans out stores its inputs in the job record, each as neither done nor failed, and puts one child on the waiting list for each input.

- **One child per input.**
  Work that reads and writes several [resources](locks.md) in turn fans out into children, one per input, such as one per document.
  A single submitted job doing that work could need a read lock that is not free while it still holds a write lock, and the [rule against deadlock](locks.md#no-deadlock) refuses that wait.

- **Children.**
  A child is a loop of job iterations for one input, and it yields at checkpoints like any other Procrastinate job of its submitted job.
  The children are separate Procrastinate jobs, and each takes a permit of its own.
  Their submitted job stays `running` while they wait or have yielded, and only the children wait ([job-record.md](job-record.md)).
  As many of them run side by side as the tenant's [running-jobs limit](fairness.md#the-running-jobs-limits), the throttle, the worker slots and the usage guard allow.

- **The child record.**
  Each child has a record of its own, the **child record**, tied to its input in the job record.
  It holds what the job record holds for a submitted job without children, for this one child:

  - Whether the child waits or a worker runs it, which moves as the status of a submitted job without children does.
  - The child's [saved state](loop.md#the-saved-state).
  - The [marker](loop.md#job-iterations-that-are-not-idempotent) of a job iteration that is not idempotent.
  - The counters that the [limits](retries-and-limits.md#limits-on-a-submitted-job) read, the child's running time among them.
  - The time of the child's last progress, and the mark that a [long wait](retries-and-limits.md#the-limit-on-waiting) was logged.
  - The child's part of the progress.
  - The [fencing token](locks.md#holder-and-fencing-token) that the child's writes carry.

  A child's checkpoints, yields, retries, limits and rescues read and write its own child record only.
  Children that checkpoint side by side therefore never write the same row, and one child's counters never count for another child.
  Only the running time also counts for the submitted job, as [the running time limit](retries-and-limits.md#the-running-time-limit) says.
  A child's marker is the child's own too, and what follows when it is found set is a failed input like any other ([A failed input](#a-failed-input)).
  The job record keeps the list of inputs with their marks, the submitted job's status and its cancel request.

- **The throttle.**
  A job definition may give a fan-out a throttle: the largest number of the fan-out's children that hold a permit at once.
  At the throttle, the [dispatcher](fairness.md#the-dispatcher) gives no further child of that fan-out a permit until one of them gives its permit back.
  One split submitted job therefore does not take its tenant's whole running-jobs limit, and the tenant's other submitted jobs keep getting permits.
  A fan-out without a throttle is bounded by the tenant's running-jobs limit alone.

- **Locks.**
  For locks, each child counts as a submitted job of its own ([locks.md](locks.md)).
  A child takes its own read and write locks, and the locks' rows name the child.
  Like any submitted job, a child releases a write lock once its writes to that resource are done, and at the latest when it marks its input.
  Two children of one submitted job that need the same resource wait for each other like any two submitted jobs.
  A stage that is not a fan-out takes its locks for the submitted job.

- **The mark.**
  A child that finishes marks its own input as done, in the same transaction as its last write to the database.
  A child that ends with a permanent error or reaches a limit marks its input as failed, with the reason.
  Where the rules of the loop, the retries, the limits and recovery set a submitted job's status to `failed`, a child marks its input as failed with the same reason.
  Either mark releases the child's locks in the same transaction, and counts the child's running time as [the running time limit](retries-and-limits.md#the-running-time-limit) says.
  What a mark as failed means for the submitted job is the answer of the [failed-input handler](#a-failed-input), in the same transaction.

- **The join.**
  The join is complete when the done and the failed inputs together cover all inputs.
  The mark and the check whether the join is complete are one atomic operation.
  Of several children that finish at the same time, exactly one therefore finds the join complete, and that child queues what follows and sets the submitted job's status to `pending`.

- **A join with failed inputs.**
  A join has failed inputs only when the failed-input handler let the submitted job go on after each of them.
  The next stage then runs with what the handler made of them ([A failed input](#a-failed-input)).

- **The mark is idempotent.**
  A child that runs again finds its input already marked and changes nothing, and a second queueing of the next stage does nothing.

- **No inputs.**
  A fan-out with no inputs queues the next stage directly, since no child would ever complete the join.

### A failed input

A mark of a child's input as failed asks the job definition's **failed-input handler** what the failure means for the submitted job, except [under a cancel request](stopping-and-cancellation.md#a-cancel-while-a-fan-out-is-open).
The name is a term of this design and does not prescribe the name or form of the code.
The handler is asked for every failure that fails an input: a permanent error, a limit that the child reached, and a change that may be only partly made.
A change may be only partly made when a [job iteration that is not idempotent](loop.md#job-iterations-that-are-not-idempotent) has an unknown outcome, or when a rescue or a repair finds its marker set ([recovery.md](recovery.md#stalled-procrastinate-jobs)).

- **What the handler decides from.**
  It decides from the input and the reason of its failure, with its [typed error](retries-and-limits.md#typed-errors) and whether a change may have been only partly made.

- **What it answers.**
  The handler gives one of these answers:

  - **Fail the job**: the submitted job ends as failed, with the reason of the failed input.
  - **Skip the input**: the submitted job goes on, and the next stage gets no result for this input.
  - **Go on with a substitute**: the submitted job goes on, and the next stage takes the value that the handler gives in place of the input's result, such as 0 or a maximum value.

- **The shipped default fails the submitted job.**
  A job definition that supplies no handler gets the default handler, which answers "fail the job" for every failure.
  No code of the job definition sees that ending, so the job scheduler calls the job definition's [scheduler-ending hook](observability.md#the-scheduler-ending-hook) after the commit.
  A job definition that goes on with partial results supplies a handler that says for which failures it does.

- **A job definition's own handler.**
  A handler that the job definition supplies is the [host app](../glossary.md)'s code like the rest of the job definition, so it sees the failed input itself.
  With any of its answers it may write the host app's own records, such as a notification, in the transaction of the mark.
  When it answers "fail the job", it has met that ending, and the job scheduler does not call the scheduler-ending hook for it.

- **A handler that raises.**
  The job scheduler runs a job definition's own handler inside a savepoint of the transaction of the mark.
  A handler that raises an error has its writes rolled back to that savepoint, and its answer counts as "fail the job".
  No code of the host app has then met the ending, so the job scheduler calls the [scheduler-ending hook](observability.md#the-scheduler-ending-hook) for it after the commit, as for the shipped default, and a person can still be told.

- **In the transaction of the mark.**
  The handler decides from what it gets: it calls no external service and takes no lock.
  It runs in the transaction of the mark, and its answer is stored with the mark, so a child that runs again does not ask it a second time, and what it writes commits or rolls back with the mark.

- **Fail the job.**
  One transaction marks the child's input as failed and sets the submitted job's status to `failed`, both with the input's reason.
  No join follows.
  The terminal status releases the permits and locks of every child ([locks.md](locks.md#release)), and the other children stop as [Cancellation](#cancellation) says.

- **Go on.**
  After "skip the input" and "go on with a substitute" the input stays marked as failed with its reason, and the submitted job stays `running` until the join.
  The next stage reads the handler's answer with the input's mark.

- **A change that may be only partly made.**
  The default fails the submitted job for it, with the reason that a change may have been only partly made.
  What this ending tells is in the [job rules](../../behavior/jobs.md#other-endings).
  A job definition whose handler goes on after such a failure says in its design doc why going on is safe.
  Under a cancel request, where the handler is not asked, the submitted job ends as failed with the same reason ([the status after the last child](stopping-and-cancellation.md#the-status-after-the-last-child)).

## Concurrency and failure

### Lost children

The recovery task looks at each open fan-out ([recovery.md](recovery.md#repairs-for-later-parts)).
It puts a child back on the waiting list when its input is neither done nor failed and it has neither an entry nor a live Procrastinate job.
The child continues from its child record, and the submitted job stays `running`.
A lost child whose child record holds the marker of a job iteration that is not idempotent is not put back: its input is marked as failed, with the reason that a change may have been only partly made ([A failed input](#a-failed-input)).
Under a cancel request no lost child is put back, and the handler is not asked: [a cancel that the recovery task finishes](stopping-and-cancellation.md#a-cancel-that-the-recovery-task-finishes) applies.
A child has [one entry or one live Procrastinate job at most](fairness.md#the-waiting-list), so two sweeps at the same time put a lost child back once.

### Cancellation

How a cancel request stops a submitted job with an open fan-out is in [stopping-and-cancellation.md](stopping-and-cancellation.md#a-cancel-while-a-fan-out-is-open).

A child reads the job record's status with the cancel request, and also stops when that status is terminal, such as after the [failed-input handler](#a-failed-input) failed the submitted job for another child's input.
The mark checks the status in its own transaction, so a child that finishes after its submitted job got a terminal status marks nothing and queues nothing.
What the other children did before they stopped stays done.

## Settings and limits

- **The throttle** of a fan-out, optional and given by its job definition: read by the [dispatcher](fairness.md#the-dispatcher) ([Fan-out and join](#fan-out-and-join)).

## Decisions

- [ITER-0001 — Procrastinate as the job queue system](../decisions/ITER-0001-procrastinate-as-the-job-queue-system.md)

## References

All were read on 2026-12-08, except where an entry says otherwise.

- Sidekiq Pro's [batches](https://github.com/sidekiq/sidekiq/wiki/Batches): "complete" differs from "success", a job that vanishes keeps a batch open for good, an empty batch needs special care, and callbacks may run more than once.
- Sidekiq Pro's [complex workflows with batches](https://github.com/sidekiq/sidekiq/wiki/Really-Complex-Workflows-with-Batches): a workflow as steps that each add the next step.
- Slurm's [sbatch](https://slurm.schedmd.com/sbatch.html), read on 2026-12-09 in the docs of Slurm 26.11: a job array given as `--array=0-15%4` runs at most 4 of its tasks at the same time.

## See also

- [job-record.md](job-record.md) — the job record that holds a workflow's state and the inputs that the child records are tied to.
- [recovery.md](recovery.md#repairs-for-later-parts) — the recovery task that looks at each open fan-out.
