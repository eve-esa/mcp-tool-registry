<div align="center">

<img src="docs/assets/banner.png" alt="EVE MCP Tool Registry: Earth Observation tools for AI agents" width="100%"/>

<br/>

**Open MCP servers and skills that give AI agents access to Earth Observation data, imagery and knowledge.**

[![PR checks](https://github.com/eve-esa/mcp-tool-registry/actions/workflows/pr-checks.yml/badge.svg)](https://github.com/eve-esa/mcp-tool-registry/actions/workflows/pr-checks.yml)
[![License: Apache 2.0](https://img.shields.io/badge/License-Apache_2.0-blue.svg)](LICENSE)
[![Python 3.13](https://img.shields.io/badge/Python-3.13-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![MCP](https://img.shields.io/badge/MCP-FastMCP-003247)](https://modelcontextprotocol.io/)
[![arXiv](https://img.shields.io/badge/arXiv-2604.13071-b31b1b.svg)](https://arxiv.org/abs/2604.13071)

[Servers](#servers) · [Skills](#skills) · [Quick start](#quick-start) · [Contributing](#contributing) · [EVE](#earth-virtual-expert-eve) · [Citation](#citation)

</div>

## About

The [Model Context Protocol](https://modelcontextprotocol.io/) (MCP) is an open standard that lets an AI agent discover and call external tools.
This repository is the tool registry of [EVE, the Earth Virtual Expert](https://eve.philab.esa.int/): a collection of MCP servers and agent skills for Earth Observation (EO) and Earth Science, written by the EVE team and the community.

- **One folder per server.** Each server in [`servers/`](servers) is self-contained: a FastMCP entrypoint, pinned requirements and optional tests.
- **One folder per skill.** Each skill in [`skills/`](skills) is a `SKILL.md` in the open [Agent Skills](https://agentskills.io/specification) format: instructions an agent follows for one kind of task, often with the tools of these servers.
- **Checked on every pull request.** CI validates the structure, lints the code, scans for secrets and builds the container.
- **Deployed to EVE.** Merged servers are deployed to AWS Bedrock AgentCore and become tools for the EVE agent.

Anyone building EO agents can run these servers locally, use these skills, or contribute new ones.

## Servers

| Server | What it does | Tools | Credentials |
|---|---|---|---|
| [`cdse`](servers/cdse) | Sentinel-1, -2, -3, -5P, Landsat and DEM imagery from the Copernicus Data Space Ecosystem (Sentinel Hub) | `fetch_sentinel1_grd`, `fetch_sentinel2`, `fetch_sentinel3_olci`, `fetch_sentinel3_slstr`, `fetch_sentinel3_syn_l2`, `fetch_sentinel5p_l2`, `fetch_landsat_ot_l1`, `fetch_dem` | CDSE client |
| [`ice_surface_elevation_change`](servers/ice_surface_elevation_change) | CryoTEMPO-EOLIS and ATL15 ice surface elevation-change plots and CSV data | `ice_surface_elevation_change` | none |
| [`effis`](servers/effis) | Burnt areas from EFFIS and Sentinel-2 burn metrics (NDVI, NBR, BAIS2) | `geocode_place`, `get_effis_burnt_areas`, `compute_metrics` | CDSE headers |
| [`eodashboard`](servers/eodashboard) | ESA / NASA / JAXA EO Dashboard narratives and indicators, resolved to STAC items | `list_narratives`, `search_narratives`, `get_narrative_content`, `list_themes`, `get_narrative_indicators`, `search_collections`, `get_collection_items`, `find_narratives_for_indicator` | none |
| [`eotdl`](servers/eotdl) | Search datasets, models and pipelines on the EO Training Data Lab | `eotdl_search` | none |
| [`esa_moocs`](servers/esa_moocs) | Semantic search over ESA Earth Observation MOOC transcripts | `search_moocs` | none |
| [`eve_retrieval`](servers/eve_retrieval) | Retrieval over the EVE document collections | `retrieve` | EVE token |
| [`gdacs`](servers/gdacs) | Current and past natural disasters worldwide (GDACS, UN / EC) | `search_gdacs_events` | none |
| [`geocode`](servers/geocode) | Forward and reverse geocoding with OpenStreetMap Nominatim | `geocode_place`, `reverse_geocode_place` | none |
| [`open_meteo`](servers/open_meteo) | Forecasts, ERA5 history from 1940, air quality, waves, river discharge and CMIP6 projections from Open-Meteo. Tool names follow [open-meteo-mcp](https://github.com/cmer81/open-meteo-mcp) | `geocoding`, `elevation`, `weather_forecast`, `weather_archive`, `air_quality`, `marine_weather`, `flood_forecast`, `ensemble_forecast`, `seasonal_forecast`, `climate_projection`, and 7 model-specific forecast tools | none |
| [`serpapi`](servers/serpapi) | Web search through SerpAPI | `search_google` | SerpAPI key |
| [`trallie`](servers/trallie) | Structured data extraction from documents with an LLM | `extract_data` | Groq API key |
| [`dummy_image`](servers/dummy_image) | Sample PNG images, to test MCP image responses | `get_sample_image` | none |

## Skills

A skill tells an agent how to do one kind of EO task: which tools to call, in which order, and how to report the result. The same folder works in EVE, Claude Code, Codex and other agents that support Agent Skills.

There are no skills yet. The list, and how to install a skill in your agent, are in [skills/README.md](skills/README.md).

## Quick start

Requires Python 3.13. Each server has its own requirements, so install only the one you need:

```bash
git clone https://github.com/eve-esa/mcp-tool-registry.git
cd mcp-tool-registry
python3 -m venv .venv && source .venv/bin/activate
pip install -r servers/geocode/requirements.txt
```

Servers that need credentials ship a `.env.template`: copy it to `.env` in the same folder and fill it in. Some also accept them per request as HTTP headers, see [Per-request credential headers](servers/CONTRIBUTING.md#per-request-credential-headers-proxy-mode).

**Run over HTTP** (streamable HTTP on `http://localhost:8000/mcp`, the default):

```bash
python servers/geocode/server.py
```

**Use it from an MCP client** (stdio), for example Claude Desktop, Cursor or VS Code:

```json
{
  "mcpServers": {
    "geocode": {
      "command": "/absolute/path/to/mcp-tool-registry/.venv/bin/python",
      "args": ["/absolute/path/to/mcp-tool-registry/servers/geocode/server.py", "--transport", "stdio"]
    }
  }
}
```

The [MCP Inspector](https://github.com/modelcontextprotocol/inspector) (`npx @modelcontextprotocol/inspector`) is the quickest way to list and call the tools of a running server. For curl examples and Docker builds, see [Local testing](servers/CONTRIBUTING.md#local-testing).

## Contributing

New EO servers and skills are welcome. The rules for both are in **[CONTRIBUTING.md](CONTRIBUTING.md)**.

**A server**, in short:

1. Create `servers/<your-server>/` with a FastMCP `server.py` and a pinned `requirements.txt`.
2. Add a `CITATION.cff` with your name, affiliation and GitHub handle. After merge, the server README is written from it.
3. Add a `.env.template` if the server needs secrets, and a `test.py`.
4. Run it locally and build it with `docker buildx build -f shared/Dockerfile --build-context runtime=shared servers/<your-server>/`.
5. Open a pull request against `main`, one server per PR.

CI checks the folder structure, the entrypoint contract, pinned versions, a valid `CITATION.cff`, secrets and file sizes, then runs `ruff` and a Docker build.
The full guide, with a server template and the PR checklist, is in **[servers/CONTRIBUTING.md](servers/CONTRIBUTING.md)**.

**A skill**, in short:

1. Create `skills/<your-skill>/` with a `SKILL.md`: a `name` equal to the folder name (lowercase, hyphens), a `description` that says when to use it, then the instructions.
2. Add a `CITATION.cff` with your name, affiliation and GitHub handle.
3. Check it with `agentskills validate skills/<your-skill>` and try it in an agent.
4. Open a pull request against `main`, one skill per PR.

The full guide, with a template and the PR checklist, is in **[skills/CONTRIBUTING.md](skills/CONTRIBUTING.md)**.
For what MCP is, and how an agent calls a tool, see the [MCP Handbook](docs/mcp-handbook.ipynb).

## Deployment and early access

Servers merged into `main` are deployed automatically to AWS Bedrock AgentCore, where the EVE agent uses them.
Merged skills are sent to the EVE back offices by the [Sync back offices](.github/workflows/sync-backoffice.yml) workflow; for now dev and staging receive them.
If you want early access to the hosted servers before they are public, write to **eve@picampus-school.com**.

## Earth Virtual Expert (EVE)

**Earth Virtual Expert (EVE)** aims to advance the use of Large Language Models (LLMs) within the Earth Observation (EO) and Earth Science (ES) community.

- Website: https://eve.philab.esa.int/
- Hugging Face: https://huggingface.co/eve-esa
- Other repositories: https://github.com/eve-esa

## Funding

This project is supported by the European Space Agency (ESA) Φ-lab through the Large Language Model for Earth Observation and Earth Science project, as part of the Foresight Element within FutureEO Block 4 programme.

## Citation

If you use this project in academic or research settings, please cite:

```bibtex
@misc{atrio2026evedomainspecificllmframework,
      title={{EVE}: A Domain-Specific {LLM} Framework for Earth Intelligence},
      author={Àlex R. Atrio and Antonio Lopez and Jino Rohit and Yassine El Ouahidi and Marcello Politi and Vijayasri Iyer and Umar Jamil and Sébastien Bratières and Nicolas Longépé},
      year={2026},
      eprint={2604.13071},
      archivePrefix={arXiv},
      primaryClass={cs.CL},
      url={https://arxiv.org/abs/2604.13071},
}
```

## License

This project is released under the Apache 2.0 License. See the [LICENSE](LICENSE) file for details.

<br/>

<div align="center">
  <a href="https://philab.esa.int/">
    <picture>
      <source media="(prefers-color-scheme: dark)" srcset="docs/assets/esa-phi-lab-dark.png">
      <img src="docs/assets/esa-phi-lab-light.png" alt="ESA Φ-lab" height="48">
    </picture>
  </a>
  <br/>
  <sub>Funded by ESA Φ-lab. Developed by <a href="https://picampus-school.com/">Pi School</a> with <a href="https://www.imperative.space/">Imperative Space</a> and <a href="https://mistral.ai/">Mistral AI</a>.</sub>
</div>
