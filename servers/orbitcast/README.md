# OrbitCast MCP Server

OrbitCast predicts **future** Earth-observation images. For an area and time window, it says when Sentinel-1,
Sentinel-2, Landsat 8/9 (or any satellite you define in the call) will image it, whether ESA's published plan confirms the image,
whether an optical image is likely to be cloud-free, and when the product can be downloaded. The other EO servers
(`cdse`, `effis`, ...) search images that already exist; OrbitCast answers *when will the image exist?*

**Questions it answers**

- "When will Sentinel-1 next see the Valencia floods?"
- "Will I get a clear Sentinel-2 image of this burnt area this week?"
- "When is the next acquisition with the same geometry as my reference scene?" (change detection, InSAR)
- "Which parts of Spain will Sentinel-1 image tomorrow?"

**Data sources:** open data only, no credentials needed.

| Source | Used for |
|---|---|
| [CelesTrak](https://celestrak.org) | Orbital elements (TLE), propagated with SGP4 |
| [ESA Sentinel Online](https://sentinels.copernicus.eu/copernicus/sentinel-1/acquisition-plans) | Sentinel-1/2 acquisition plans (KML) |
| [Open-Meteo](https://open-meteo.com) | Cloud forecast at the overpass time (optical sensors only) |

## Tools

| Tool | Returns |
|---|---|
| `forecast_observations` | **Main tool.** Timeline of upcoming images, with confidence, cloud forecast and download time; `save_map=true` adds the footprint map (GeoJSON + PNG) |
| `observed_areas` | Which areas will be imaged in a window (GeoJSON + PNG preview, % of a region covered per mission and day) |
| `predict_passes` | Orbit geometry only: when satellites fly over the area |
| `get_acquisition_plan` | ESA's scheduled data takes over the area (Sentinel-1 mode, polarisation) |
| `next_revisit_after` | Next acquisitions with the same geometry as a reference one |
| `list_eo_satellites` | View the built-in satellite catalogue |

**Inputs:** `aoi` is `min_lon,min_lat,max_lon,max_lat`, a `lon,lat` point (10 km box) or a GeoJSON geometry. The
window is `start`/`end` (ISO UTC) or `days=N`. Past dates are rejected. Errors come back as `{"error": "..."}` so
the agent can correct its call.

**Other satellites:** `forecast_observations`, `predict_passes` and `observed_areas`
take `satellites`, which is added to `missions` (given alone, only those satellites); `next_revisit_after` takes
`satellite`. Each entry is a catalogue name or an object that defines a satellite for that call only, so nothing
is stored on the server:

```json
"missions": ["S1"],
"satellites": [{"name": "SENTINEL-3A", "swath_km": 1270, "descending_only": true}]
```

The orbit comes from CelesTrak, by name (`SAOCOM-1A` finds `SAOCOM 1-A`; an unknown or ambiguous name returns the
close names with their NORAD ids) or by `norad_id`, or from `tle_line1`/`tle_line2` given in the call. Names and ids
are first looked up in the orbits saved in the image (see Limitations); CelesTrak is asked only for a satellite
missing there. The swath is `swath_km` (centred on the
track) or `near_km`/`far_km` (side-looking sensors); for a satellite that tilts to its target (PRISMA, EnMAP,
very-high-resolution imagers) give the width it can reach, not the instrument swath. Optional: `optical` (default true), `descending_only`,
`latency_h` (default 24). These satellites have no ESA plan, so their results are `geometric`. They have no repeat
cycle either: `next_revisit_after` finds their revisits in the orbit, as the next passes of the next 30 days in
the same direction over the same ground track (within 25 km). Each result lists under `defined_satellites` where
each orbit came from (CelesTrak's name and NORAD id, or the TLE epoch), with a warning when the name CelesTrak
gives for a `norad_id` does not match the one given, so a wrong id is visible.

## Output files

`observed_areas` and `forecast_observations` with `save_map=true` write a GeoJSON file and a PNG map under
`ORBITCAST_OUTPUT`. The PNG draws the footprints over coastlines (Natural Earth 1:50m, public domain, bundled in
`orbitcast/data/`).
When that variable is unset, they use a folder named `orbitcast_outputs` in the system temp directory. Every file
name gets a unique suffix, so concurrent calls never share a file. The result lists both files under `files`:

```json
"files": [
  {"name": "orbitcast_forecast_3f9c1a2b7d4e.geojson", "path": "/tmp/orbitcast_outputs/orbitcast_forecast_3f9c1a2b7d4e.geojson",
   "mime_type": "application/geo+json", "bytes": 18234},
  {"name": "orbitcast_forecast_3f9c1a2b7d4e.png", "path": "/tmp/orbitcast_outputs/orbitcast_forecast_3f9c1a2b7d4e.png",
   "mime_type": "image/png", "bytes": 61022}
]
```

The image starts the server through `eve_mcp_runtime`. That launcher reads those paths, attaches the files, and
replaces each absolute path with the file name. The PNG becomes an image block, the GeoJSON an embedded resource.
`python server.py` without the launcher returns the paths and does not attach the bytes.

## Example

Call `forecast_observations` over HTTP (server started with `python server.py`):

```bash
curl -s -X POST http://localhost:8000/mcp \
  -H "Content-Type: application/json" -H "Accept: application/json, text/event-stream" \
  -d '{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"forecast_observations",
       "arguments":{"aoi":"-0.55,39.25,-0.25,39.55","days":5,"missions":["S1","S2","LANDSAT"]}}}'
```

Shortened response (illustrative values):

```json
{
  "window": ["2026-11-21T10:00:00Z", "2026-11-26T10:00:00Z"],
  "timeline": [
    {"time_utc": "2026-11-22T17:56:10Z", "satellite": "SENTINEL-1C", "confidence": "planned",
     "mode": "IW", "coverage_pct": 100.0, "expected_available_utc": "2026-11-23T17:56:10Z"},
    {"time_utc": "2026-11-23T10:51:30Z", "satellite": "SENTINEL-2B", "confidence": "likely_usable",
     "cloud_pct": 12, "coverage_pct": 100.0, "expected_available_utc": "2026-11-24T10:51:30Z"},
    {"time_utc": "2026-11-24T10:47:05Z", "satellite": "LANDSAT 9", "confidence": "cloudy",
     "cloud_pct": 78, "coverage_pct": 64.2, "expected_available_utc": "2026-11-25T10:47:05Z"},
    {"time_utc": "2026-11-25T06:02:41Z", "satellite": "SENTINEL-1D", "confidence": "geometric",
     "coverage_pct": 100.0, "expected_available_utc": "2026-11-26T06:02:41Z"}
  ],
  "next_by_mission": {"S1": {"...": "..."}, "S2": {"...": "..."}, "LANDSAT": {"none_usable_in_window": true}},
  "skipped": {"S2_no_data_take_in_esa_plan": 2, "night": 3},
  "warnings": [],
  "sources": {"orbits": "CelesTrak TLE (SGP4), fetched 2026-11-21T09:40:12Z",
              "esa_plan_horizon_utc": {"SENTINEL-1C": "2026-12-04T20:13:00Z", "SENTINEL-2B": "2026-11-30T15:00:00Z"},
              "clouds": "Open-Meteo hourly cloud_cover (best_match)"}
}
```

| Confidence | Meaning |
|---|---|
| `planned` | ESA's plan has a data take over the area at that time (Sentinel-1/2) |
| `geometric` | The satellite can image the area, but there is no plan to confirm it: beyond ESA's plan horizon, or Landsat / satellites defined in the call |
| `likely_usable` | Optical pass with forecast cloud ≤ `max_cloud_pct` (default 30 %) |
| `cloudy` | Optical pass with forecast cloud > `max_cloud_pct` |

- Passes inside ESA's plan horizon with no data take will not produce an image: they are dropped and counted in
  `skipped`.
- Optical sensors only image in daylight on the descending pass, and only they get a cloud value; Sentinel-1 (SAR)
  is never cloud-labelled.
- `expected_available_utc` = acquisition time + mission latency (24 h by default).

## Claude configuration

Install with `pip install -r requirements.txt`, then add to the Claude Desktop (or Cursor) config:

```json
{
  "mcpServers": {
    "orbitcast": {
      "command": "python",
      "args": ["/path/to/orbitcast/server.py", "--transport", "stdio"]
    }
  }
}
```

Without `--transport stdio`, the server serves streamable HTTP on `http://localhost:8000/mcp` (`--port` to change).

## Optional environment variables

| Variable | Default | Effect |
|---|---|---|
| `ORBITCAST_CACHE` | `~/.cache/orbitcast` | Cache for TLEs and ESA plans |
| `ORBITCAST_OUTPUT` | `<temp dir>/orbitcast_outputs` | Folder for the GeoJSON and PNG files; keep it outside the server folder |
| `ORBITCAST_LATENCY_H` | 24 h per mission | Download delay, e.g. `S1=12,S2=24,LANDSAT=24` |
| `ORBITCAST_SATELLITES` | all | Restrict the catalogue, e.g. `SENTINEL-1C,SENTINEL-2B` |
| `ORBITCAST_WARMUP` | `1` | `0` turns off the start-up download of orbit data and ESA plans |

The cache falls back to the system temp dir if the default is not writable.

## Limitations

- ESA's plans reach a few days to ~2 weeks ahead; beyond that, results are `geometric` (possible, not confirmed).
- Landsat and satellites defined in a call have no published plan, so they are never `planned`.
- Cloud forecasts are only reliable a few days ahead (Open-Meteo goes up to 16 days).
- Swaths are modelled per sensor (S1 IW 343–617 km right of track, S2 ±145 km, Landsat ±92.5 km). Real footprints
  can differ by a few km.
- Needs outbound HTTPS to `celestrak.org`, `sentinels.copernicus.eu` and `api.open-meteo.com`. At start-up the
  server downloads the plans in the background (~1 min), so the first call usually finds them cached.
- Orbit data comes from CelesTrak only. The image build saves the orbits of every active satellite
  (`orbitcast/snapshot.py`, into `orbitcast/data/`, not committed) and `deploy.yaml` rebuilds the image daily, so
  they are normally under a day old and calls need no download. If CelesTrak is down at build time, the build fails
  and the previous image keeps running. The server asks CelesTrak itself only for a satellite missing from that
  file, or when the file is over 2 days old; after a failed request it waits 15 minutes before asking again.
- Orbits over 7 days old are named in `sources.orbits_age_warning` (pass times are less accurate); catalogue orbits
  over 14 days old are not used (`sources.orbits_too_old`). TLE lines given in a call are always used.
- With no usable orbit data, `forecast_observations` still lists ESA's planned Sentinel-1/2 images (and says so in
  `warnings`); satellites defined in a call with `tle_line1`/`tle_line2` still work; Landsat and the other
  satellites return an error.

## Tests

- `python test.py`: end-to-end through MCP against the live data sources (CelesTrak, ESA, Open-Meteo).
- `python -m pytest test_unit.py`: offline checks (inputs, satellites defined in a call, plan merge, the
  no-orbit-data fallback, the order of orbit sources and the image build, output files). No network.

<!-- BEGIN GENERATED CITATION: edit CITATION.cff, then run `python scripts/citation.py servers/<name>` -->

## Authors

- **Cristopher Castro Traba**, [@CristopherCastro](https://github.com/CristopherCastro)

## Citation

Citation metadata lives in [`CITATION.cff`](CITATION.cff). Convert it to BibTeX or APA with [cffconvert](https://github.com/citation-file-format/cffconvert): `cffconvert -i CITATION.cff -f bibtex`.

<!-- END GENERATED CITATION -->

### BibTeX

```bibtex
@misc{castrotraba2026orbitcast,
  author       = {{Castro Traba}, Cristopher},
  title        = {{OrbitCast MCP Server}},
  year         = {2026},
  howpublished = {\url{https://github.com/eve-esa/mcp-tool-registry/tree/main/servers/orbitcast}},
  note         = {Software, Apache-2.0 license}
}
```
