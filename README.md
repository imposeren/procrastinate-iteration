# procrastinate-iteration

Interruptible, resumable background jobs for Python on PostgreSQL, built on Procrastinate: long jobs run in small steps, save their progress, and continue after a restart, a deploy or a rate limit.

It is an extension for [Procrastinate](https://github.com/procrastinate-org/procrastinate), inspired by Shopify's [job-iteration](https://github.com/Shopify/job-iteration).
It is an independent project, not maintained by the Procrastinate team.

The package runs inside the host app, which is the app that uses this package, not a server.
The host app describes its jobs in code, and the package runs them in the host app's own processes and PostgreSQL database.
How to set it up is in [docs/architecture/setup.md](https://github.com/imposeren/procrastinate-iteration/blob/main/docs/architecture/setup.md).
A host app may also use Procrastinate directly next to the package, as [Using Procrastinate directly](https://github.com/imposeren/procrastinate-iteration/blob/main/docs/architecture/setup.md#using-procrastinate-directly) says.

The first release is built and not published yet.
It runs latency-sensitive jobs, which should start soon, for example because a person waits for the result.
What comes later is marked so in the docs.

This project is documentation-driven: `docs/` is the spec ([docs/](https://github.com/imposeren/procrastinate-iteration/blob/main/docs/index.md)).
It was created from [docs-driven-template](https://github.com/imposeren/docs-driven-template) with Copier.
`.copier-answers.yml` records the template version and the answers.

Before its `v1.0.0`, a new minor version of `procrastinate-iteration` can break things.
Which releases work together, and how to get past such a version, is in [docs/architecture/migrations.md](https://github.com/imposeren/procrastinate-iteration/blob/main/docs/architecture/migrations.md).

## Contributing

The project takes no outside contributions yet: among other things, it has no contributor licence agreement yet.
Issues are welcome.

Set up your machine with [docs/guides/contributor-setup.md](https://github.com/imposeren/procrastinate-iteration/blob/main/docs/guides/contributor-setup.md).

## License

MIT, see [LICENSE](https://github.com/imposeren/procrastinate-iteration/blob/main/LICENSE).
