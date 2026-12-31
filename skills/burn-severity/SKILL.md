---
name: burn-severity
description: Assess wildfire or forest-fire burn severity from EFFIS burnt-area perimeters and Sentinel-2 burn metrics. Use when the user asks how badly an area burned, for dNBR or NBR severity classes, or for the area and percentage in each burn-severity class.
license: Apache-2.0
compatibility: Requires the effis MCP server from this registry; compute_metrics needs CDSE credentials configured as server headers.
---

# Burn severity

Assess how severely a wildfire burned an area, using EFFIS burnt-area
perimeters and Sentinel-2 burn metrics, and report the result in a fixed,
reproducible format with sources and uncertainty.

## When to use

- The user asks how badly a specific fire or area burned.
- The user asks for dNBR/NBR severity classes, or the area or percentage
  of a burnt area in each severity class.
- The user asks whether a recent fire is ready for a reliable
  burn-severity analysis.

Do not use this skill for current evacuation, safety or fire-danger advice;
point to official local emergency services instead, without stating a
specific phone number or agency name from memory — none of this skill's
tools provide one, and a wrong number (emergency numbers differ by
country) is worse than naming none. Do not use it for general weather or
climate questions without a specific fire.

## Tools

All three tools come from the `effis` server. Do not also load the separate
`geocode` server: it exposes a tool with the same name.

- `geocode_place` (server `effis`) — place name to bounding box.
- `get_effis_burnt_areas` (server `effis`) — EFFIS fire perimeters.
- `compute_metrics` (server `effis`) — Sentinel-2 burn metrics and
  severity pixel counts. Needs CDSE credentials configured on the server;
  never ask the user to paste secrets into the chat.

Always inspect the JSON payload itself. Domain failures from
`get_effis_burnt_areas` and `compute_metrics` are returned as successful MCP
content with `{"ok": false, "error_type": ..., "error": ...}`, not as MCP
protocol errors. `geocode_place` can instead return an `error` field. Never
treat a successful MCP response as proof that the tool succeeded.

## Steps

1. Identify the place and the fire period from the request. If no period
   is given, ask which fire or period is meant before calling any tool.
   Do not search several years and infer the intended fire from the
   largest or best-known match, unless the user asked for the latest,
   largest or only recorded fire.
2. Unless the user supplied a bounding box, call `geocode_place` with the
   place name, including the country when known (for example
   `Penteli, Greece`). For a town or local area, start with
   `buffer_km=20` so the search box can contain the fire perimeter; use a
   smaller buffer for a precise site and report the choice. Inspect
   `all_results`, not only `top_result`: if several plausible matches in
   different regions or countries exist, ask which one is meant before
   calling EFFIS. Do not infer the intended place merely because only one
   candidate lies inside EFFIS coverage.
3. Call `get_effis_burnt_areas` with the bounding box and the period
   (`date_from`/`date_to`). Use the EFFIS country code only when it is
   known (Greece is `EL`, not `GR`); omit `country` rather than guessing.
   Set `max_features` deliberately: the default is 50 and the hard cap is
   100. Note `matched_total` and `truncated`: the returned `fires` list
   holds only the largest matches, so a truncated result does not prove a
   smaller fire does not exist. Narrow the place, period or filters before
   concluding that the requested fire is absent. If `ok` is false, handle
   `error_type` before continuing; invalid filters use `invalid_filter`.
4. If no perimeter matches, say so plainly, state the place, period and
   filters searched, and suggest widening the period or area. Do not
   invent a severity class.
5. Pick the fire that matches the requested place and dates. Record its
   `id`, `area_ha`, `firedate`, `finaldate`, `fire_class` and bounding
   box. If several fires match, list the plausible candidates and ask
   which one to analyse. Proceed with one dominant match only when the
   request implies it, and state that assumption plus the next candidate
   instead of presenting the choice as unambiguous. A country-level or
   otherwise broad place (no town, region or specific site named) with
   several matching fires is not an incidental tie to break by size —
   the place itself is still ambiguous, so ask which fire is meant rather
   than assuming the largest one is wanted, even when one fire dominates
   by area. When reporting fires as tied or equally ranked, confirm their
   `area_ha` values are actually equal (state the tolerance if not exact),
   and make sure the count stated in prose matches the number of rows
   listed — do not fold in an adjacent, lower-ranked fire to round the
   group up.
6. Check whether the analysis is final or provisional. Label it
   provisional when `fire_class` is `30DAYS`, when the fire is younger
   than about 30 days, or when `fire_date + months_after` extends beyond
   today. The tool does not warn about an incomplete future window, so
   the skill must check this itself and state the effective post-fire
   period actually observed. If the user needs a final result for a fire
   younger than 30 days, say when to rerun it instead of presenting the
   provisional classes as final.
