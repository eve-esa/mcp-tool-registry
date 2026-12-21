# Contributing a New MCP Server

This repository is a monorepo of [Model Context Protocol](https://modelcontextprotocol.io/) (MCP) servers. Each subdirectory under `servers/` is an independent server that gets packaged into a Docker container and deployed to **AWS Bedrock AgentCore**.

For the protocol itself (tools, resources, prompts, and the loop an agent uses when it calls your server), read the [MCP Handbook](../docs/mcp-handbook.ipynb).

The rules that apply to every contribution, servers and skills alike, are in the [root contributing guide](../CONTRIBUTING.md). To add a skill instead, read [skills/CONTRIBUTING.md](../skills/CONTRIBUTING.md).

---

## Table of Contents

1. [Repository Layout](#repository-layout)
2. [Quick Start](#quick-start)
3. [Step-by-Step Guide](#step-by-step-guide)
4. [Returning Files](#returning-files)
5. [Data Downloaded at Build Time](#data-downloaded-at-build-time)
6. [Local Testing](#local-testing)
7. [Secrets and Environment Variables](#secrets-and-environment-variables)
8. [CI Rules and PR Checklist](#ci-rules-and-pr-checklist)

---

## Repository Layout

```
.github/workflows/
    deploy.yml          # Deploys servers to AgentCore on push to main, and on schedule (deploy.yaml)
    pr-checks.yml       # Validates PRs before merge
    sync-readmes.yml    # Writes server README citation sections after merge
scripts/
    citation.py         # Validates CITATION.cff and generates the README citation section
    deploy_config.py    # Reads servers/<name>/deploy.yaml
    deploy_server.py    # Build + deploy logic (used by CI)
    detect_changed.py   # Detects which servers changed in a push, or are due a scheduled rebuild
    validate_pr.py      # PR validation checks
    schemas/            # Official CFF 1.2.0 JSON Schema
shared/
    Dockerfile          # Shared Dockerfile for all servers
    eve_mcp_runtime/    # Launcher that attaches the files a tool names
servers/
    README.md           # What a server is, and how to run one
    CONTRIBUTING.md     # This guide
    effis/              # Example: Fire Detection server
    eve_retrieval/      # Example: EVE Retrieval server
    my_server/          # <-- Your new server goes here
skills/
    README.md           # The skills, and how to use them
    CONTRIBUTING.md     # How to add an Agent Skill
docs/
    mcp-handbook.ipynb  # Protocol background and the agent loop
    diagrams/           # Mermaid source for the handbook figures
    images/             # Figures for the handbook
ruff.toml               # Linter configuration
CODEOWNERS              # Protects shared infrastructure paths
```

Each server directory contains:

| File | Required | Purpose |
|------|----------|---------|
| `server.py` | Yes | FastMCP entrypoint — the only file the container runs |
| `requirements.txt` | Yes | pip dependencies with version constraints |
| `CITATION.cff` | Yes | Authors and citation metadata in [Citation File Format](https://citation-file-format.github.io/) 1.2.0 |
| `README.md` | No | Server docs; created or extended after merge with an Authors and Citation section from `CITATION.cff` |
| `environment.yaml` | No | User-facing accounts: labels, links, and the header name to send |
| `.env.template` | No | Secret placeholders; CI substitutes them at deploy time |
| `test.py` | No (recommended) | Local test script |
| `Dockerfile` | No | Replaces `shared/Dockerfile`; a server that returns files uses it to start the launcher |
| `deploy.yaml` | No | Rebuilds the server on a schedule, so data its `Dockerfile` downloads stays current |

You may include additional Python modules, data files, or subdirectories — everything in your server folder is copied into the Docker image.

---

## Quick Start

If you want to get going fast, copy this skeleton into `servers/my_server/server.py`:

```python
"""
My Server — MCP Server
======================
Brief description of what this server does.

Tools:
    my_tool — description of the tool

Usage:
    python server.py                                          # stdio transport
    python server.py --transport streamable-http --port 8000  # HTTP transport

Requirements:
    pip install "mcp[cli]>=1.2.0" httpx python-dotenv
"""

from __future__ import annotations

import json
import os
from pathlib import Path

from dotenv import load_dotenv
from mcp.server.fastmcp import FastMCP

_SERVER_DIR = Path(__file__).resolve().parent
load_dotenv(_SERVER_DIR / ".env", override=False)

mcp = FastMCP("My Server", host="0.0.0.0", port=8000, stateless_http=True)


@mcp.tool()
async def my_tool(query: str, limit: int = 10) -> str:
    """Short description of what this tool does.

    Args:
        query: What to search for.
        limit: Maximum number of results to return.

    Returns:
        JSON string with the results.
    """
    results = {"query": query, "results": []}
    return json.dumps(results)


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="My Server")
    parser.add_argument(
        "--transport",
        choices=["stdio", "streamable-http"],
        default="streamable-http",
        help="Transport type (default: streamable-http)",
    )
    parser.add_argument("--port", type=int, default=8000)
    args = parser.parse_args()

    if args.transport == "stdio":
        mcp.run(transport="stdio")
    else:
        mcp.run(transport="streamable-http")
```

And `servers/my_server/requirements.txt`:

```
mcp[cli]>=1.2.0
httpx>=0.27.0
python-dotenv>=1.0.0
```

Add your attribution in `servers/my_server/CITATION.cff` (see [step 6](#6-add-citationcff-attribution)). The server README is generated from it after merge.

Then test locally, build Docker, and open a PR. The rest of this guide explains each piece in detail.

---

## Step-by-Step Guide

### 1. Create the server directory

```bash
mkdir servers/my_server
```

The directory name is the AgentCore runtime name. It must match `[a-zA-Z][a-zA-Z0-9_]{0,47}`: start with a letter, then only letters, digits, and underscores, at most 48 characters. A hyphen is rejected by [`CreateAgentRuntime`](https://docs.aws.amazon.com/bedrock-agentcore-control/latest/APIReference/API_CreateAgentRuntime.html). Use `name_in_satellite`, not `name-in-satellite`. CI checks this.

### 2. Write `server.py`

Use the [Quick Start](#quick-start) skeleton or an existing server like `servers/eve_retrieval/server.py` as a starting point.

Your `server.py` must satisfy these rules (CI enforces them automatically):

- **Instantiate FastMCP** with the exact container settings:

  ```python
  mcp = FastMCP("My Server", host="0.0.0.0", port=8000, stateless_http=True)
  ```

  `host="0.0.0.0"` binds to all interfaces (required inside Docker), `port=8000` matches the shared Dockerfile's `EXPOSE 8000`, and `stateless_http=True` is required by AgentCore.

- **Define at least one tool** using the `@mcp.tool()` decorator. The tool docstring becomes the tool description that LLMs see, so write it clearly.

- **Include a `__main__` block** with both transports:

  ```python
  if __name__ == "__main__":
      import argparse
      parser = argparse.ArgumentParser()
      parser.add_argument("--transport", choices=["stdio", "streamable-http"], default="streamable-http")
      args = parser.parse_args()
      if args.transport == "stdio":
          mcp.run(transport="stdio")
      else:
          mcp.run(transport="streamable-http")
  ```

  `streamable-http` is used in production (AgentCore). `stdio` is for local testing with MCP clients like Cursor.

- **Read secrets from environment variables** (`os.environ`, `os.getenv`), never hardcode them. CI scans your code for inline passwords, API keys, AWS credentials, and tokens.

- **Return files through the launcher** when a tool makes a map, a chart, a CSV, or any other file. See [Returning Files](#returning-files).

### 3. Create `requirements.txt`

List all your dependencies. Every package must have a version constraint:

```
# Good
mcp[cli]>=1.2.0
httpx>=0.27.0

# Bad — will be rejected by CI
httpx
requests
```

Local and editable installs (`-e .`, `file:///...`) are not allowed.

### 4. Create `.env.template` (if your server needs secrets)

Use `${PLACEHOLDER}` syntax for values that should come from GitHub Secrets. Literal defaults (like URLs) are fine:

```
MY_API_KEY=${MY_API_KEY}
MY_API_URL=https://api.example.com
```

Never put actual secret values in this file. See [Secrets and Environment Variables](#secrets-and-environment-variables) for how to get them added.

### 5. Create `environment.yaml` (if a user must supply an account)

This file tells the platform what to show and which name to send. It holds no secret values. Omit it when every tool works without a user account. See `servers/effis/environment.yaml` and `servers/cdse/environment.yaml`.

`.env.template` puts a secret into the server image. `environment.yaml` describes an account the user provides. A server can have one file, both, or neither.

```yaml
services:
  - id: cdse
    label: Copernicus Data Space
    provider: Sentinel Hub
    url: https://dataspace.copernicus.eu/
    tools:
      - compute_metrics
    credentials:
      - header: X-CDSE-Client-Id
        label: Copernicus client ID
        help: OAuth client id from the Sentinel Hub dashboard.
        url: https://shapps.dataspace.copernicus.eu/dashboard/#/account/settings
        secret: false
```

Rules:

- `services` is a list. One entry is one upstream account. A second account is a second entry.
- `id` is a stable slug. `label` is the name in the UI. `provider` is who issues the account. `url` is the account home.
- `tools` lists the MCP tool names that need this account. A tool missing from every list needs no account.
- `credentials` is the fields the user fills in. Each item has `label`, `help`, `url`, and `secret`.
- Set `header` to the HTTP header name the server reads, such as `X-CDSE-Client-Id`.
- `url` on a credential is the page where the user copies that value. `secret: true` means the UI masks it.
- A child account repeats the same keys inside a nested `services` list. Header names stay unique on one server.
- Do not put a real client id or secret in this file.

### 6. Add `CITATION.cff` (attribution)

Every server credits its authors in a `CITATION.cff` file written in [Citation File Format (CFF) 1.2.0](https://github.com/citation-file-format/citation-file-format/blob/1.2.0/schema-guide.md). It is plain YAML that both people and tools can read. We use it to credit you in the server README and, later, in the registry UI. See `servers/effis/CITATION.cff` for a real example.

```yaml
cff-version: 1.2.0
message: If you use this MCP server, please cite it using the metadata from this file.
type: software
title: My Server
abstract: >-
  One paragraph on what the server does. It becomes the README introduction
  when no README exists yet.
authors:
  - given-names: Jane
    family-names: Doe
    alias: janedoe                                  # your GitHub username
    affiliation: University of Somewhere
    orcid: https://orcid.org/0000-0002-1825-0097    # optional, full URL
    email: jane.doe@example.org                     # optional
    website: https://janedoe.dev                    # optional
  - name: Example Lab                               # organisations use `name`
keywords:
  - earth-observation
license: Apache-2.0
repository-code: https://github.com/eve-esa/mcp-tool-registry/tree/main/servers/my_server
```

Rules:

- `cff-version`, `message`, `title`, and at least one entry in `authors` are required.
- List every person who should be credited, in the order you want them shown. Use `alias` for your GitHub username so the README links to your profile.
- If the server implements a paper, add it under [`preferred-citation`](https://github.com/citation-file-format/citation-file-format/blob/1.2.0/schema-guide.md#preferred-citation). The README then asks users to cite that paper.
- Only keys defined by CFF are allowed. CI rejects unknown keys and badly formatted values, such as an ORCID without `https://orcid.org/`.
- The [cffinit](https://citation-file-format.github.io/cffinit/) web form can generate the file for you.

### 7. `README.md` (written for you)

The README's Authors and Citation section is generated from `CITATION.cff`. You do not need to do anything: after your PR is merged, the [Sync server READMEs](../.github/workflows/sync-readmes.yml) workflow writes it and commits it to `main`.

- If `README.md` does not exist, it is created from the CFF `title` and `abstract`, followed by the generated section.
- If you already wrote a `README.md`, the generated section is appended at the end. Your text is never changed.
- The section sits between `<!-- BEGIN GENERATED CITATION ... -->` and `<!-- END GENERATED CITATION -->` markers. Do not edit it by hand. Edit `CITATION.cff` instead; only the text between the markers is replaced.

To preview the result before opening your PR, run it locally (needs `pip install -r scripts/requirements.txt`):

```bash
python scripts/citation.py servers/my_server
```

CI shows a warning, not an error, when the README in your PR is out of date.

### 8. Write `test.py` (recommended)

Create a test script that imports your tools and exercises them locally. See `servers/eve_retrieval/test.py` for an example.

### 9. Test locally

```bash
# stdio mode (for Cursor, Claude Desktop, etc.)
cd servers/my_server
python server.py --transport stdio

# HTTP mode (for curl testing)
python server.py --transport streamable-http
# Then in another terminal:
curl http://localhost:8000/mcp
```

### 10. Test the Docker build

```bash
# From the repository root
docker buildx build -f shared/Dockerfile --build-context runtime=shared servers/my_server/
```

This uses the same Dockerfile that CI uses. If it builds locally, it will build in CI.

When your server folder has its own `Dockerfile`, CI and the deploy build that file instead:

```bash
docker buildx build -f servers/my_server/Dockerfile --build-context runtime=shared servers/my_server/
```

### 11. Submit your PR

Create a branch, commit your server directory, and open a PR against `main`. The automated checks will run and report any issues.

---

## Returning Files

When a tool makes a file, write it to disk and name its absolute path in the result. The shared launcher, `shared/eve_mcp_runtime`, attaches the file before the result leaves the container. EVE stores it as an artifact and shows it in the chat. `servers/effis` works this way. Section 3.5 of the [MCP Handbook](../docs/mcp-handbook.ipynb) explains why.

Do not return a container path from a plain `python server.py`: nothing outside the container can open it. Do not base64-encode the file into the result yourself either.

1. **Write the file outside the server folder, and name it with one object.**

   ```python
   out_dir = Path(os.getenv("MY_SERVER_SAVE_DIR") or Path(tempfile.gettempdir()) / "my_server")
   out_dir.mkdir(parents=True, exist_ok=True)
   path = out_dir / "severity_map.png"
   path.write_bytes(data)
   summary["map"] = {"name": path.name, "path": str(path), "mime_type": "image/png", "bytes": len(data)}
   return json.dumps(summary)
   ```

   A chart drawn in memory is written the same way, with `fig.savefig(path)`. The launcher skips files under the server folder, installed packages, system directories, hidden paths, and key-like names.

2. **Use `fastmcp`.** The launcher loads a `fastmcp.FastMCP` instance, not `mcp.server.fastmcp.FastMCP`. Pin it in `requirements.txt`, as EFFIS does with `fastmcp==4.1.8`. Pass the container settings to `mcp.run`:

   ```python
   from fastmcp import FastMCP

   mcp = FastMCP("My Server")

   if __name__ == "__main__":
       mcp.run(transport="streamable-http", host="0.0.0.0", port=8000, path="/mcp", stateless_http=True)
   ```

   CI looks for `host="0.0.0.0"`, `port=8000`, `stateless_http=True`, and `transport="streamable-http"` anywhere in `server.py`, so this passes the entrypoint check.

3. **Add a `Dockerfile` that starts the launcher.** The shared image runs `python server.py`, which returns the paths and attaches nothing. Copy `shared/Dockerfile` into your server folder and end it as `servers/effis/Dockerfile` does:

   ```dockerfile
   COPY . .
   COPY --from=runtime eve_mcp_runtime /app/eve_mcp_runtime

   EXPOSE 8000

   ENV PYTHONPATH=/app

   CMD ["python", "-m", "eve_mcp_runtime", "server.py"]
   ```

4. **Test through the launcher.**

   ```bash
   cd servers/my_server
   PYTHONPATH=../../shared python -m eve_mcp_runtime server.py --port 8000
   ```

   In the result, the path is now the file name. The file follows as an image block (images) or an embedded resource (any other type). `servers/effis/test_return_files.py` checks the same thing in process.

5. **Stay within the limits.** The launcher attaches at most `MCP_MAX_ATTACHMENTS` files (default 100), each at most `MCP_MAX_ATTACHMENT_BYTES` (default 50 MB). A file past a limit is named in a note. EVE keeps files up to `ARTIFACT_MAX_BYTES` (default 25 MB).

---

## Data Downloaded at Build Time

Some servers need a dataset that is too slow to download on every call, such as the EFFIS burnt-area shapefile. Download it in your server's `Dockerfile`, so it is part of the image. A server is only rebuilt when its code changes, so add `deploy.yaml` to rebuild it on a schedule:

```yaml
# servers/my_server/deploy.yaml
rebuild: daily     # daily | weekly (Mondays)
```

The scheduled deploy runs every day at 04:17 UTC from `main` and rebuilds the servers that are due. Merging a change to `deploy.yaml` alone does not deploy; the next scheduled run does. See `servers/effis/deploy.yaml` and `servers/effis/Dockerfile`.

1. Put the download near the end of the `Dockerfile`, after the dependencies, and make it fail the build when the data is missing (`curl -f`, then `test -f <file>`). A failed build leaves the previous image running.
2. Download only what the server needs. Every rebuild downloads it again.
3. In the server, say how old the data is when a question may need newer data than the image holds.

The deploy keeps the 5 most recent images of each server in ECR: the running one and the 4 before it, for a rollback.

---

## Local Testing

### stdio mode (MCP clients)

If you use Cursor or Claude Desktop, add the server to your MCP client config pointing at `server.py` with `--transport stdio`. The MCP client handles the protocol framing for you.

### HTTP mode (curl)

```bash
cd servers/my_server
python server.py --transport streamable-http

# List tools
curl -X POST http://localhost:8000/mcp \
  -H "Content-Type: application/json" \
  -H "Accept: application/json, text/event-stream" \
  -d '{"jsonrpc": "2.0", "method": "tools/list", "id": 1}'

# Call a tool
curl -X POST http://localhost:8000/mcp \
  -H "Content-Type: application/json" \
  -H "Accept: application/json, text/event-stream" \
  -d '{"jsonrpc": "2.0", "method": "tools/call", "params": {"name": "my_tool", "arguments": {"query": "test"}}, "id": 2}'
```

### Running test.py

```bash
cd servers/my_server
python test.py
```

---

## Secrets and Environment Variables

The deploy pipeline automatically injects secrets at build time:

1. You declare what your server needs in `.env.template`
2. A maintainer adds the corresponding secrets in **GitHub repo Settings > Secrets**
3. At deploy time, CI reads `.env.template`, replaces every `${SECRET_NAME}` with the actual secret value, and writes a `.env` file into the Docker build context

**No workflow changes are needed** when adding new secrets. The pipeline uses `toJson(secrets)` to dynamically resolve all placeholders.

To request new secrets, open an issue or contact a maintainer with:
- The secret name (e.g. `MY_API_KEY`)
- Where to obtain the value
- Which server needs it

### User accounts (`environment.yaml`)

When a person must bring their own account, describe it in `servers/<name>/environment.yaml`. The platform reads that file, shows `label` and `help`, links to `url`, and sends the value under `header`. The file is the source of those names. See [Create `environment.yaml`](#5-create-environmentyaml-if-a-user-must-supply-an-account).

CDSE and EFFIS both read `X-CDSE-Client-Id` and `X-CDSE-Client-Secret` from the request. Neither server reads `CDSE_CLIENT_ID` or `CDSE_CLIENT_SECRET`.

### Per-Request Credential Headers (Proxy Mode)

MCP clients can supply their own upstream API credentials via custom HTTP headers so the server acts as a proxy using the caller's own accounts. When these headers are absent (e.g. stdio transport, or headers not sent), most servers fall back to server-level env vars. CDSE and EFFIS do not: they read only `X-CDSE-Client-Id` and `X-CDSE-Client-Secret`.

This pattern allows multiple users to share a single deployed server while each using their own API credentials.

**Resolution order:** per-request headers, then server env vars. CDSE and EFFIS stop after the headers.

#### Supported headers by server

| Server | Header | Purpose |
|--------|--------|---------|
| `cdse` | `X-CDSE-Client-Id` | Copernicus Data Space OAuth client ID |
| `cdse` | `X-CDSE-Client-Secret` | Copernicus Data Space OAuth client secret |
| `effis` | `X-CDSE-Client-Id` | Copernicus Data Space OAuth client ID |
| `effis` | `X-CDSE-Client-Secret` | Copernicus Data Space OAuth client secret |
| `eve_retrieval` | `X-EVE-Token` | EVE API key or pre-obtained access token |

#### Example: calling EFFIS with your own CDSE credentials

```bash
curl -X POST https://<agentcore-url>/mcp \
  -H "Authorization: Bearer <cognito-token>" \
  -H "X-CDSE-Client-Id: my-cdse-client-id" \
  -H "X-CDSE-Client-Secret: my-cdse-secret" \
  -H "Content-Type: application/json" \
  -H "Accept: application/json, text/event-stream" \
  -d '{"jsonrpc":"2.0","method":"tools/call","params":{"name":"compute_metrics","arguments":{...}},"id":1}'
```

Or from a Python MCP client:

```python
from mcp import ClientSession
from mcp.client.streamable_http import streamablehttp_client

headers = {
    "Authorization": f"Bearer {cognito_token}",
    "X-CDSE-Client-Id": "my-cdse-client-id",
    "X-CDSE-Client-Secret": "my-cdse-secret",
}
async with streamablehttp_client(mcp_url, headers, timeout=180) as (read, write, _):
    async with ClientSession(read, write) as session:
        await session.initialize()
        result = await session.call_tool("compute_metrics", {...})
```

#### Example: LangGraph agent with credential headers

Using [`langchain-mcp-adapters`](https://github.com/langchain-ai/langchain-mcp-adapters), pass credential headers in the `MultiServerMCPClient` config. The headers are sent on every HTTP request to the MCP server, so tools automatically receive the caller's credentials.

```python
import asyncio
from langchain_mcp_adapters.client import MultiServerMCPClient
from langgraph.prebuilt import create_react_agent
from langchain_openai import ChatOpenAI

AGENTCORE_MCP_URL = "https://bedrock-agentcore.eu-west-1.amazonaws.com/runtimes/..."

async def main():
    async with MultiServerMCPClient(
        {
            "effis": {
                "transport": "streamable_http",
                "url": AGENTCORE_MCP_URL,
                "headers": {
                    "Authorization": f"Bearer {cognito_token}",
                    "X-CDSE-Client-Id": "my-cdse-client-id",
                    "X-CDSE-Client-Secret": "my-cdse-secret",
                },
            },
        }
    ) as client:
        tools = client.get_tools()
        agent = create_react_agent(
            model=ChatOpenAI(model="gpt-4o"),
            tools=tools,
        )
        result = await agent.ainvoke(
            {
                "messages": [
                    {
                        "role": "user",
                        "content": (
                            "Compute NDVI and NBR metrics for the August 2025 "
                            "fire near Athens (bbox 23.5,37.9,24.0,38.3)."
                        ),
                    }
                ]
            }
        )
        print(result["messages"][-1].content)

asyncio.run(main())
```

> **Tip:** `headers` in the `MultiServerMCPClient` config are static — set once when the client is created. For multi-tenant applications where different users have different credentials, create a new `MultiServerMCPClient` per user/request with their specific headers.

#### Implementing credential headers in new servers

Use this pattern to resolve credentials with header fallback:

```python
def _get_request_headers() -> dict[str, str]:
    """Return HTTP headers from the current MCP request, or {} on stdio."""
    try:
        ctx = mcp.get_context()
        request = ctx.request_context.request
        if request is not None and hasattr(request, "headers"):
            return dict(request.headers)
    except Exception:
        pass
    return {}


def _resolve_my_creds() -> tuple[str, str]:
    """Resolve credentials: prefer per-request headers, fall back to env."""
    headers = _get_request_headers()
    key = headers.get("x-my-api-key", "") or os.getenv("MY_API_KEY", "")
    secret = headers.get("x-my-api-secret", "") or os.getenv("MY_API_SECRET", "")
    return key, secret
```

**Important:** resolve credentials once at the start of the tool handler and pass them through to internal functions. The MCP request context may not be available during later async operations (e.g. token refresh callbacks).

#### Deploying with custom headers

When you deploy a server with custom headers to AgentCore, you must also configure the header allowlist in `scripts/deploy_server.py`. Without this, AgentCore will drop the headers before passing them to your server.

1. **Add default headers** to `DEFAULT_HEADER_ALLOWLIST` in `deploy_server.py`:

   ```python
   DEFAULT_HEADER_ALLOWLIST: dict[str, list[str]] = {
       "effis": ["X-CDSE-Client-Id", "X-CDSE-Client-Secret"],
       "serpapi": ["X-API-Key"],
       "eve_retrieval": ["X-EVE-Token"],
       # Add your server here:
       "my_server": ["X-My-Api-Key", "X-My-Api-Secret"],
   }
   ```

2. **Or pass via CLI** when deploying:
   ```bash
   python scripts/deploy_server.py --server-name my_server --header-allowlist "X-My-Api-Key,X-My-Api-Secret" ...
   ```

> **Note:** Header names must be valid HTTP headers (alphanumeric, hyphens, underscores) and cannot start with `x-amz-` or `x-amzn-` (except `X-Amzn-Bedrock-AgentCore-Runtime-Custom-*`). See [AWS docs](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/runtime-header-allowlist.html#runtime-header-restrictions) for restricted headers.

---

## CI Rules and PR Checklist

Every PR is validated automatically. Here is the full set of rules at a glance:

| Rule | What CI checks |
|------|---------------|
| One server per PR | Changed files must touch at most one `servers/<name>/` directory |
| Server directory name | `servers/<name>` matches `[a-zA-Z][a-zA-Z0-9_]{0,47}` (no hyphens); this is the AgentCore runtime name |
| Required files | `server.py`, `requirements.txt`, and `CITATION.cff` must exist |
| Citation metadata | `CITATION.cff` must be valid against the official CFF 1.2.0 schema |
| README citation | Warning only: `README.md` generated section differs from `CITATION.cff`; it is rewritten after merge |
| Entrypoint contract | `FastMCP(host="0.0.0.0", port=8000, stateless_http=True)` and `mcp.run(transport="streamable-http")` |
| Version constraints | Every line in `requirements.txt` must have `>=`, `==`, etc. |
| No secrets in files | `.env` files, `*.pem`, `*.key`, `credentials.json`, `token.json` are blocked |
| No secrets in code | Source files are scanned for hardcoded passwords, API keys, AWS credentials, and tokens |
| Env template format | `.env.template` must use `${PLACEHOLDER}` syntax for secrets |
| Deploy settings | `deploy.yaml`, when present, holds only `rebuild: daily` or `rebuild: weekly` |
| File size limit | No file may exceed 5 MB |
| Lint | `ruff` runs on the changed server directory |
| Docker build | The image must build with `servers/<name>/Dockerfile` when it exists, otherwise with `shared/Dockerfile` |

Copy this checklist into your PR description:

```markdown
### Checklist

- [ ] PR modifies only one server directory under `servers/`
- [ ] Server directory name matches `[a-zA-Z][a-zA-Z0-9_]{0,47}` (letters, digits, underscores; no hyphens)
- [ ] `server.py` follows the entrypoint contract (FastMCP settings + streamable-http transport)
- [ ] `requirements.txt` exists and all dependencies have version constraints
- [ ] `CITATION.cff` lists all authors and is valid CFF 1.2.0
- [ ] No `.env` files, credentials, or keys committed (only `.env.template`)
- [ ] No hardcoded secrets in source code (use `os.environ` / `os.getenv`)
- [ ] `.env.template` uses `${PLACEHOLDER}` syntax for secrets (if applicable)
- [ ] `environment.yaml` lists each user account, with `header`, and no secret values (if applicable)
- [ ] `deploy.yaml` sets `rebuild: daily` or `weekly` if the `Dockerfile` downloads data that changes (if applicable)
- [ ] No files larger than 5 MB
- [ ] Local test passes (`python test.py` or manual curl test)
- [ ] Docker build succeeds (`docker buildx build -f shared/Dockerfile --build-context runtime=shared servers/my_server/`, or `-f servers/my_server/Dockerfile` when the server has one)
- [ ] If a tool makes files, it names their absolute paths and the server starts through `eve_mcp_runtime`
- [ ] If server uses credential headers, added header allowlist to `scripts/deploy_server.py`
```
