# Water Quality MCP Server

MCP server that shows how the water of a lake, river or coast looked from space. It estimates turbidity (NDTI) and chlorophyll-a (NDCI) from Sentinel-2 L2A through Microsoft Planetary Computer. The satellite part works worldwide, and no account is needed.

## Tool

`get_water_quality` takes coordinates, a `start_date` and an optional `end_date`:

- **One day:** the clear image nearest that day, compared with the same weeks in the three years before.
- **A period**, for example a flood: clear images before and after it, with a recovery timeline.

The values are satellite estimates, not measurements. They do not say whether bathing is safe, because satellites cannot see bacteria. Two other sources are listed next to them and never change the satellite indicators:

- **Official bathing-water classification** of designated sites within 5 km, from the EEA, or from the Environment Agency in Great Britain.
- **Station measurements in the USA** from USGS: the newest daily temperature, oxygen, pH, turbidity and chlorophyll up to the last day asked about, within 25 km.

When one source fails, the result still has the others.

## Configuration

`USGS_API_KEY` is optional and gives a higher USGS rate limit. To set it locally, copy `.env.template` to `.env` and fill it in.

## Files

| File | Content |
|---|---|
| `server.py` | The tool, input checks and the two reports |
| `sentinel2.py` | Planetary Computer calls and the choice of clear images |
| `indicators.py` | Levels, baseline comparison, recovery and findings |
| `bathing.py` | Official bathing-water classification (EEA, Environment Agency) |
| `usgs.py` | Daily values of USGS stations in the USA |
| `common.py` | Helpers shared by the modules |
| `test.py` | `python test.py --offline` for offline checks, `python test.py` to add live calls |

<!-- BEGIN GENERATED CITATION: edit CITATION.cff, then run `python scripts/citation.py servers/<name>` -->

## Authors

- **Raima Afra**, [@raima2001](https://github.com/raima2001), Pi School / Harvard University
- **Humayun**

## Citation

Citation metadata lives in [`CITATION.cff`](CITATION.cff). Convert it to BibTeX or APA with [cffconvert](https://github.com/citation-file-format/cffconvert): `cffconvert -i CITATION.cff -f bibtex`.

<!-- END GENERATED CITATION -->
