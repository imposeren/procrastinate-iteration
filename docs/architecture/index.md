---
title: Architecture
summary: Technical overview of the package — its solution strategy and the entry point to its technical design.
layer: architecture
status: implemented
components: []
tags: [overview, architecture]
code:
  - procrastinate_iteration
related:
  - behavior/jobs.md
  - behavior/index.md
  - architecture/decisions/index.md
---

# Architecture

`procrastinate-iteration` is a Python package that a [host app](glossary.md) installs and runs in its own processes, with its tables in the host app's own PostgreSQL database.
Its core is the [job scheduler](jobs/index.md), which runs long jobs in small steps on top of Procrastinate.
The host app supplies the kinds of jobs, and a [usage guard](usage-guard.md) that says when a call to an external service may go out.
The other docs of this layer cover how the package is set up and migrated, and the machinery of this repo.

## Solution strategy

- **A library, and no service.**
  The package runs inside the host app's processes and adds no server, store or broker ([ITER-0001](decisions/ITER-0001-procrastinate-as-the-job-queue-system.md)).
- **One transaction for a change and its queueing.**
  What a step of a job writes, how far the job got, and the work that is queued next commit together ([setting the package up](setup.md#sessions-and-transactions)).
- **Neutral words.**
  The package knows tenants, resources and external services, and nothing of what a host app does with them ([the boundary](jobs/index.md#the-boundary-of-the-job-scheduler)).
- **Wide support, narrow use.**
  The package runs on Python 3.11 and later, and needs nothing that is newer than 3.11.
  Its tests run against PostgreSQL 18, and the package sets no lowest version of its own: Procrastinate 3.12.0 asks for PostgreSQL 13 or later (read in its README on 2026-12-28).
- **The public interface decides the version.**
  An incompatible change of an operation, of what a job definition supplies, of the usage guard's interface or of the settings object is an incompatible change of the package ([versioning](versioning.md#what-each-part-means)).
  So is a public name that moves to another [module](jobs/interfaces.md#the-modules).
  So is a revision that removes or narrows something in the schema ([migrations](migrations.md#compatible-schema-changes)).
- **Documentation first.**
  Docs are the spec, and code follows them ([meta/](../meta/index.md)).
- **Docker for the project's services and tools.**
  The docs tools and the project's own services and tools run in containers defined in the repo ([dev-environment.md](dev-environment.md)).
  What runs on the host instead, such as the commit hooks, is in [dev-environment.md](dev-environment.md#host-requirements).
- **Few dependencies in custom tooling.**
  Reach for an established library before writing code, and keep custom scripts small.

## Docs in this folder

- [Background jobs](jobs/index.md) — The job scheduler: how submitted jobs are accepted, run, saved, retried and recovered.
- [The usage guard's interface](usage-guard.md) — The interface through which the job scheduler asks whether a call to an external service may go out now.
- [Setting the package up](setup.md) — What a host app passes in, how its processes start and end with the package, and how the two share the database.
- [Migrations](migrations.md) — How the package's tables reach a host app's database and change from release to release.
- [Docs tooling](docs-tooling.md) — How docs are checked, rendered with per-doc history, and served, by `docspecsite`.
- [Quality gate](quality-gate.md) — How every change is checked on its way into the project, by people, agents and automatic checks.
- [Ruff rules](ruff-rules.md) — The Ruff rules every Python file is checked against, and how the project adapts them.
- [Development environment](dev-environment.md) — Docker Compose as the single entry point, and what the host needs.
- [Versioning and releases](versioning.md) — Release versions (SemVer tied to the public interface) and where they are defined.
- [Architecture decision records](decisions/index.md) — Architecture decision records ([ADRs](../meta/glossary.md#adr)).
- [Components](components.md) — The list of components (front-matter values and path segments).
- [Review checklist](review-checklist.md) — draft: kinds of change that need a step no tool can detect, with what each requires.
- [Glossary — technical terms and tools](glossary.md) — Technical terms and tools.
