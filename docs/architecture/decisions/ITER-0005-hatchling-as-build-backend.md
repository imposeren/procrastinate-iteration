---
title: "ITER-0005: Hatchling as the build backend"
summary: Hatchling builds the package's wheel and source distribution.
layer: architecture
status: implemented
date: 2026-12-29
components: [dev-environment, deploy]
tags: [adr, python, packaging]
related:
  - architecture/dev-environment.md
  - architecture/versioning.md
  - architecture/decisions/BASE-0005-semver-from-git-tags.md
---

# ITER-0005: Hatchling as the build backend

## Context

A Python package needs a build backend, which turns the repo into the files that a host app installs.
These points decide between the backends:

- The package is pure Python in a `src` layout.
- Its [Alembic revisions](../migrations.md#the-revisions) lie as files in a folder inside the package, and an installed package has to hold all of them.
- The version comes from the Git tag ([BASE-0005](BASE-0005-semver-from-git-tags.md)).

## Options considered

Each option built a small package with a `src` layout and a folder of revisions, on 2026-12-29, and its docs were read at the same version on that day.

1. **Hatchling** (1.33.0).
   It finds the package in `src` by the project's name ([its docs on wheels](https://github.com/pypa/hatch/blob/hatchling-v1.33.0/docs/plugins/builder/wheel.md#default-file-selection)), and in the build of the small package took in every file of the package's folder with no setting.
   The plugin `hatch-vcs` (0.5.0) reads the version from the Git tag ([its README](https://github.com/ofek/hatch-vcs/blob/v0.5.0/README.md#version-source)).
   It leaves out files that `.gitignore` names ([its docs on builds](https://github.com/pypa/hatch/blob/hatchling-v1.33.0/docs/config/build.md#vcs)).
2. **`uv`'s own build backend, `uv_build`** (0.14.0).
   It expects a `src` layout, supports pure Python only, and in the build of the small package took in every file with no setting ([its docs](https://github.com/astral-sh/uv/blob/0.14.0/docs/concepts/build-backend.md)).
   It is fast, and `uv` is the project's package manager already.
   It takes no version from a Git tag: a build with `dynamic = ["version"]` in `pyproject.toml` fails, since it wants a fixed `version` there.
3. **`setuptools`** (84.2.1).
   It finds a package in `src` ([its docs on package discovery](https://github.com/pypa/setuptools/blob/v84.2.1/docs/userguide/package_discovery.rst)), and `setuptools-scm` (10.3.4) reads the version from the Git tag.
   Without `setuptools-scm` or a `MANIFEST.in`, the build left out a file in the package's folder that is no Python file.

## Decision

Option 1, Hatchling.
It needs no setting for the package's layout and files, and one plugin gives it the version from the Git tag.
`uv_build` would do for everything but the version, for which a step of our own would have to write each tag into `pyproject.toml`.
`setuptools` does the same work as Hatchling, with a rule for files that are no Python files that is easy to miss.

## Consequences

- `pyproject.toml` names `hatchling` under `[build-system]`, and a host app that installs the package needs nothing of it at run time.
- A file that `.gitignore` names is missing from the built package, so no pattern there may match a file that the package needs.

### The version from the Git tag

- The plugin `hatch-vcs` gives the build its version from the Git tag.
- A build from a Git checkout needs the tags, which a shallow clone lacks.
