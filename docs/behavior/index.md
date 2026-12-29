---
title: Behavior
summary: Plain-language overview of the package — what a project can do with it and why.
layer: behavior
status: specified
milestone: first-release
priority: must
components: []
tags: [overview]
related:
  - scenarios/index.md
  - architecture/index.md
---

# Behavior

Some work takes too long for the moment in which a person asks for it, such as reading a long list from another company's service page by page.
A project hands such work to this package as a job.
The job runs in small steps in the background, saves how far it got, and goes on after a restart, a crash or a wait that the other service asks for.
So the project loses no work, and the people who use it can see how far it is.

## Docs in this folder

- [How jobs run](jobs.md) — What a project gets when it runs its long work as jobs of this package.
- [Glossary — product terms](glossary.md) — Product terms in plain language.
