---
title: "ITER-0003: pytest for tests"
summary: The package's code is tested with pytest.
layer: architecture
status: specified
decision: accepted
date: 2026-12-29
components: [dev-environment, test-helpers]
tags: [adr, testing, python]
related:
  - architecture/jobs/testing.md
  - architecture/quality-gate.md
  - architecture/dev-environment.md
---

# ITER-0003: pytest for tests

## Context

The package is built test-first ([agents/working-from-specs.md](../../agents/working-from-specs.md#implementing-a-specified-doc)), so it needs a test framework.
Its tests are async, need a PostgreSQL database, and run on two versions of Python.
The package also offers test helpers to the authors of job definitions, who may use any framework.

## Options considered

1. **`pytest`** — the de facto standard Python test runner: plain `assert`, fixtures for things such as a prepared database, parametrized tests, and plugins, for async tests among others.
   It is one more dependency, but only for development.
2. **The standard library's `unittest`** — no dependency, and it has a test class for async code.
   It is more verbose, has no fixtures, and its parametrization is weaker.
   The package would most likely move to `pytest` later, leaving two styles in one repo.

## Decision

Option 1, `pytest`, in the `dev` dependency group of [`pyproject.toml`](../../../pyproject.toml), so it is never a dependency of an installed package.

## Consequences

- One test style for all Python code, run in the dev containers ([the test services](../dev-environment.md#the-test-services)).
- The package's public [test helpers](../jobs/testing.md) import nothing from `pytest`, so a project with another framework can use them.
- What the package's own tests share stays in `tests/conftest.py`, and not in the package.
