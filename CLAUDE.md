# procrastinate-iteration — Claude Code guide

Interruptible, resumable background jobs for Python on PostgreSQL, built on Procrastinate: long jobs run in small steps, save their progress, and continue after a restart, a deploy or a rate limit.
Repo: https://github.com/imposeren/procrastinate-iteration.

**This project is documentation-driven: `docs/` is the spec. Code follows docs.**

## Start here

- Doc map: `docs/index.md`.
  Agent guide: `docs/agents/index.md` (read it before non-trivial work).
- Read **summaries first** and go deeper only as needed: `docs/agents/reading-strategy.md`.
- The same part of the system lives at the **same relative path** in each layer: `docs/behavior/…` (what), `docs/scenarios/…` (exact cases, Gherkin), `docs/architecture/…` (how), plus decisions in `docs/architecture/decisions/`.
- `docs/reference/code/` is **generated** (from the code and docstrings).
  Never hand-edit it, and link to it with `code:<dotted.path>`.
  `docs/reference/external/` is hand-written: facts about the third-party platforms the project depends on.
- Glossaries: `docs/meta/glossary.md` (doc terms), `docs/behavior/glossary.md` (product), `docs/architecture/glossary.md` (technical).
  Spell out or link terms on first use.
- Step-by-step procedures: `docs/guides/`.
- Milestones: `docs/roadmap.md` (docs carry `milestone` + `priority`, except scenario docs and glossaries).
  Its last row, `later`, holds what is not prioritized.
- Nothing is built from a `draft` or `parked-draft` doc (`docs/meta/lifecycle.md#drafts`).
- How docs are written: `docs/meta/index.md`.
  Templates: `docs/meta/templates/`.
- ADRs are numbered `<PREFIX>-NNNN`.
  This repo's prefix is `adr_prefix` in `docspecsite.toml`, and `BASE-*` ADRs come from the template, listed in `external_adr_prefixes` (`docs/meta/structure.md#adr-ids`).

## Hard rules

`docs/agents/index.md#hard-rules` holds the full form of the rules on specs, deleting docs, `status`, technical decisions and committing.
The rules on front matter, links and reviews name the doc that owns them.
The short form here is what every session needs at once.

01. Docs before (or with) code, and code must not contradict an `implemented` doc.
02. **Delete or rename a doc only when the task says so.**
    When the task does not say whether a redirect doc stays in the doc's place, ask.
    The commit message and the links to the doc follow `docs/meta/versioning.md#deleting-and-renaming`.
03. Write docs as the target state in present tense, except in a `draft` or `parked-draft` doc (`docs/meta/lifecycle.md#drafts`).
    No TODOs, change requests or bug reports in docs.
04. Keep `status` honest: `specified` = to do, `changed` = to do over an older form, `implemented` = true in the code.
    A partly built doc lists several and gives the sections that differ status notes (`docs/meta/lifecycle.md#partly-built-docs`).
05. A technical choice not covered by an ADR (architecture decision record, in `docs/architecture/decisions/`) → write an ADR with `status: proposed` and ask.
06. Every doc has front matter (`title, summary, layer, status, components, tags, related`), as `docs/meta/front-matter.md` says.
    Scenario docs and glossaries have no build status (`docs/meta/lifecycle.md#docs-without-a-build-status`).
    Components come from `docs/architecture/components.md`.
07. Body links are relative to the file, and front-matter paths are relative to `docs/`.
    All links must resolve (`docs/meta/linking.md`).
08. Don't commit unless asked.
    Each commit becomes a permanent doc version, so subjects for doc changes describe the spec change (`spec: …`).
09. Before handing code over for review or proposing a commit, run the commit hooks (`prek run` on the staged change), the type check, which `prek run` leaves out (`prek run --stage manual --all-files pyrefly-check`), and the tests, get it reviewed in a fresh context against the docs it implements and the triggered items of `docs/architecture/review-checklist.md`, and its code reviewed separately, and check behavior changes live (`docs/agents/working-from-specs.md#implementing-a-specified-doc`, "Review before a commit").
    Say if the review was skipped, and why.
10. Before removing, reverting or rewriting something done for the work under way (in this session or in this branch's earlier commits) because a rule or an instruction seems to call for it, stop and ask.
    An undo the user asks for covers what was done only for the reason they name.
    A fix that is right on its own stays.

## Design and planning (superpowers skills)

Design → specs → plan, as in `docs/agents/working-from-specs.md#designing-before-specifying`, which overrides the skills' defaults.
An idea goes to a draft doc only when the user asks, and an agent may propose it (`docs/agents/working-from-specs.md#sharing-a-draft-or-an-idea`).
A plan for work that touches two or more docs in one layer, or sections of a partly built doc starts with a task brief from the `task-collector` agent (`docs/agents/working-from-specs.md#preparing-a-task-brief`).
Design notes and plans go to the branch's `notes/<topic>/` folder (`docs/agents/working-from-specs.md#designing-before-specifying`), never `docs/superpowers/`.

## Commands (via docker compose; see docs/architecture/dev-environment.md)

```
docker compose run --rm docs-check                         # validate docs
docker compose run --rm docs check --optional-checks code  # also validate references in the code (if the project uses it)
docker compose run --rm docs list --status specified       # what's left to do
docker compose run --rm docs list --status changed         # what's left to redo
docker compose run --rm docs-build && docker compose up docs-serve   # site on http://127.0.0.1:8071
```

Summary of [The test services](docs/architecture/dev-environment.md#the-test-services) (open it only if you need a fact missing here):

```
docker compose run --rm tests-py314 pytest <path>          # some tests; tests-py311 is the lowest Python version
docker compose --profile tests down                        # stop the test database too
```

Summary of [Hooks by hand](docs/architecture/quality-gate.md#hooks-by-hand) (open it only if you need a fact missing here):

```
prek run --stage manual --all-files                        # every hook, the type check and all tests on both versions
prek run --stage manual --all-files pyrefly-check          # the type check alone
```

Tests are grouped by importance, and each new test carries the marker of its group: `main_case`, `side_case` or `rare_case` (their meanings: [`pyproject.toml`](pyproject.toml)).
In a test file, the tests of one group stand together below one comment line, such as `# ---- Main cases ----`.
When a change edits an older test without a group, move it into its group's section and give it the marker.

Coverage report: `.coverage-reports/coverage.xml`, written by the full suite on Python 3.14, `docker compose run --rm tests-py314` without a command of its own.

Status: the first release is built and not published yet.
What comes after it has the milestone `later` in the docs.

## Agents and skills

- The `spec-writer` agent writes the spec in every layer: behavior, scenarios and architecture docs, `proposed` ADRs, and external platform facts (no code).
- The `task-collector` agent writes the task brief that starts a plan: the docs to build, acceptance criteria, ADRs, open questions, proposed defaults and a reading list (docs only, no code).
- `/new-doc` scaffolds a doc at the right mirrored path with valid front matter.
- The `grammar-check` skill: before documents are handed to the user, run it on them.
