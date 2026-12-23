# dNBR severity thresholds and fields

Reference for the values `compute_metrics` (server `effis`) returns under
`severity_map` and `burn_mask`. Verified against
`servers/effis/server.py` (`_compute_burn_mask`, `_compute_severity_map`)
and by calling the live tool.

## Scale

dNBR here is **unscaled**:

```
dNBR = NBR_pre-fire − NBR_post-fire
```

NBR itself is unscaled (`(NIR − SWIR) / (NIR + SWIR)`, range −1 to 1), so
dNBR typically ranges roughly −2 to 2. This is **not** the USGS ×1000
integer convention sometimes seen elsewhere (where the same thresholds
would be written as 100 / 270 / 440 / 660). Do not rescale these numbers
and do not assume a ×1000 scale when reading `compute_metrics` output.

## Severity classes

Per-pixel classification, Key & Benson (2006):

| Class | Code | dNBR range | Colour in `severity_map.png` |
|---|---|---|---|
| Low | 1 | 0.10 ≤ dNBR < 0.27 | yellow |
| Moderate-low | 2 | 0.27 ≤ dNBR < 0.44 | orange |
| Moderate-high | 3 | 0.44 ≤ dNBR < 0.66 | red-orange |
| High | 4 | dNBR ≥ 0.66 | dark red |
| Unburned/regrowth | 0 | dNBR < 0.10 (valid pixel) | black |
| No data | 5 | cloud/snow/defective in pre or post composite | grey |

`severity_map.classes` in the tool's JSON response reports **only classes
1–4, as pixel counts, already restricted to pixels inside the burn mask**
(`sev_in_mask = severity_map[burn_mask]` in the server code). Class 0
(unburned) and class 5 (no data) are not included in `classes` at all;
`no_data_pixels` is reported separately and is counted over the **whole
AOI raster**, not only inside the burn mask. Never add `no_data_pixels`
into a burned/unburned percentage, and never treat it as "confirmed
unburned" — it means the pixel's cloud/snow/defective status made burn
status undecidable, nothing more.

## Converting pixel counts to area

`severity_map.classes` and `burn_mask.burned_pixels` are **pixel counts**,
not hectares or percentages. To get both:

- Percentage of burned area: `class pixels / burn_mask.burned_pixels`.
- Approximate hectares: `class pixels × actual_resolution_m² / 10,000`.

`actual_resolution_m` is **not present in the compact tool response**
(there is no `config` key in it). It only exists in the full
`metrics_<fire_date>.json` file, whose path is listed under the tool
result's `files`. Open that file and read `config.actual_resolution_m`
(nested under `config.grid.actual_resolution_m` too) before computing
hectares. If `resolution_m=0` was requested (width/height mode instead of
a fixed pixel size), do not assume the nominal `resolution_m` argument —
read the actual value from that file; the grid can snap to a different
value than requested.

Label any hectare figure computed this way as an **approximation**, and
compare — never silently reconcile — against the EFFIS `area_ha` for the
same fire. In one verified test (Penteli/Attica fire, 2024-08-11), the
dNBR burn-mask area came out to ~14,505 ha against EFFIS's own 10,971 ha
(about 1.32×). The two numbers come from independent pipelines: EFFIS's
own burnt-area delineation (its own satellite product and perimeter
polygon) versus a rectangular, 5 km-buffered bbox classified by dNBR at
whatever `resolution_m` was requested. A mismatch is expected and does
not indicate either figure is wrong.

## `burn_threshold` is a mask cutoff, not a severity boundary — keep it at 0.10

`compute_metrics`'s `burn_threshold` parameter (default 0.10) controls
only the binary burn mask: `burn_mask = valid & (dNBR > burn_threshold)`
(strict `>`). The four severity-class boundaries (0.10 / 0.27 / 0.44 /
0.66) are **hardcoded** in `_compute_severity_map` and do not move when
`burn_threshold` changes.

Because `severity_map.classes` only counts pixels that are already inside
the burn mask, raising `burn_threshold` above its 0.10 default does not
shift all four classes evenly — it specifically shrinks the **Low** class
(whose range starts at the same 0.10), since pixels between the default
0.10 and the raised threshold get dropped from the mask entirely and so
never appear in any class. Leave `burn_threshold` at its default 0.10
unless there is a specific reason to change it, and if you do change it,
say so explicitly and note that the Low class is no longer directly
comparable to a run at the default.

## `fire_class` (from `get_effis_burnt_areas`)

`fire_class` is EFFIS's own `CLASS` WFS property, passed through
unchanged; this server does not document or alter its values. Observed
values during testing of this skill:

- `30DAYS` — fires within roughly the last month. Treat as provisional:
  EFFIS's rapid, very-recent product, not yet folded into the
  consolidated seasonal layer.
- `FireSeason` — older, consolidated fires (seen for a fire from August
  2024 when queried months later).

Treat any fire with `fire_class="30DAYS"` as provisional in the skill's
output, regardless of what `compute_metrics` itself reports — it does not
flag recency on its own (see next section).

## No warning for an incomplete future window

`compute_metrics` does not check whether `fire_date + months_after`
extends past the current date. Verified: calling it on an 898 ha fire in
Bosnia and Herzegovina dated 2026-12-01 (`fire_class="30DAYS"`) with
`months_after=1` — a window nominally reaching 2027-01-01 — returned
`ok: true` with only 4 post-fire observations and **no `warnings` field**
at all. The skill must compute the effective post-fire period itself
(`min(fire_date + months_after, today)`) and disclose it, rather than
relying on the tool to say the window was cut short.

## Error-response shape

Both `get_effis_burnt_areas` and `compute_metrics` return domain errors as
ordinary, successful MCP content — `isError: false` at the protocol level
— with the payload `{"ok": false, "error_type": "...", "error": "..."}`.
Verified error types and exact messages:

| Tool | `error_type` | Example `error` | Trigger |
|---|---|---|---|
| `get_effis_burnt_areas` | `invalid_filter` | `date_from is after date_to.` | reversed `date_from`/`date_to`, bad bbox, `min_area_ha > max_area_ha` |
| `compute_metrics` | `invalid_fire_date` | `Invalid fire_date: 11-08-2024. Expected YYYY-MM-DD.` | wrong date format |
| `compute_metrics` | `cdse_auth` | `CDSE credentials not set. Send HTTP headers X-CDSE-Client-Id and X-CDSE-Client-Secret.` | missing or invalid CDSE headers |
| `compute_metrics` | `invalid_bbox` | — | malformed bbox string |
| `compute_metrics` | `unknown_metric` | — | a `metrics` entry outside `ndvi`/`nbr`/`bais2`/`regrowth` |
| `compute_metrics` | `burn_mask_unavailable` | — | pre/post composites could not produce a usable burn mask |

Always check `ok` before reading any other field; the MCP call succeeding
is not evidence the domain request succeeded.
