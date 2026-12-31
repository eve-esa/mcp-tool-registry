# Skills

A skill is a folder of instructions that an agent reads when a task needs it. It tells the agent how to do one kind of job: which tools to call, in which order, what to check and how to present the result. A skill can also carry scripts, reference documents and templates.

Every skill here follows the open [Agent Skills](https://agentskills.io/specification) format, so the same folder works in EVE, Claude Code, Codex, GitHub Copilot and other agents that support it.

## Skills

| Skill | What it does | Servers it uses |
|---|---|---|
| [`burn-severity`](burn-severity) | Assess wildfire burn severity (dNBR/NBR severity classes, approximate area per class) from EFFIS burnt-area perimeters and Sentinel-2 metrics | `effis` |

## Layout

```
skills/
    my-skill/
        SKILL.md          # Required: name, description, then the instructions
        CITATION.cff      # Required: the authors
        scripts/          # Optional: code the agent can run
        references/       # Optional: documents the agent reads when it needs them
        assets/           # Optional: templates, data files, images
```

An agent first sees only each skill's `name` and `description`. It opens `SKILL.md` when a request matches the description, and opens the other files only when the instructions point to them.

## Use a skill

Copy the skill's folder into the skills folder of your agent. For example:

| Agent | Project folder | Personal folder |
|---|---|---|
| Claude Code | `.claude/skills/<name>/` | `~/.claude/skills/<name>/` |
| Codex | `.agents/skills/<name>/` | `~/.agents/skills/<name>/` |

```bash
git clone https://github.com/eve-esa/mcp-tool-registry.git
cp -r mcp-tool-registry/skills/my-skill ~/.claude/skills/
```

When a skill calls tools from a server in this registry, the agent needs that server too. See [Quick start](../README.md#quick-start) to run one.

## Skills in EVE

When a pull request that adds or changes `skills/<name>/` is merged, the [Sync back offices](../.github/workflows/sync-backoffice.yml) workflow sends the folder to the EVE back offices, and the skill becomes available in EVE. Deleting the folder removes it. For now dev and staging receive skills; production follows. In production a new skill starts disabled, until the EVE team turns it on.

## Contribute

See [CONTRIBUTING.md](CONTRIBUTING.md).
