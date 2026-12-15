# Open-Meteo MCP Server

MCP server for weather, climate, air quality, marine and flood data from the free [Open-Meteo](https://open-meteo.com/) APIs. It works for any coordinates on Earth and needs no API key.

It has 17 tools. Their names and arguments follow the [open-meteo-mcp](https://github.com/cmer81/open-meteo-mcp) server (MIT, by cmer81 and contributors, version 2.5.8), so prompts written for either server work with both. The code is a Python rewrite on FastMCP. The server instructions are adapted from that project, so its [MIT licence](LICENSE-open-meteo-mcp) is included here.

## Tools

| Tool | What it answers |
| --- | --- |
| `geocoding` | Place name or postal code to coordinates. E.g. `Rome` returns 41.89193, 12.51133 |
| `elevation` | Terrain height for one or more points. E.g. Rome is 55 m |
| `weather_forecast` | Forecast up to 16 days. Picks the best model for the location. `past_days` reaches back 92 days |
| `weather_archive` | ERA5 reanalysis from 1940 to yesterday |
| `air_quality` | PM2.5, PM10, ozone, NO₂, pollen, European and US AQI, UV index |
| `marine_weather` | Wave height, period and direction, swell, sea surface temperature |
| `flood_forecast` | River discharge from GloFAS. `daily` defaults to `river_discharge` |
| `ensemble_forecast` | Forecast uncertainty across ensemble members. `models` is required |
| `seasonal_forecast` | Outlook from a few weeks to about 7 months |
| `climate_projection` | CMIP6 projections, 1950 to 2050 |
| `dwd_icon_forecast`, `gfs_forecast`, `meteofrance_forecast`, `ecmwf_forecast`, `jma_forecast`, `metno_forecast`, `gem_forecast` | One weather model each, for when a model is asked for by name or two are compared |

All tools are read-only. Times are GMT unless `timezone` is set (`"auto"` uses the location's local time). `null` in a series means no value, not zero.

**Variables and models are plain strings.** The schema does not list every variable and model ID, because Open-Meteo adds them often. Open-Meteo checks them and an unknown one comes back as `Invalid request parameters: ...` with its reason. Each argument description names common examples.

**A request with no variables is refused.** Open-Meteo answers it with only the location, which reads like an empty result. The tools ask for at least one of `hourly`, `daily`, `current` and so on.

**Long answers are cut.** Over 25,000 characters, every series is shortened by the same ratio and the response gets `truncated: true`. Narrow the date range or the variables. If it still does not fit with one value per series (an ensemble with many models and variables), the tool returns an error that says what to reduce.

**Air quality zeros.** CAMS Europe (the `auto` and `cams_europe` domains) has been served by Open-Meteo as exactly 0 for every pollutant, with no error. When a pollutant series is 0 throughout, the response gets a `warning` that says so and suggests `domains: "cams_global"`.

**Dates.** `start_date`/`end_date` cannot be combined with `forecast_days`, `past_days`, `forecast_hours` or `past_hours`. Open-Meteo rejects the request, and the tool descriptions say so.

The server instructions tell the model to call `geocoding` first. That overlaps the registry's [`geocode`](../geocode) server. Use `geocode` (Nominatim) for addresses and bounding boxes, and `geocoding` (Open-Meteo) for place names and postal codes. [`climate_risk`](../climate_risk) computes ERA5 anomalies and drought indices from the same data. This server returns the raw values.

## Limits

- **Non-commercial.** Open-Meteo's free API is for non-commercial use only. Public research at public institutions counts as non-commercial in their terms. Commercial use needs their paid customer API.
- **10,000 calls a day, 5,000 an hour, 600 a minute.** Open-Meteo applies limits per IP address, so every user of one deployment shares this budget. A forecast and an archive lookup are two calls. Their terms warn that cloud hosts on shared IPs "might be rate-limited earlier than expected". A 429 comes back as a tool error that says so.
- **No uptime guarantee** on the free API.
- **Attribution.** The data is CC BY 4.0. Credit Open-Meteo.com when you show it.
- **Past the limits.** There is no API-key setting. Point the `OPEN_METEO_*_API_URL` variables below at the customer API or at your own [Open-Meteo](https://github.com/open-meteo/open-meteo) instance.

## Run locally

Needs Python 3.13.

```bash
cd servers/open_meteo
pip install -r requirements.txt
python server.py                       # http://localhost:8000/mcp
python server.py --transport stdio     # for Claude Desktop, Cursor, VS Code
python test.py                         # 30 checks, most against the live APIs, about 3 seconds
```

## Environment variables

All optional.

| Variable | Default | Purpose |
| --- | --- | --- |
| `OPEN_METEO_CACHE_MAX_BYTES` | 20000000 | Response cache size. `0` turns it off. Forecasts are cached 15 minutes, air quality and marine 30 minutes, flood 1 hour, seasonal 6 hours, archive and climate 24 hours (1 hour when the range ends within 5 days of today), geocoding 7 days, elevation 30 days |
| `OPEN_METEO_API_URL` | `https://api.open-meteo.com` | Forecast and elevation endpoint. A self-hosted instance or the customer API goes here |
| `OPEN_METEO_ARCHIVE_API_URL`, `..._AIR_QUALITY_API_URL`, `..._MARINE_API_URL`, `..._SEASONAL_API_URL`, `..._ENSEMBLE_API_URL`, `..._GEOCODING_API_URL`, `..._FLOOD_API_URL`, `..._CLIMATE_API_URL` | `https://<name>-api.open-meteo.com` | The other endpoints, one each |

## How it works

| File | Holds |
| --- | --- |
| `server.py` | The 17 tools and the server instructions. `weather_forecast` and the 7 model tools share one signature, so they cannot drift apart |
| `openmeteo_client.py` | One HTTP client, the cache, error messages, the response size limit (5 MB, 10 MB for archive and climate) and the 25,000-character cut |
| `test.py` | 30 checks through the MCP protocol |

## Differences from open-meteo-mcp

| | open-meteo-mcp (Node) | This server |
| --- | --- | --- |
| Runtime | Node 22 | Python only, the registry's `shared/Dockerfile` |
| Variable and model names | Listed in each schema | Free strings, checked by Open-Meteo |
| `past_days` on forecast tools | 1 to 92 | 0 to 92 |
| `geocoding` `format` | Accepted, only `json` | Dropped |
| No variables requested | Returns the location only | Tool error |
| Truncation | `hourly`, `daily`, `minutely_15`, `results` | Also `weekly` and `monthly`, so long seasonal answers are cut too |

On 22 live calls covering all 17 tools, this server and the Node server returned the same data, field for field.

<!-- BEGIN GENERATED CITATION: edit CITATION.cff, then run `python scripts/citation.py servers/<name>` -->

## Authors

- **[cmer81 and the open-meteo-mcp contributors](https://github.com/cmer81/open-meteo-mcp)**
- **Edward Jeffrey**, https://www.imperative.space/

## Citation

Citation metadata lives in [`CITATION.cff`](CITATION.cff). Convert it to BibTeX or APA with [cffconvert](https://github.com/citation-file-format/cffconvert): `cffconvert -i CITATION.cff -f bibtex`.

<!-- END GENERATED CITATION -->
