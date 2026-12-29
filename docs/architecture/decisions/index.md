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

An **ADR** ([architecture decision record](../../meta/glossary.md#adr)) records one decision: context, options considered, decision, consequences.
Each ADR has an ID `<PREFIX>-NNNN` that is never reused ([meta/structure.md](../../meta/structure.md#adr-ids)); a changed decision gets a **new** ADR and the old one becomes `decision: superseded` ([meta/lifecycle.md](../../meta/lifecycle.md#adrs)).
New ADRs start from [the template](../../meta/templates/adr.md) and use this repo's prefix (`adr_prefix` in `docspecsite.toml`).

## Docs in this folder

Each line gives the ADR's `decision` and `status`, then its title ([meta/lifecycle.md](../../meta/lifecycle.md#adrs)).

### ITER — this package

- [ITER-0001](ITER-0001-procrastinate-as-the-job-queue-system.md) — accepted, specified — Procrastinate as the job queue system
- [ITER-0002](ITER-0002-sqlalchemy-and-alembic.md) — accepted, specified — SQLAlchemy in async mode on Psycopg 3, with Alembic revisions
- [ITER-0003](ITER-0003-pytest-for-tests.md) — accepted, specified — pytest for tests
- [ITER-0004](ITER-0004-pydantic-for-inputs-and-saved-states.md) — accepted, specified — Pydantic models for inputs and saved states

### BASE — from the template

- [BASE-0001](BASE-0001-docs-checked-and-rendered-by-docspecsite.md) — accepted, implemented — Docs are checked and rendered by docspecsite
- [BASE-0002](BASE-0002-quality-gate-no-mistakes-and-prek.md) — accepted, specified — Quality gate: review before commit, prek on commit, CI after push
- [BASE-0003](BASE-0003-docker-compose-as-entry-point.md) — accepted, implemented — docker compose as the single entry point
- [BASE-0004](BASE-0004-mdformat-for-markdown.md) — accepted, implemented — mdformat for Markdown
- [BASE-0005](BASE-0005-semver-from-git-tags.md) — accepted, specified — Semantic versions tied to public-interface compatibility, defined only by git tags
- [BASE-0006](BASE-0006-projects-created-with-copier.md) — accepted, implemented — Projects are created from the template with Copier

### PYRF — Pyrefly option

- [PYRF-0001](PYRF-0001-pyrefly-language-server.md) — accepted, implemented — Pyrefly language server for agents

### PYCHK — prebuilt Python checks

- [PYCHK-0001](PYCHK-0001-prebuilt-python-checks.md) — accepted, implemented — Prebuilt Python checks: a template-owned Ruff base, the rest rendered once
