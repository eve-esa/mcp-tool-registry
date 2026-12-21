# Contributing a Skill

A skill is a folder with a `SKILL.md` file: a name, a description that says when to use it, then the instructions an agent follows. Skills in this registry use the open [Agent Skills](https://agentskills.io/specification) format, so they work in EVE and in any other agent that supports the format.

The rules that apply to every contribution are in the [root contributing guide](../CONTRIBUTING.md). To add an MCP server instead, read [servers/CONTRIBUTING.md](../servers/CONTRIBUTING.md).

---

## Table of Contents

1. [Skill or server?](#skill-or-server)
2. [Folder layout](#folder-layout)
3. [Step-by-step guide](#step-by-step-guide)
4. [Writing a good skill](#writing-a-good-skill)
5. [PR checklist](#pr-checklist)
6. [References](#references)

---

## Skill or server?

| Write a server when | Write a skill when |
|---|---|
| The agent must reach an API, a catalogue, a dataset or a model | The agent already has the tools, but needs a method for a task |
| The work needs credentials, a long-running process or heavy dependencies | The work is a sequence of steps, checks and formulas |
| Example: fetch Sentinel-2 imagery for a bounding box | Example: assess a wildfire's burn severity with the `effis` and `cdse` tools, and report it in a fixed format |

A skill can name tools from servers in this registry. It does not contain a server, and it does not need its own credentials.

---

## Folder layout

```
skills/
    my-skill/
        SKILL.md          # Required: frontmatter and instructions
        CITATION.cff      # Required: the authors
        scripts/          # Optional: code the agent can run
        references/       # Optional: documents the agent reads when it needs them
        assets/           # Optional: templates, data files, images
```

| File | Required | Purpose |
|------|----------|---------|
| `SKILL.md` | Yes | YAML frontmatter (`name`, `description`), then the instructions in Markdown |
| `CITATION.cff` | Yes | Authors in [Citation File Format](https://citation-file-format.github.io/) 1.2.0 |
| `scripts/` | No | Code the instructions tell the agent to run. EVE runs it in a sandbox |
| `references/` | No | Longer documents, such as a product specification or a table of thresholds |
| `assets/` | No | Templates, small data files and images the skill uses |

`SKILL.md` is the skill's documentation. Do not add a `README.md`.

---

## Step-by-step guide

### 1. Create the skill directory

```bash
mkdir skills/my-skill
```

The directory name is the skill name. The [Agent Skills specification](https://agentskills.io/specification) sets the rules:

- 1 to 64 characters;
- lowercase letters, digits and hyphens only;
- no hyphen at the start or the end, and no two hyphens in a row;
- the same as the `name` field in `SKILL.md`.

Use `burn-severity`, not `burn_severity` or `BurnSeverity`. Skills use hyphens, while servers use underscores: each follows its own standard.

### 2. Write `SKILL.md`

```markdown
---
name: burn-severity
description: Assess the burn severity of a wildfire from Sentinel-2 imagery and EFFIS burnt areas. Use when the user asks how badly an area burned, or for dNBR, NBR or burn severity classes of a fire.
license: Apache-2.0
---

# Burn severity

## When to use
...

## Steps
1. Call `geocode_place` (server `geocode`) to get the area's bounding box.
2. Call `get_effis_burnt_areas` (server `effis`) for the fire's perimeter and dates.
3. ...

## Output
...
```

Frontmatter fields:

| Field | Required | Rules |
|---|---|---|
| `name` | Yes | Same as the directory name. See step 1 |
| `description` | Yes | 1 to 1024 characters. Says what the skill does **and** when to use it |
| `license` | No | `Apache-2.0`, the license of this repository |
| `compatibility` | No | Up to 500 characters. Only when the skill needs something specific, such as a server from this registry or a Python package |
| `metadata` | No | String keys to string values, such as `version: "1.0"` |
| `allowed-tools` | No | Experimental in the specification. Leave it out |

### 3. Add scripts, references and assets (optional)

- Refer to every file by its path relative to the skill folder, such as `scripts/classify.py` or `references/thresholds.md`. Keep each file one level below `SKILL.md`.
- A script must run on its own or list its dependencies with pinned versions at the top of the file.
- A script must not read secrets, write outside its working directory, or download large files.

### 4. Add `CITATION.cff`

Every skill credits its authors, as servers do. See `servers/effis/CITATION.cff` for a full example.

```yaml
cff-version: 1.2.0
message: If you use this skill, please cite it using the metadata from this file.
type: software
title: Burn severity
abstract: >-
  Assess the burn severity of a wildfire from Sentinel-2 imagery and EFFIS
  burnt areas.
authors:
  - given-names: Jane
    family-names: Doe
    alias: janedoe                                  # your GitHub username
    affiliation: University of Somewhere
keywords:
  - earth-observation
  - agent-skill
license: Apache-2.0
repository-code: https://github.com/eve-esa/mcp-tool-registry/tree/main/skills/burn-severity
```

The rules are the same as for servers: `cff-version`, `message`, `title` and at least one author are required, and only keys defined by CFF are allowed. See [Add CITATION.cff](../servers/CONTRIBUTING.md#6-add-citationcff-attribution) in the server guide.

### 5. List the skill in `skills/README.md`

Add one row to the table in [skills/README.md](README.md): the skill, one line on what it does, and the servers it uses.

### 6. Validate

CI does not check skills yet. Run both checks yourself before you open the pull request:

```bash
pip install skills-ref==0.1.1 -r scripts/requirements.txt

# SKILL.md: frontmatter, name rules, and name equal to the directory
agentskills validate skills/my-skill

# CITATION.cff: valid CFF 1.2.0
python -c "import sys; sys.path.insert(0, 'scripts'); from pathlib import Path; from citation import load_cff, validate_cff; print(validate_cff(load_cff(Path('skills/my-skill/CITATION.cff'))) or 'valid')"
```

The `skills-ref` package installs the `agentskills` command.

### 7. Test it with an agent

Copy the folder into an agent's skills folder, for example `~/.claude/skills/` for Claude Code. Start the servers the skill uses (see [Quick start](../README.md#quick-start)). Then:

1. Ask a question the description should match. Check that the agent opens the skill.
2. Ask a question it should not match. Check that the agent does not open it.
3. Follow one full run and check that the result matches what the skill asks for.

### 8. Open the pull request

Create a branch, commit the skill directory and the row in `skills/README.md`, and open a pull request against `main`. One skill per pull request.

After the merge, the [Sync back offices](../.github/workflows/sync-backoffice.yml) workflow sends the skill to the EVE back offices. See [Skills in EVE](README.md#skills-in-eve).

---

## Writing a good skill

- **The description decides when the skill is used.** An agent sees only the `name` and `description` of every skill until one matches. Name the task, the data and the words a user would type.
- **Keep `SKILL.md` short.** Under 500 lines and about 5,000 tokens. Move long tables, specifications and examples into `references/`. The agent opens them only when the instructions send it there.
- **Name tools exactly.** Write the tool name as the server exposes it, and say which server it comes from: `get_effis_burnt_areas` (server `effis`).
- **Write steps, not background.** Numbered steps, the checks after each one, and the format of the answer.
- **Say what to do when something fails.** An empty search, a missing date or a tool error: tell the agent what to try next and what to tell the user.
- **Give units and sources.** State the unit of every number and where every threshold comes from.

---

## PR checklist

Copy this checklist into your PR description:

```markdown
### Checklist

- [ ] PR adds or changes only one directory under `skills/`
- [ ] Directory name is lowercase letters, digits and hyphens, and equals `name` in `SKILL.md`
- [ ] `description` says what the skill does and when to use it
- [ ] `SKILL.md` is under 500 lines; long material is in `references/`
- [ ] Every tool the skill names exists, with its server named
- [ ] `CITATION.cff` lists all authors and is valid CFF 1.2.0
- [ ] `agentskills validate skills/<name>` passes
- [ ] No secrets, keys or tokens in any file
- [ ] No files larger than 5 MB
- [ ] Row added to the table in `skills/README.md`
- [ ] Tested with an agent: it opens the skill on a matching question, and not on an unrelated one
```

---

## References

- [Agent Skills specification](https://agentskills.io/specification): the `SKILL.md` fields and the folder layout
- [skills-ref](https://pypi.org/project/skills-ref/): the reference validator, which installs the `agentskills` command
- [anthropics/skills](https://github.com/anthropics/skills): example skills
- [Citation File Format 1.2.0](https://github.com/citation-file-format/citation-file-format/blob/1.2.0/schema-guide.md): the `CITATION.cff` keys
