---
title: Quality gate
summary: How every change is checked on its way into the project, by people, agents and automatic checks.
layer: architecture
status: [implemented, specified]
milestone: foundation
priority: must
components: [quality-gate]
tags: [quality, git-hooks, review, agents]
related:
  - architecture/decisions/BASE-0002-quality-gate-no-mistakes-and-prek.md
  - architecture/decisions/BASE-0004-mdformat-for-markdown.md
  - architecture/decisions/PYCHK-0001-prebuilt-python-checks.md
  - architecture/decisions/ITER-0003-pytest-for-tests.md
  - architecture/dev-environment.md
  - architecture/ruff-rules.md
  - architecture/docs-tooling.md
  - guides/contributor-setup.md
---

# Quality gate

Changes pass two checkpoints from the start: **review** before they are committed, and **`prek`** hooks when committing (seconds, deterministic).
[**CI**](#ci-after-push) after the push becomes the third once the project adds it.
Rationale: [BASE-0002](decisions/BASE-0002-quality-gate-no-mistakes-and-prek.md) (an [architecture decision record](../meta/glossary.md#adr)).

## prek (on commit)

[`prek`](https://github.com/j178/prek), a fast drop-in reimplementation of `pre-commit`, runs these checks on every commit.
[`.pre-commit-config.yaml`](../../.pre-commit-config.yaml) says what each hook runs and for which files, and [`prek`'s docs](https://prek.j178.dev/) say how it works.

| Hook | Checks |
| -- | -- |
| `docs-check` | The docs' front matter, links, indexes and vocabulary ([docs-tooling.md](docs-tooling.md)). |
| `mdformat` | Consistent Markdown, never re-wrapping lines ([BASE-0004](decisions/BASE-0004-mdformat-for-markdown.md)). |
| `no-fixed-config-dir` | The Claude Code config directory is written as `${CLAUDE_CONFIG_DIR:-~/.claude}`, never as a fixed path. |
| standard hygiene | Whitespace, YAML validity and large files. |
| `ruff-check`, `ruff-format` | Python style and common bugs ([ruff-rules.md](ruff-rules.md), [PYCHK-0001](decisions/PYCHK-0001-prebuilt-python-checks.md)). |
| `pyrefly-check` | Python types ([PYCHK-0001](decisions/PYCHK-0001-prebuilt-python-checks.md)), on final commits only, as below. |
| `uv-lock` | `uv.lock` matches `pyproject.toml`, dependency cooldown included ([dev-environment.md](dev-environment.md#dependency-cooldown)). |

A project adds the hooks for its other languages and tools (linters, formatters, type checkers) next to these, with an ADR for each tool choice.

For most hooks the host needs only `prek`, which creates the environment that each of them runs in.
The exception is `pyrefly-check`, which runs in a [test container](dev-environment.md#the-test-services), where the project's packages are installed, and so needs Docker.
It starts no database.
A rebase does not run the hooks.
[The setup guide](../guides/contributor-setup.md#daily-use) has the command that checks the files of a rebased branch.

A commit whose message starts with `wip:` (work in progress) skips slow checks, and `pyrefly-check` is the one such check.
It is a `commit-msg` hook, since only that stage sees the message: it skips a `wip:` commit and runs on every other one.
It checks the whole project, and a plain `prek run` leaves it out.
So the hook also has an entry in the `manual` stage, which the [full checks](../guides/contributor-setup.md#full-checks) run.
The comments in `.pre-commit-config.yaml` say why.

### Hooks by hand

`prek run` runs the hooks of a commit on the staged files, without `pyrefly-check`.
`prek run --stage manual` adds `pyrefly-check` and the [tests](#tests-by-hand), with one hook for each tested Python version.
Each of them runs only when a file that can change its result is among the files of the run.
A hook's name after `run` runs that hook alone, such as `prek run --stage manual --all-files pyrefly-check`.
`--all-files` makes it run whatever is staged.

## Tests by hand

The tests ([ITER-0003](decisions/ITER-0003-pytest-for-tests.md)) do not run on a commit: work in progress is committed often, and a test run would slow down each of those commits.
Whoever makes a change, a person or an agent, runs them in the [test services](dev-environment.md#the-test-services):

- **When a piece of work is done:** the tests of what changed, with `docker compose run --rm tests-py314 pytest <path>`.
- **Before a branch is merged:** the full suite on every tested Python version, with `docker compose run --rm tests-py311` and `docker compose run --rm tests-py314`.
  `prek run --stage manual --all-files` runs both, with every hook.

The full suite's run on Python 3.14 measures the coverage of the tests and writes it to `.coverage-reports/coverage.xml`, which shows the changed lines that no test ran.
`uvx diff-cover==12.0.0 .coverage-reports/coverage.xml --compare-branch=main --include-untracked` lists these lines.
A run of single test files measures nothing and leaves the report as it is.

## Review (before commit)

Every change is reviewed against the docs it implements before it is committed: does the code do what its `specified` docs say, are statuses honest (`specified` → `implemented`), and does nothing contradict an `implemented` doc ([agents/working-from-specs.md](../agents/working-from-specs.md))?
Agent work gets two agent reviews, a spec review and a code review, each in a fresh context, as [Implementing a `specified` doc](../agents/working-from-specs.md#implementing-a-specified-doc) describes.
The maintainer's review comes after them.
Nothing is committed before all of them.
The spec review and the maintainer's review also read the project's [review checklist](review-checklist.md) of steps no tool can detect.
A change that alters behavior is checked through its tests and also live: the changed command or endpoint is run, and its output is inspected.

Pushing goes straight to `origin`, because there is no separate push gate.

## CI (after push)

> **Not built yet.**
> **Milestone:** `later`

CI (continuous integration) reruns the `prek` hooks and the tests on every push, as the backstop for anything committed without them.
For `pyrefly-check`, CI runs the entry that the hook has in the `manual` stage.
The CI system is the project's own choice, recorded in an ADR.

A new project has no CI, and usually adds it later.
Until then, the [full checks](../guides/contributor-setup.md#full-checks) are run by hand.

## See also

- [docs-tooling.md](docs-tooling.md) — the `docspecsite check` command.
