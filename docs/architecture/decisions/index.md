---
title: Architecture decision records
summary: Index of the project's architecture decision records, each recording one technical decision.
layer: architecture
status: implemented
components: []
tags: [adr, overview]
related:
  - meta/lifecycle.md
  - meta/templates/adr.md
---

# Architecture decision records

An **ADR** ([architecture decision record](../../meta/glossary.md#adr)) records one decision: context, options considered, decision and consequences.
Each ADR has an ID `<PREFIX>-NNNN` ([meta/structure.md](../../meta/structure.md#adr-ids)).
A changed decision gets a **new** ADR, and the old one becomes `status: superseded` ([meta/lifecycle.md](../../meta/lifecycle.md#adrs)).
New ADRs start from [the template](../../meta/templates/adr.md) and use this repo's prefix (`adr_prefix` in `docspecsite.toml`).

## Docs in this folder

Each line gives the value of the ADR's `status` field, then its title ([meta/lifecycle.md](../../meta/lifecycle.md#adrs)).

### ITER — this package

- [ITER-0001](ITER-0001-procrastinate-as-the-job-queue-system.md) — implemented — Procrastinate as the job queue system
- [ITER-0002](ITER-0002-sqlalchemy-and-alembic.md) — implemented — SQLAlchemy in async mode on Psycopg 3, with Alembic revisions
- [ITER-0003](ITER-0003-pytest-for-tests.md) — implemented — pytest for tests
- [ITER-0004](ITER-0004-pydantic-for-inputs-and-saved-states.md) — implemented — Pydantic models for inputs and saved states
- [ITER-0005](ITER-0005-hatchling-as-build-backend.md) — implemented, specified — Hatchling as the build backend
- [ITER-0006](ITER-0006-croniter-for-the-recovery-schedule.md) — implemented — croniter to check the recovery schedule

### BASE — from the template

- [BASE-0001](BASE-0001-docs-checked-and-rendered-by-docspecsite.md) — implemented — Docs are checked and rendered by docspecsite
- [BASE-0002](BASE-0002-quality-gate-no-mistakes-and-prek.md) — specified — Quality gate: review before commit, prek on commit, CI after push
- [BASE-0003](BASE-0003-docker-compose-as-entry-point.md) — implemented — docker compose as the single entry point
- [BASE-0004](BASE-0004-mdformat-for-markdown.md) — implemented — mdformat for Markdown
- [BASE-0005](BASE-0005-semver-from-git-tags.md) — specified — Semantic versions tied to public-interface compatibility, defined only by git tags
- [BASE-0006](BASE-0006-projects-created-with-copier.md) — implemented — Projects are created from the template with Copier

### PYRF — Pyrefly option

- [PYRF-0001](PYRF-0001-pyrefly-language-server.md) — implemented — Pyrefly language server for agents

### PYCHK — prebuilt Python checks

- [PYCHK-0001](PYCHK-0001-prebuilt-python-checks.md) — implemented — Prebuilt Python checks: a template-owned Ruff base, the rest rendered once
