# Contributing

This registry holds two kinds of contributions. Each has its own guide:

| You want to add | Folder | Guide |
|---|---|---|
| An **MCP server**: tools an agent calls over the Model Context Protocol | `servers/<name>/` | [servers/CONTRIBUTING.md](servers/CONTRIBUTING.md) |
| A **skill**: a folder of instructions, and optional scripts, that an agent reads when a task needs it | `skills/<name>/` | [skills/CONTRIBUTING.md](skills/CONTRIBUTING.md) |

Write a server when the agent needs to reach data or a service it cannot reach on its own: an API, a catalogue, a model. Write a skill when the agent already has the tools, but needs to know how to use them for a task: which steps, in which order, with which checks.

## Rules for every contribution

- **One item per pull request.** A pull request adds or changes one server or one skill.
- **Open the pull request against `main`.** Branch from an up-to-date `main` and keep the branch to one change.
- **Credit the authors in `CITATION.cff`.** Every server and every skill has one, in [Citation File Format 1.2.0](https://citation-file-format.github.io/). List every person who should be credited and put each person's GitHub username in `alias`.
- **No secrets.** Do not commit `.env` files, keys, tokens or credentials. A server declares the secrets it needs in `.env.template`; a skill never needs one.
- **No file larger than 5 MB.**
- **Apache 2.0.** Your contribution is released under the [license](LICENSE) of this repository.

## What CI checks

CI checks pull requests that change `servers/`. It does not check skills yet: a maintainer reviews them by hand. The server checks are listed in [servers/CONTRIBUTING.md](servers/CONTRIBUTING.md#ci-rules-and-pr-checklist), the skill checklist in [skills/CONTRIBUTING.md](skills/CONTRIBUTING.md#pr-checklist).

## Shared infrastructure

`shared/`, `scripts/`, `.github/` and `CODEOWNERS` need a maintainer's approval, as set in [CODEOWNERS](CODEOWNERS). Open an issue first if your change needs one of them.
