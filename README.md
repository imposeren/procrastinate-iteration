# procrastinate-iteration

Interruptible, resumable background jobs for Python on PostgreSQL, built on Procrastinate: long jobs run in small steps, save their progress, and continue after a restart, a deploy or a rate limit.

It is an extension for [Procrastinate](https://github.com/procrastinate-org/procrastinate), inspired by Shopify's [job-iteration](https://github.com/Shopify/job-iteration).
It is an independent project, not maintained by the Procrastinate team.

Nothing is built yet: the docs describe the target.

This project is documentation-driven: `docs/` is the spec ([docs/](docs/index.md)).
It was created from [docs-driven-template](https://github.com/imposeren/docs-driven-template) with Copier.
`.copier-answers.yml` records the template version and the answers.

Before its `v1.0.0`, a new minor version of `procrastinate-iteration` can break things.
Which releases work together, and how to get past such a version, is in [docs/architecture/migrations.md](docs/architecture/migrations.md).

## Contributing

The project takes no outside contributions yet: among other things, it has no contributor licence agreement yet.
Issues are welcome.

Set up your machine with [docs/guides/contributor-setup.md](docs/guides/contributor-setup.md).

## License

MIT, see [LICENSE](LICENSE).
