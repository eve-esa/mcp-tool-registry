# Servers

An MCP server gives an agent tools it can call over the [Model Context Protocol](https://modelcontextprotocol.io/): search a catalogue, fetch imagery, geocode a place. Each folder here is one server, written with FastMCP. Merged servers are deployed to AWS Bedrock AgentCore, where the EVE agent uses them.

The list of servers, with their tools and the credentials they need, is in the [main README](../README.md#servers).

## Layout

```
servers/
    my_server/
        server.py         # Required: FastMCP entrypoint
        requirements.txt  # Required: pinned dependencies
        CITATION.cff      # Required: the authors
        README.md         # Written after merge from CITATION.cff
        .env.template     # Optional: secret placeholders
        environment.yaml  # Optional: accounts a user must supply
        test.py           # Optional: local test script
        Dockerfile        # Optional: replaces shared/Dockerfile
        deploy.yaml       # Optional: scheduled rebuild
```

Folder names use letters, digits and underscores, because the name is the AgentCore runtime name.

## Run a server

Each server has its own requirements. From the repository root:

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r servers/geocode/requirements.txt
python servers/geocode/server.py                       # streamable HTTP on http://localhost:8000/mcp
python servers/geocode/server.py --transport stdio     # for an MCP client
```

A server that needs credentials ships a `.env.template`: copy it to `.env` in the same folder and fill it in. More in [Quick start](../README.md#quick-start).

## Contribute

See [CONTRIBUTING.md](CONTRIBUTING.md).
