# EFFIS Fire Detection MCP Server

MCP server for European wildfire analysis. It retrieves burnt area polygons from the European Forest Fire Information System (EFFIS) and computes Sentinel-2 NDVI and BAIS2 time series around fire events through the Copernicus Data Space Ecosystem.

`get_effis_burnt_areas` ranks every fire that matches the date, bbox, and filters, then returns only the largest `max_features` (at most 100). A year in EFFIS is about 20,000 fires, and the service does not sort by area. For the biggest fire in 2026, call it with `date="2026"` and `max_features=1`. A span of years uses `date_from` and `date_to` (`2024`, `2024-06`, or `2024-06-01`) with no `date`. `matched_total` is the full match count. Filters are `country` (Greece is `EL`), `province`, `commune`, `min_area_ha`, `max_area_ha`, `land_cover`, and `min_natura2000_pct`. `forest` is the sum of broadleaved, coniferous, and mixed forest. Province and commune use the EFFIS spelling, which is often not English. The default bbox is Europe (`-18,27,42,72`). When `EFFIS_SHAPEFILE_DIR` points at a `modis.ba.poly` dump, every query except `today`, `week`, and `month` is filtered on that file.

## Output files

The tools write GeoJSON, CSV, JSON, and plots under `EFFIS_SAVE_DIR`. When that variable is unset, they use a folder named `effis` in the system temp directory. The tool result names the absolute path of each file it means to return.

The image starts the server through `shared/eve_mcp_runtime`. That launcher reads those paths, attaches the files, and replaces each absolute path with the file name. Images become image blocks. Other files become embedded resources. It attaches at most `MCP_MAX_ATTACHMENTS` files (default 100), each at most `MCP_MAX_ATTACHMENT_BYTES` bytes (default 50 MB). A file past a cap is named in a note and is not attached. `python server.py` without the launcher returns the paths and does not attach the bytes.

EVE stores image and resource blocks as artifacts. Its defaults keep 100 files of 25 MB, so raise `ARTIFACT_MAX_BYTES` for a file the launcher already attached.

<!-- BEGIN GENERATED CITATION: edit CITATION.cff, then run `python scripts/citation.py servers/<name>` -->

## Authors

- **Antonio Lopez**, [@Lopez-Antonio](https://github.com/Lopez-Antonio), Pi School
- **Jino Rohit**, [@JINO-ROHIT](https://github.com/JINO-ROHIT), Pi School

## Citation

Citation metadata lives in [`CITATION.cff`](CITATION.cff). Convert it to BibTeX or APA with [cffconvert](https://github.com/citation-file-format/cffconvert): `cffconvert -i CITATION.cff -f bibtex`.

<!-- END GENERATED CITATION -->
