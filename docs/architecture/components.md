---
title: Components
summary: The list of the project's components — the allowed values of the `components` front-matter field and the path segments used across layers.
layer: architecture
status: implemented
components: []
tags: [overview, components]
related:
  - meta/vocabulary.md
  - architecture/index.md
---

# Components

This doc lists the parts of the project, which are used in docs' `components` field and as [mirrored path](../meta/structure.md#mirrored-paths) segments in every layer.
How components work in general, and the components every project has (`docs-system`, `agents`): [meta/vocabulary.md](../meta/vocabulary.md).
Add a component here in the same change that first uses it.

## The package

| Component | Meaning |
| -- | -- |
| `jobs` | A submitted job from its submit to its end, with the loop, the dispatcher, the limits and the recovery. |
| `usage-guard` | The interface through which the job scheduler asks whether a call to an external service may go out. |
| `storage` | The tables, the sessions, the migrations and the migration command. |
| `test-helpers` | The public module for the tests of job definitions. |

## Project infrastructure

| Component | Meaning |
| -- | -- |
| `quality-gate` | Review, commit hooks and, once the project has it, CI. |
| `dev-environment` | Local development setup (Docker Compose). |
| `deploy` | Releasing and deploying the project. |
