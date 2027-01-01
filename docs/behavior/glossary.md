---
title: Glossary — product terms
summary: Plain-language meanings of the words used to describe the product.
layer: behavior
components: []
tags: [glossary]
related:
  - behavior/jobs.md
  - meta/glossary.md
  - architecture/glossary.md
---

# Glossary — product terms

Plain-language meanings of product words.
Developer terms are in [architecture/glossary.md](../architecture/glossary.md), and documentation terms are in [meta/glossary.md](../meta/glossary.md).

- **External service**: anything outside the host app that a job calls ([how jobs run](jobs.md#what-it-does)).
- **Host app**: the app that uses this package; not a server ([how jobs run](jobs.md#what-it-does)).
- **Job**: long work that a host app hands over to be done in the background, in small steps ([how jobs run](jobs.md)).
- **Operator**: whoever runs a host app ([how jobs run](jobs.md#what-it-does)).
- **Resource**: one thing that jobs read or change, such as one document ([how jobs run](jobs.md#what-it-does)).
- **Step**: one small part of a job, such as fetching one page of a list ([how jobs run](jobs.md#what-it-does)).
- **Tenant**: whose work a job does, such as one user or one customer of the host app ([how jobs run](jobs.md#what-it-does)).
- **Worker**: the program of a host app that runs its jobs in the background ([how jobs run](jobs.md#what-it-does)).
