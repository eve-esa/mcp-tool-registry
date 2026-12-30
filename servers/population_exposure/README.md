# Population Exposure

Call `burned_area_population_exposure` with a selected wildfire perimeter and receive the population estimates and an Atlas blue PNG in one MCP response. The server fetches WorldPop count rasters directly and needs no user credentials.

Pass a WGS84 GeoJSON Polygon, MultiPolygon, or Feature as `perimeter`, together with `place`, `fire_date` (YYYY-MM-DD), `year` (WorldPop population year) and optional `buffer_km` (default 5). Supply the selected geometry from EFFIS or another source. The tool does not discover events from place names.

WorldPop covers 2015 through 2030. By default an unavailable population year raises an error. Set `use_nearest_year` to `true` to use the nearest endpoint instead. For example, requesting 2010 uses 2015; requesting 2031 uses 2030. The fire date stays as supplied. The text and map label the raster year and its difference from the requested population year.

Primary exposure counts modelled residents within the perimeter. Secondary exposure counts additional residents within the surrounding ring. Counts use the fraction of each raster cell in the zone and assume population is evenly distributed within that cell. Unassigned pixels are excluded. Both figures describe residential proximity. The default distance follows [research on secondary exposure](https://doi.org/10.1038/s41893-023-01163-z). Population data come from [WorldPop](https://api.worldpop.org/v3/documentation).

Install the dependencies with `pip install -r requirements.txt`. Run `python test.py` for the offline MCP test. For file attachments, start the container with its default shared launcher (HTTP port 8000).

<!-- BEGIN GENERATED CITATION: edit CITATION.cff, then run `python scripts/citation.py servers/<name>` -->

## Authors

- **Vasileios Botsos**, [@Vasileios-B](https://github.com/Vasileios-B), National Technical University of Athens (NTUA)
- **Naseer Hamza Muhammad**, [@HamzaNaseerFHWS](https://github.com/HamzaNaseerFHWS), University of Würzburg
- **William Gairin**
- **[Himansu Pradhan](https://github.com/TunaHim)**, [@TunaHim](https://github.com/TunaHim), [ORCID](https://orcid.org/0000-0002-5642-8490)

## Citation

Citation metadata lives in [`CITATION.cff`](CITATION.cff). Convert it to BibTeX or APA with [cffconvert](https://github.com/citation-file-format/cffconvert): `cffconvert -i CITATION.cff -f bibtex`.

<!-- END GENERATED CITATION -->
