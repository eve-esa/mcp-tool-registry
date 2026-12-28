# Water Quality MCP Server

MCP server for screening water quality at a place. It estimates turbidity (NDTI) and chlorophyll-a (NDCI) from Sentinel-2 via Microsoft Planetary Computer and lists nearby EEA bathing-water classifications. A single tool, `get_water_quality`, takes a `start_date` and an optional `end_date`: one day is compared with the same weeks in the three years before, and a period (for example a flood) is compared before vs. after, with a recovery timeline.

<!-- BEGIN GENERATED CITATION: edit CITATION.cff, then run `python scripts/citation.py servers/<name>` -->

## Authors

- **Raima Afra**, [@raima2001](https://github.com/raima2001), Pi School / Harvard University
- **Humayun**

## Citation

Citation metadata lives in [`CITATION.cff`](CITATION.cff). Convert it to BibTeX or APA with [cffconvert](https://github.com/citation-file-format/cffconvert): `cffconvert -i CITATION.cff -f bibtex`.

<!-- END GENERATED CITATION -->
