"""Interruptible, resumable background jobs for Python on PostgreSQL, built on Procrastinate.

A host app (the app that uses this package; not a server) writes a `JobDefinition` for each kind of job, registers it
with its `JobScheduler`, and submits work for a tenant. A worker runs a submitted job in small job iterations, saves its
state between them, and goes on from that state after a restart, a deploy or a rate limit.

This module exports nothing. A host app imports each name from the public module of its topic: `scheduler`, `settings`,
`definitions`, `submitted_jobs`, `usage_guard`, `publishing`, `job_context`, `errors`, or `testing` for its tests.
A module whose name starts with an underscore is private.
The package logs under the logger name `procrastinate_iteration`.

Docs: architecture/jobs/interfaces.md#the-modules
Docs: architecture/setup.md
"""
