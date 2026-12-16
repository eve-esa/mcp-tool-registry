# Ice Surface Elevation Change MCP Server

A time series tool for analysing ice surface elevation change over
glaciers, ice caps, and ice sheets. The service summarises gridded
elevation-change data from CryoSat-2 CryoTEMPO-EOLIS and/or ICESat-2 ATL15
within a user-defined WGS84 polygon, producing plots and optional CSV outputs
of elevation change through time.

The MCP server supports plots and CSV data for EOLIS, ATL15, or both. Coverage
is limited to the selected gridded products' available regions.

`ice_surface_elevation_change` accepts a GeoJSON `Polygon` or `MultiPolygon` geometry in
WGS84 longitude/latitude order, with closed rings. Optionally supply
`percentiles` (0–100) to include alongside the mean. Set `method` to `plot`
(the default) or `csv` to choose the output. `dataset_names` defaults to
`["EOLIS"]`; select `["ATL15"]` or both datasets as needed. For example,
this polygon covers Jakobshavn Glacier in Greenland:

```json
{
  "custom_polygon": {
    "type": "Polygon",
    "coordinates": [[
      [-50.4053021571917, 69.66887516185577],
      [-50.4053021571917, 68.68223982638585],
      [-46.60935342100282, 68.68223982638585],
      [-46.60935342100282, 69.66887516185577],
      [-50.4053021571917, 69.66887516185577]
    ]]
  },
  "percentiles": [25, 50, 75],
  "method": "csv",
  "dataset_names": ["EOLIS", "ATL15"],
  "outlier_removal": {
    "iqr_scale_factor": 1.5,
    "seasonal_interval_days": 360,
    "moving_average_window_duration_days": 30,
    "is_coverage_used": true
  }
}
```

Omit `percentiles` to return the mean only. The launcher attaches the PNG or
CSV to the MCP response. When both datasets are requested as CSV, a separate
file is attached for each, labelled with its dataset. Outlier removal is
optional; when provided, all four fields are required. The values above are
examples, not defaults.

When both datasets are plotted, the API may add a separately labelled ATL15
series offset to align with EOLIS. CSV files contain the unaligned series.

## Earthwave's API

To call Earthwave's API directly, send a POST request to the endpoint below,
choosing `plot` for a PNG or `csv` for time-series data:

```text
https://production---ew-online-processing-hnpxycbaha-ew.a.run.app/companion/elevation_change/{plot|csv}
```

For example, the following requests a plot for both datasets, with percentiles
and outlier removal:

```bash
curl --fail-with-body --request POST \
  'https://production---ew-online-processing-hnpxycbaha-ew.a.run.app/companion/elevation_change/plot' \
  --header 'Content-Type: application/json' \
  --data '{
    "custom_polygon": {
      "type": "Polygon",
      "coordinates": [[
        [-50.4053021571917, 69.66887516185577],
        [-50.4053021571917, 68.68223982638585],
        [-46.60935342100282, 68.68223982638585],
        [-46.60935342100282, 69.66887516185577],
        [-50.4053021571917, 69.66887516185577]
      ]]
    },
    "dataset_names": ["EOLIS", "ATL15"],
    "percentiles": [25, 50, 75],
    "outlier_removal": {
      "iqr_scale_factor": 1.5,
      "seasonal_interval_days": 360,
      "moving_average_window_duration_days": 30,
      "is_coverage_used": true
    }
  }'
```

Use `/csv` instead of `/plot` with the same request body to request CSV
outputs. The response contains an `image_url` for a plot, a `csv_url` for one
dataset, or `csv_urls` for multiple datasets.

`custom_polygon` is required. `dataset_names` accepts `EOLIS`, `ATL15`, or
both and defaults to `EOLIS`; `percentiles` and `outlier_removal` are optional.
When using outlier removal, provide all four fields shown above. The numerical
values are examples, not defaults.

## Tests

With pytest and the server requirements installed, run the offline tests from
the repository root:

```bash
python -m pytest -q servers/ice_surface_elevation_change/test.py
```

### Manual integration test

With the server requirements installed, Docker running and internet access,
run `python -m servers.ice_surface_elevation_change.integration_check` from the
repository root. This builds a temporary image and calls the live API.

<!-- BEGIN GENERATED CITATION: edit CITATION.cff, then run `python scripts/citation.py servers/<name>` -->

## Authors

- **Matt Walsh**, Earthwave
- **Carolyn Michael**, Earthwave
- **Nicola Sorace**, Earthwave
- **Reece Carr**, Earthwave

## Citation

Citation metadata lives in [`CITATION.cff`](CITATION.cff). Convert it to BibTeX or APA with [cffconvert](https://github.com/citation-file-format/cffconvert): `cffconvert -i CITATION.cff -f bibtex`.

<!-- END GENERATED CITATION -->
