---
title: Glossary — technical terms and tools
summary: Short definitions of the technical terms, tools and services used in the architecture docs.
layer: architecture
components: []
tags: [glossary]
related:
  - meta/glossary.md
  - behavior/glossary.md
---

# Glossary — technical terms and tools

Documentation terms (ADR, layer, status…) are in [meta/glossary.md](../meta/glossary.md).
The terms of the behavior docs are in [behavior/glossary.md](../behavior/glossary.md).

- **Alembic**: database migration tool for SQLAlchemy, which applies versioned revisions of the schema ([migrations](migrations.md)).
- **Actual items**: the calls that really went out, each an operation code, with its typed error or the mark of an unknown result when it failed, by which a caller tells the usage guard what was used, `RecordedCall` in the code ([reservations](usage-guard.md#reservations)).
- **Batch job**: a submitted job of one tenant that may wait behind other work, for example a bulk import ([queues and priorities](jobs/queues-and-priorities.md#queues-and-priority-values)).
- **Batch pool**: a group of queues that share worker slots ([permits](jobs/fairness.md#permits)).
- **Batch queue**: the Procrastinate queue `procrastinate_iteration.batch`, the default queue of batch jobs' Procrastinate jobs when their job definition names no other ([queues and priorities](jobs/queues-and-priorities.md)).
- **Caddy**: a web server and reverse proxy that serves the built docs site locally as `docs-serve` ([dev-environment.md](dev-environment.md)).
- **Call recorder**: where a job iteration notes its calls to external services, so that they can be settled also when it fails ([the call recorder](jobs/loop.md#the-call-recorder)).
- **Change marker**: a value that an external service gives with a resource and that differs after every change to it, which a submitted job compares to notice edits made outside the job scheduler ([edits made outside the job scheduler](jobs/locks.md#edits-made-outside-the-job-scheduler)).
- **CI**: Continuous Integration, the automatic checks and builds on every push or pull request, which a project usually adds later ([quality-gate.md](quality-gate.md#ci-after-push)).
- **Circuit breaker**: a pattern that pauses calls to a service that keeps failing until the service works again, which a usage guard may follow.
- **Decayed usage**: a tenant's sum of the costs that the usage guard charged for its submitted jobs, which halves with every half-life ([the order of turns](jobs/fairness.md#the-order-of-turns)).
- **Dispatch**: the step that gives a pending submitted job's entry a permit and the locks it waits for, and defers its Procrastinate job, done by the **dispatcher** ([the dispatcher](jobs/fairness.md#the-dispatcher)).
- **Docker Compose**: the tool that defines and runs multi-container setups from `compose.yaml`, and this repo's single entry point for running its services and tools ([dev-environment.md](dev-environment.md)).
- **`docspecsite`**: the docs tool that checks, lists and renders docs with per-doc history, kept in its own repo and pinned to a version here ([docs-tooling.md](docs-tooling.md)).
- **Done work**: a count in a job definition's own units, such as records or pages, with a total when it is known, `DoneWork` in the code ([progress](jobs/observability.md#progress)).
- **External service**: what the calls of a job iteration, a single action or a tick go to, such as the HTTP API of another company ([the boundary of the job scheduler](jobs/index.md#the-boundary-of-the-job-scheduler)).
- **Heartbeat**: a time that a holder renews to show that it still works, written by Procrastinate's workers and by a tick for its periodic task's lease ([the lease](jobs/periodic-tasks.md#the-lease)).
- **Host app**: the app that uses this package; not a server ([setting the package up](setup.md)).
- **Idempotent**: said of a job iteration that leaves the same result when it runs twice as when it runs once ([idempotent job iterations](jobs/loop.md#idempotent-job-iterations)).
- **Job definition**: code that describes one sort of submitted job, which the host app supplies and registers with the job scheduler under its registered name, and never with Procrastinate ([terms](jobs/index.md#terms)).
- **Job iteration**: the smallest unit of a submitted job's work, preferably one call to an external service ([the loop of job iterations](jobs/loop.md)).
- **Job record**: the job scheduler's own record of one submitted job, apart from the queue's tables ([the job record](jobs/job-record.md)).
- **Job scheduler**: what this package is, the part that decides when each submitted job runs ([background jobs](jobs/index.md)).
- **Label (of a submitted job)**: a short string that a submit gives a submitted job, stored and never read by the job scheduler ([further arguments](jobs/submit.md#further-arguments)).
- **Latency-sensitive job**: a submitted job that should start soon, for example because a person waits for its result ([queues and priorities](jobs/queues-and-priorities.md#queues-and-priority-values)).
- **Latency-sensitive queue**: the Procrastinate queue `procrastinate_iteration.latency`, the default queue of latency-sensitive jobs' Procrastinate jobs, which a worker of its own may serve so that they never wait behind batch work ([queues and priorities](jobs/queues-and-priorities.md)).
- **LISTEN/NOTIFY**: PostgreSQL commands with which one database session sends a message that other sessions waiting for it receive at once.
  Procrastinate uses them to wake its workers.
- **Lock**: a submitted job's right to use one resource, shared for reading or exclusive for writing ([locks on resources](jobs/locks.md)).
- **`mdformat`**: a Markdown formatter (Python) that normalizes formatting without re-wrapping lines ([quality-gate.md](quality-gate.md#prek-on-commit)).
- **Over-cost policy**: a setting, read by tenant, of whether a submit that costs more than is left of a quota or a tenant's budget asks to confirm or is refused ([the over-cost policy](jobs/submit.md#the-over-cost-policy)).
- **Pending**: the status of an accepted submitted job that waits to be dispatched or for a worker slot ([the job record](jobs/job-record.md#a-submitted-job-with-fan-out-children)).
- **Pending reason**: a short code in the job record for what a pending submitted job waits for, such as a lock or its tenant's turn ([the pending reason](jobs/fairness.md#the-pending-reason)).
- **Periodic task**: code that the job scheduler registers as exactly one Procrastinate periodic task, which starts on its own at set times and belongs to no tenant ([periodic tasks](jobs/periodic-tasks.md)).
- **Permit**: one of the limited spots a tenant's work may hold at a time ([terms](jobs/index.md#terms)).
- **`prek`**: a fast drop-in replacement for `pre-commit` that runs checks as Git commit hooks ([quality-gate.md](quality-gate.md#prek-on-commit)).
- **Priority**: Procrastinate's whole number on a Procrastinate job, of which the larger runs first ([queues and priorities](jobs/queues-and-priorities.md#queues-and-priority-values)).
- **Procrastinate**: Python job queue that keeps its jobs in PostgreSQL, with async tasks, priorities, queues, locks, retries and periodic tasks, on which the job scheduler runs ([ITER-0001](decisions/ITER-0001-procrastinate-as-the-job-queue-system.md)).
- **Procrastinate job**: one entry in Procrastinate's queue, which Procrastinate's own docs call a job (a submitted job is carried out by one or more of them) ([terms](jobs/index.md#terms)).
- **Procrastinate task**: a task registered with Procrastinate, of which the job scheduler registers only a few of its own, whose names don't change with job definitions ([terms](jobs/index.md#terms)).
- **Progress summary**: the small record of how far a submitted job got, kept in every job record and published live for watched submitted jobs ([progress](jobs/observability.md#progress)).
- **Psycopg**: PostgreSQL driver for Python, whose version 3 has an async interface that Procrastinate requires.
- **Publishing hook**: the host app's code that the job scheduler calls at each change of a watched submitted job, so that the host app can show it live ([progress](jobs/observability.md#progress)).
- **Pydantic**: a Python library for typed models that check their values, in which a host app writes the inputs and saved states of its job definitions ([ITER-0004](decisions/ITER-0004-pydantic-for-inputs-and-saved-states.md)).
- **Quota**: a fixed amount of use that an external service gives until a set reset time, such as an amount per day.
- **Recovery task**: the job scheduler's own periodic task, which rescues stalled Procrastinate jobs, repairs leftovers of a crash and cleans up ([the recovery task](jobs/recovery.md#the-recovery-task)).
- **Registered name**: the stable name of a job definition, kept in its job records ([a stable registered name](jobs/releases.md#a-retired-or-renamed-job-definition)), which outlives a rename or a retirement of the definition ([earlier names and retired job definitions](jobs/releases.md#earlier-names-and-retired-job-definitions)).
- **Reservation**: the handle that the usage guard returns when it lets a call go out, settled afterwards with what was really used ([reservations](usage-guard.md#reservations)).
- **Resource**: one thing that submitted jobs read, write and lock, such as a document in an external service or a host app's stored copy of it ([resources](jobs/locks.md#resources)).
- **Schedule**: a stored record that says at which times work of one job definition on one target is due for one tenant, which a person sets, unlike a periodic task's schedule ([schedules that people set](jobs/schedules.md)).
- **Schedule timer**: the job scheduler's periodic task that makes one submit for each due schedule ([the schedule timer](jobs/schedules.md#the-schedule-timer)).
- **Scheduler-ending handler**: the host app's handler that a job definition's base scheduler-ending hook calls for an ending the job scheduler causes ([the scheduler-ending hook](jobs/observability.md#the-scheduler-ending-hook)).
- **SemVer**: semantic versioning, with versions `MAJOR.MINOR.PATCH` whose parts mean what [versioning.md](versioning.md#what-each-part-means) says.
- **Served queues**: a setting that lists every queue the setup's worker services serve ([queues and priorities](jobs/queues-and-priorities.md)).
- **SQLAlchemy**: Python database toolkit and object-relational mapper, which the package uses in async mode on Psycopg 3 ([ITER-0002](decisions/ITER-0002-sqlalchemy-and-alembic.md)).
- **Submit**: to hand work to the job scheduler, which answers at once, a design operation and not a code name ([the answers](jobs/submit.md#the-answers)).
- **Submitted job**: one submit to the job scheduler, from the submit to its final status, with one job record, carried out by one or more Procrastinate jobs ([terms](jobs/index.md#terms)).
- **System queue**: the Procrastinate queue `procrastinate_iteration.system` for ticks of periodic tasks and wake-ups, which a worker of its own may serve so that they never wait behind other Procrastinate jobs ([queues and priorities](jobs/queues-and-priorities.md)).
- **Tenant**: whose work the job scheduler shares fairly, such as a user or a customer of the host app ([the boundary of the job scheduler](jobs/index.md#the-boundary-of-the-job-scheduler)).
- **Test runner**: the package's test helper that runs a submitted job in the test's own process, `run_submitted_job` in the code ([the test runner](jobs/testing.md#the-test-runner)).
- **Token bucket**: a way to pace calls, with a bucket that holds units up to a capacity, refills at a fixed speed and gives units to each call.
- **Usage guard**: the host app's part that says whether a call to an external service may go out now and is told what each call used ([the usage guard's interface](usage-guard.md)).
- **Usage item**: an operation code and a count, or a count per unit, by which a caller describes usage to the usage guard ([usage items](usage-guard.md#usage-items)).
- **Waiting list**: the job scheduler's own list, per tenant, of pending work that waits to become a Procrastinate job ([turns between tenants](jobs/fairness.md)).
- **Worker slot**: the worker's capacity to carry out one Procrastinate job at a time ([terms](jobs/index.md#terms)).
- **Yield**: a submitted job's loop ending its Procrastinate job on purpose, with its state saved and the rest of the submitted job back on the waiting list ([yields](jobs/loop.md#yields)).
