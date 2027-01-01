---
title: Development environment
summary: How the project runs on a developer's machine — Docker Compose as the single entry point, and what the host needs.
layer: architecture
status: implemented
milestone: foundation
priority: must
components: [dev-environment]
tags: [docker, compose, local-dev]
related:
  - architecture/decisions/BASE-0003-docker-compose-as-entry-point.md
  - architecture/decisions/PYCHK-0001-prebuilt-python-checks.md
  - architecture/decisions/ITER-0003-pytest-for-tests.md
  - architecture/decisions/ITER-0005-hatchling-as-build-backend.md
  - architecture/docs-tooling.md
  - architecture/quality-gate.md
  - guides/contributor-setup.md
---

# Development environment

The docs tools and the tests run through **Docker Compose**, defined in `compose.yaml` at the repo root, and [Services](#services) lists what it runs.
The commit hooks, and `uv` through them, run with `prek` on the host, and the type check among them runs in a [test container](#the-test-services).
Once the project has [CI](quality-gate.md#ci-after-push), it uses the same images.
Rationale: [BASE-0003](decisions/BASE-0003-docker-compose-as-entry-point.md) (an [architecture decision record](../meta/glossary.md#adr)).

## Host requirements

| Tool | Required | Why |
| -- | -- | -- |
| Docker Engine + Compose v2 | yes | Runs the [services](#services). |
| Git | yes | Source and doc versions. |
| `prek` | yes, for contributors | Commit hooks ([quality-gate.md](quality-gate.md)). |
| Pyrefly | only for agent-assisted work | The language server that agents use ([PYRF-0001](decisions/PYRF-0001-pyrefly-language-server.md)). |
| `uv` | only for a global install of Pyrefly | Installs Pyrefly globally ([setup guide](../guides/contributor-setup.md#steps)). |

## Dependency cooldown

The project's `pyproject.toml` sets these keys under `[tool.uv]` ([PYCHK-0001](decisions/PYCHK-0001-prebuilt-python-checks.md)):

```toml
[tool.uv]
required-version = ">=0.13.7"
exclude-newer = "14 days"
```

- `exclude-newer = "14 days"`: `uv lock` takes only package versions uploaded to the index at least 14 days before it resolves, for direct and transitive dependencies ([uv docs at tag 0.13.7, "Dependency cooldowns"](https://github.com/astral-sh/uv/blob/0.13.7/docs/concepts/resolution.md#dependency-cooldowns)).
  `uv.lock` records the span (`exclude-newer-span = "P14D"` under `[options]`), not a date, so `uv lock --check` stays satisfied as time passes.
  `uv` resolves again only on `--upgrade`, `--refresh` or a changed requirement.
  Whatever installs from the lock (`uv sync`, the project's containers, and CI once the project has it) gets what the lock holds.
- `required-version = ">=0.13.7"`: 0.13.7 is the `uv` version the commit hooks pin, with which the cooldown was checked.
  An older `uv`, from 0.9.17 on, stops with `uv`'s version error instead of locking.
  `uv` before 0.9.17 cannot read the span: it only warns that it cannot parse `pyproject.toml`'s settings, ignores the floor with them, and locks without the cooldown.
  The `uv-lock` commit hook ([quality-gate.md](quality-gate.md#prek-on-commit)) then reports the lock as out of date.

The lock is written with the `uv` that the `uv-lock` hook pins, so `uv` on the host is optional for writing the lock: `prek exec uv-lock -- uv lock`.
The same form runs any other `uv` command, such as `prek exec uv-lock -- uv lock --upgrade`.
A new project writes its first lock this way, after setting `requires-python` in `pyproject.toml` to its Python version.
The `uv-lock` hook fails until `uv.lock` exists.

A release needed sooner (a security fix, or a requirement only a newer version meets) is let through for its package alone with an `exclude-newer-package` entry under `[tool.uv]` that gives a shorter duration, e.g. `exclude-newer-package = { setuptools = "2 days" }`.
The value is not `false`, which would lift the cooldown for that package for good.
The entry is removed in the first `uv lock --upgrade` after that release is older than 14 days.
Nothing removes it automatically, because exemptions are rare enough to track by hand.

## Services

| Service | Profile | Purpose |
| -- | -- | -- |
| `docs` | `docs` (run-once) | Any `docspecsite` command, e.g. `docker compose run --rm docs list --status specified`. Built from `docspecsite`'s repo at the pinned tag ([docs-tooling.md](docs-tooling.md#version)). |
| `docs-check` | `docs` (run-once) | `docspecsite check` |
| `docs-build` | `docs` (run-once) | `docspecsite build` → `./site` |
| `docs-serve` | `docs` | Pinned official Caddy image (`caddy:2.11.8`) serving `./site` with `docker/docs-serve/Caddyfile`, published on the host as **`127.0.0.1:8071`**. |

`docs-serve` takes `./site` and the `Caddyfile` from the repo mounted read-only, so Docker never creates a root-owned `./site`, and an edited `Caddyfile` is picked up after a restart.
Before the first `docs-build` there are no pages to serve, so every address answers "not found" until `docs-build` has run.
`docs-serve` sends pages with `Cache-Control: no-cache`, so a normal reload shows a rebuilt site.

Conventions:

- The repo is bind-mounted at `/repo` in tool containers.
  Generated output is written to gitignored directories (`site/`, `.docspecsite-cache/`).
- Containers run as the host user's UID/GID (`user: "${UID:-1000}:${GID:-1000}"`) so generated files are not root-owned.
  `bash` and `zsh` do not export `UID`, and `bash` has no `GID`, so without them every container runs as 1000:1000.
  [The setup guide](../guides/contributor-setup.md#steps) has the command that sets them once in `.env` (gitignored).
- Configuration via `.env` (gitignored) with a committed `.env.example`, once there is configuration.
- Run-once tools use `docker compose run --rm <service>`, and long-running ones use `docker compose up`.
- Machine-specific changes go in a `compose.override.yaml`, which Docker Compose loads automatically and Git ignores.
  For example, to build `docspecsite` from a local checkout instead of its Git tag, override `services.docs.build.context`.

### The test services

| Service | Profile | Purpose |
| -- | -- | -- |
| `postgres` | `tests` | PostgreSQL 18 for the tests, with a health check that the test services wait for. Reached by the compose services only. |
| `tests-py311` | `tests` (run-once) | The tests on Python 3.11, the lowest version that the package supports. |
| `tests-py314` | `tests` (run-once) | The tests on Python 3.14, the newest version that they run on. |

`docker compose run --rm tests-py311` runs the whole suite with `pytest` ([ITER-0003](decisions/ITER-0003-pytest-for-tests.md)), and starts `postgres` when it is not up.
`docker compose run --rm tests-py311 pytest <path>` runs a part of it.

The tests run in parallel with `pytest-xdist`, in one process per CPU core (`-n auto` in pytest's settings in `pyproject.toml`).
`-n 0` turns this off, such as to stop at a breakpoint: `docker compose run --rm tests-py311 pytest -n 0 <path>`.
Each test process has a database of its own, whose name is the service's database name plus the name of the process.
So tests that run at the same time never see each other's rows.

- **The image:** each test service has one of its own, with its version of Python, the packages of `uv.lock` and the package itself, which [Hatchling](decisions/ITER-0005-hatchling-as-build-backend.md) builds as an editable install.
- **The database:** each test service has one of its own, so they can run at the same time.
  The environment variable `TEST_DATABASE_URL` of a test service holds the address of its database.
- **The data:** the data of `postgres` is in memory, so the databases are new and empty each time `postgres` starts, and not at each test run.
- **Stopping `postgres`:** it keeps running after the tests, and `docker compose --profile tests down` stops it with the rest.
  A plain `docker compose down` leaves it running, since it belongs to a profile.

When the tests are run: [quality-gate.md](quality-gate.md#tests-by-hand).

### Python versions

The package supports Python 3.11 and later, as `requires-python` in `pyproject.toml` says.
These checks keep newer language features and newer parts of the standard library out:

- Ruff takes the lowest version from `requires-python`.
- Pyrefly is set to check for Python 3.11.
- The tests on Python 3.11 find what the other checks miss.

## See also

- [docs-tooling.md](docs-tooling.md) — the docs tool, its pinned version and its settings.