7. Call `compute_metrics` with the selected fire's bounding box and the
   `YYYY-MM-DD` date part of its `firedate`. Start light:
   `metrics=["nbr", "ndvi"]`, `months_before=2`, `months_after=2`,
   `max_cloud_cover=20`, `resolution_m=100`. Widen the windows or raise
   `max_cloud_cover` only when the first run returns too little usable
   data, and report that you did.
8. Read the severity classes from `severity_map.classes`. They are pixel
   counts inside the burn mask (`Low (1)`, `Mod-low (2)`,
   `Mod-high (3)`, `High (4)`), based on unscaled dNBR thresholds of
   0.10, 0.27, 0.44 and 0.66; see
   `references/effis-dnbr-thresholds.md`.
9. Report all four classes. Treat an absent class as zero only when
   `burned_pixels` is positive and the other returned classes account for
   the burn mask; otherwise report the class as unavailable. Compute each
   class share as class pixels / `burn_mask.burned_pixels`, and check that
   the class pixels and percentages reconcile with the burn mask. For
   approximate class area, first open the
   full `metrics_<fire_date>.json` file named in `files` and read
   `config.actual_resolution_m`; that field is not in the compact tool
   response. Read it fresh from this call's own output every time; do not
   reuse a resolution or class split read for an earlier call in this
   conversation, even for the same fire — a different run can land on a
   different grid. Then compute class pixels × `actual_resolution_m`² /
   10,000 hectares. If the full file cannot be opened, report pixels
   and percentages only and say class hectares could not be verified;
   do not silently assume the requested resolution was the actual one.
   Label hectares as an approximation and compare the total with the
   EFFIS `area_ha`. A mismatch is expected when pipelines, resolution,
   burn-mask threshold, composites or rectangular bbox versus perimeter
   polygon differ; explain it instead of forcing the totals to agree.
10. Sanity-check attribution before presenting the classes as this fire's
    severity. Compare approximate burn-mask area with EFFIS `area_ha`.
    A modest mismatch is expected, but if the mask is more than about
    three times the perimeter, the fire is comparable to one pixel, or
    the pre-fire NBR/NDVI series was already changing sharply for
    seasonal reasons, do not headline the classes as attributable to the
    fire. Report them only as a diagnostic, explain the likely resolution
    or seasonal-baseline problem, and say what would make the analysis
    trustworthy.
11. Report `severity_map.no_data_pixels` separately, together with
    `burn_mask.aoi_coverage_pre` and `burn_mask.aoi_coverage_post`.
    No-data is a whole-AOI quality signal, not a severity class; never
    count it as unburned or as part of the burn-mask percentages.
12. Report only facts returned by the tools or the cited methodology.
    Do not add deaths, damage, causes or local impact claims from memory
    unless a separate source is cited for them.

## Output

Use this structure:

- **Fire**: place, EFFIS fire id if available, fire dates, EFFIS area (ha).
- **Severity**: one row per class with pixels, percentage of burned
  pixels, and approximate area (ha).
- **Method**: tools called, bounding box, pre- and post-fire windows,
  resolution, cloud limit, dNBR thresholds and their source.
- **Data quality**: final or provisional status, `fire_class`, effective
  observation windows, pre/post observation counts, AOI coverage,
  no-data pixels, and warnings returned by the tools.
- **Uncertainty**: what could shift the classes (vegetation, season,
  image timing, moisture, terrain) and any mismatch with the EFFIS area.
- **Sources**: EFFIS burnt-area perimeter, Sentinel-2 metrics through
  CDSE, and the EFFIS dNBR threshold reference.

## Failure handling

- Any response with `ok: false`, or a `geocode_place` response with an
  `error` field: stop that branch, report the error, and do not continue
  as if data was returned. This applies even when the MCP call itself
  succeeded.
- Invalid EFFIS filter (`invalid_filter`): fix the named filter, such as
  reversed dates, an invalid bbox or `min_area_ha > max_area_ha`, and
  retry once. Otherwise report the error verbatim.
- Ambiguous place: show the candidate matches and ask for the
  country/region before searching EFFIS when `all_results` spans multiple
  countries. EFFIS coverage alone does not disambiguate the user's place.
- No perimeter found: report the search and suggest a wider period/area;
  check `truncated` before concluding there is no fire.
- Missing CDSE credentials (`cdse_auth`): explain that `compute_metrics`
  needs CDSE credentials supplied to the MCP server as the
  `X-CDSE-Client-Id` and `X-CDSE-Client-Secret` request headers, and that
  the EFFIS perimeter results above are still valid. Never request
  secrets in chat.
- Invalid bounding box or fire date: fix the format (`west,south,east,north`,
  `YYYY-MM-DD`) and retry once; otherwise report the error verbatim.
- Burn mask unavailable or heavy cloud: widen the pre/post windows or the
  cloud limit once, report the change, and label the result provisional
  if coverage stays poor.
- Any other tool error: report what failed and which step it blocks;
  do not fill the gap with estimates presented as measurements.
