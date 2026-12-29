---
title: Roadmap
summary: The project's milestones in order, each with its goal.
layer: root
status: draft
components: []
tags: [overview, roadmap]
related:
  - meta/lifecycle.md
---

# Roadmap

Milestones in the order they are reached.
A milestone is a target state, not a list of tasks: it is reached when nothing that is due in it with the priority `must` is left to build ([meta/lifecycle.md](meta/lifecycle.md#using-status-as-a-task-list)).
Milestone ids (the values used in the `milestone` field) never change once used.

| Id | Goal |
| -- | -- |
| `foundation` | The project's machinery works: docs tooling, development environment, quality gate and CI. |
| `first-release` | Jobs of one step after another that save their progress, survive a killed worker and wait out a rate limit. |
| `later` | Wanted or maybe wanted, not prioritized yet, as the list below the table says. |

The `later` row in detail:

- Joining a job's submit to a caller's transaction without SQLAlchemy, such as on a plain `psycopg` connection.
- [Periodic tasks](architecture/jobs/periodic-tasks.md) — work at set times that a project declares in code.
- [Schedules that people set](architecture/jobs/schedules.md) — stored schedules that start a job when they are due.
- [Workflows](architecture/jobs/workflows.md) — a job of several stages, with work that runs side by side.

What `later` means, and when an item leaves it, is in [meta/lifecycle.md](meta/lifecycle.md#the-later-milestone).
