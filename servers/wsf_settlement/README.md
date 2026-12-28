# World Settlement Footprint (WSF) MCP Server

Tells an agent how much of an area is human settlement today, and how it grew since 1985, using two DLR products:

- [WSF 2019](https://download.geoservice.dlr.de/WSF2019/): global 10 m binary settlement mask from Sentinel-1 and Sentinel-2
- [WSF Evolution](https://download.geoservice.dlr.de/WSF_EVO/): global ~30 m map of the year each pixel was first settled, 1985 to 2015, from Landsat

Reads only the pixels around the requested point from DLR's public GeoTIFF tiles. **No credentials required.**

## Tools

| Tool | Answers | Example question |
|---|---|---|
| `get_settlement_share` | % and hectares of settlement within a radius (50 m to 5 km) in 2019, plus a one-line interpretation | "How built-up is the area within 1 km of Stuttgart Hauptbahnhof?" |
| `get_settlement_growth` | Settlement % and hectares every 5 years 1985 to 2015, total change and fastest-growing period | "How much did the area around Stuttgart Airport urbanise since 1985?" |
| `assess_land_take` | Planning indicators: new land take per decade (ha and ha/year), trend, and growth pattern (infill, edge expansion, outlying), with German/EU policy context | "Has development around this town followed the infill-first principle, and is land take slowing?" |

Example output:

```json
{"radius_m": 1000, "settlement_percent": 78.4, "settlement_area_ha": 246.3, "total_area_ha": 314.2,
 "interpretation": "densely settled (urban core)", "data_year": 2019, "resolution_m": 10,
 "source": "World Settlement Footprint 2019, DLR (CC BY 4.0)"}
```

Errors come back as `{"error": "..."}` with a reason the agent can act on (invalid coordinates, radius out of range, no data such as open water, download failure).

Pair it with the `geocode` server to go from a place name to coordinates.

## Limits

- `assess_land_take` gives indicators to inform planning discussions (e.g. Germany's under-30-ha/day target, BauGB §1a(2) inner development first). It is not a legal assessment of any plan, permit or plot, and says so in every response.

- Says *where* settlement is, not its height, floor area or use. Natural follow-ups: WSF3D (building height), GHSL.
- WSF Evolution is ~30 m and WSF 2019 is 10 m, so their percentages are not directly comparable; the growth tool says so in its output.

## Run

```bash
pip install -r requirements.txt
python check_access.py              # confirms the DLR tiles can be read
python server.py                    # streamable HTTP on :8000/mcp
python server.py --transport stdio  # for MCP desktop clients
python test.py                      # integration test over MCP
```

`WSF_BASE_URL`, `WSF_TILE_TEMPLATE` and `WSF_TILE_SIZE_DEG` can point the server at a mirror or local tiles.

## Data licence

WSF 2019 © DLR (2021) and WSF Evolution © DLR, both CC BY 4.0. Contains modified Copernicus Sentinel data.
