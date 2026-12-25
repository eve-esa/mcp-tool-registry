"""
End-to-end checks for the OrbitCast MCP server: python test.py

The goal is to confirm that the server works as an agent would use it. The tools are called through
the MCP protocol (in-memory client, no port) against the live data sources (CelesTrak, ESA,
Open-Meteo), so a pass means the whole chain works: tool registration, catalogue, orbit prediction,
ESA plans, clouds and file output.

What is checked (22 checks):
    Tools        all tools in server.TOOLS are exposed over MCP
    Catalogue    Sentinels are discovered from ESA's plan pages
    Forecast     a 7-day forecast for Valencia has a timeline, every image has a download time, labels are the
                 known ones, and SAR passes never get a cloud value
    Errors       bad input (place name, past date, unknown mission) returns an actionable error, not a crash
    Map files    forecast_observations(save_map=True) lists a GeoJSON and a PNG under "files", both inside the
                 output folder
                 even with a '../' file name
    Coverage     observed_areas returns coverage per mission for a region (Iberian Peninsula, 1 day) and its files
    Call sats    a satellite defined in the call (Sentinel-3A by NORAD id) is forecast next to a catalogue one,
                 gives revisits, is gone after the call, and invalid definitions return an error

Takes about a minute the first time (plan downloads), a few seconds after that. Output files go to a temp dir.
Exit code 0 = all checks passed, 1 = at least one failed.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
from pathlib import Path

# Set up before importing the server (hence "noqa E402" on the imports below).
HERE = Path(__file__).resolve().parent
os.environ.setdefault("ORBITCAST_OUTPUT", tempfile.mkdtemp(prefix="orbitcast_test_"))  # test files go to a temp dir
os.environ.setdefault("ORBITCAST_WARMUP", "0")  # the checks download what they need themselves
sys.path.insert(0, str(HERE))  # so "import server" works from any folder

from fastmcp import Client  # noqa: E402
from orbitcast.config import OUTPUT_DIR  # noqa: E402

import server  # noqa: E402

VALENCIA = "-0.55,39.25,-0.25,39.55"  # test area: west,south,east,north
FAILED = []  # names of failed checks


def check(name, cond, detail=""):
    """Print PASS/FAIL for one check and remember failures."""
    print(("PASS " if cond else "FAIL ") + name + (f"  ({detail})" if detail else ""))
    if not cond:
        FAILED.append(name)


async def main():
    def files_ok(result, *mime_types):
        """True if result["files"] has these MIME types, each an existing file directly in OUTPUT_DIR."""
        files = result.get("files") or []
        return ([f["mime_type"] for f in files] == list(mime_types)
                and all(Path(f["path"]).is_file() and Path(f["path"]).parent == OUTPUT_DIR for f in files))

    # MCP client connected to the server in memory (no network port).
    async with Client(server.mcp) as client:
        async def call(tool, **args):
            """Call a tool and return its JSON result as a dict (errors come back as {"error": ...})."""
            r = await client.call_tool(tool, args)
            return json.loads(r.content[0].text)

        # Tool list matches server.TOOLS
        tools = {t.name for t in await client.list_tools()}
        check("all tools exposed", tools == {f.__name__ for f in server.TOOLS}, sorted(tools))

        # List satellites catalogue: Sentinels discovered from ESA
        cat = await call("list_eo_satellites")
        names = {r["satellite"]: r for r in cat["satellites"]}
        check("ESA-discovered Sentinels in catalogue", any(r["source"] == "ESA acquisition plans" for r in names.values()),
              cat["catalogue"]["esa_source"])
        check("retired S1A/S1B not in catalogue", "SENTINEL-1A" not in names and "SENTINEL-1B" not in names)

        # Forecast for Valencia: download times, known labels, no cloud value on radar
        fc = await call("forecast_observations", aoi=VALENCIA, days=7)
        check("forecast has a timeline", bool(fc.get("timeline")), fc.get("error", ""))

        if fc.get("timeline"):
            check("every image has a download time", all("expected_available_utc" in p for p in fc["timeline"]))
            check("labels are known", {p["confidence"] for p in fc["timeline"]} <= {"planned", "geometric",
                                                                                     "likely_usable", "cloudy"})
            check("SAR never gets a cloud value", all("cloud_pct" not in p for p in fc["timeline"]
                                                      if p["sensor_type"] == "SAR"))

        # Bad input returns a helpful error instead of crashing
        err = await call("forecast_observations", aoi="Valencia")
        check("place name -> actionable error", "coordinates" in err.get("error", ""), err.get("error", "")[:60])
        err = await call("forecast_observations", aoi=VALENCIA, start="2024-06-01T00:00:00Z")
        check("past date -> error with today's date", "Today is" in err.get("error", ""))
        err = await call("forecast_observations", aoi=VALENCIA, missions=["NOPE"])
        check("unknown mission -> lists available ones", "Available" in err.get("error", ""))

        # Export: a GeoJSON and a PNG; a file name with "../" must not escape the output folder
        ex = await call("forecast_observations", aoi=VALENCIA, days=5, save_map=True, filename="../escape")
        check("forecast map: a GeoJSON and a PNG", files_ok(ex, "application/geo+json", "image/png"),
              ex.get("files") or ex.get("error"))
        check("forecast map stays in the output folder", all(Path(f["path"]).parent == OUTPUT_DIR
                                                            for f in ex.get("files") or [{"path": "/"}]))
        check("map passes carry a pass_id", any("pass_id" in p for p in ex.get("timeline", [])))
        check("compact sources, no provenance", "sources" in ex and "provenance" not in ex,
              [entry.get("source") for entry in ex.get("sources", [])])

        # Reverse query: coverage of a region, with its files
        oa = await call("observed_areas", region="-9.5,36.0,3.4,43.8", days=1)
        check("observed_areas gives coverage per mission", bool(oa.get("coverage")), oa.get("error", ""))
        check("observed_areas lists a GeoJSON and a PNG", files_ok(oa, "application/geo+json", "image/png"),
              oa.get("files"))

        # Satellite defined in the call (Sentinel-3A), mixed with a catalogue name
        s3 = {"name": "SENTINEL-3A-TEST", "norad_id": 41335, "swath_km": 1270, "descending_only": True}
        by_name = await call("predict_passes", aoi=VALENCIA, days=2,
                             satellites=[{"name": "Sentinel 3A", "swath_km": 1270, "descending_only": True}])
        check("orbit looked up by name", "found by name" in str(by_name.get("defined_satellites")),
              by_name.get("error") or by_name.get("defined_satellites"))
        fc3 = await call("forecast_observations", aoi=VALENCIA, days=3, satellites=[s3, "SENTINEL-1C"])
        sats3 = {p["satellite"] for p in fc3.get("timeline", [])}
        check("call satellite is forecast with a catalogue one", {"SENTINEL-3A-TEST", "SENTINEL-1C"} <= sats3,
              fc3.get("error") or sorted(sats3))
        check("call satellite is geometric only", {p["confidence"] for p in fc3.get("timeline", [])
                                                   if p["satellite"] == "SENTINEL-3A-TEST"}
              <= {"geometric", "likely_usable", "cloudy"})
        mixed = await call("forecast_observations", aoi=VALENCIA, days=3, missions=["S1"], satellites=[s3])
        missions_mixed = {p["mission"] for p in mixed.get("timeline", [])}
        check("missions and satellites add up", {"S1", "SENTINEL-3A-TEST"} <= missions_mixed,
              mixed.get("error") or sorted(missions_mixed))
        first_s3 = next((p["time_utc"] for p in fc3.get("timeline", []) if p["satellite"] == "SENTINEL-3A-TEST"), "")
        rv = await call("next_revisit_after", satellite=s3, reference_time_utc=first_s3, aoi=VALENCIA, count=1)
        shifts = [r.get("track_shift_km", 99) for r in rv.get("revisits", [])]
        check("call satellite revisit found in its orbit (27 d repeat)",
              "orbit search" in rv.get("method", "") and bool(shifts) and max(shifts) <= 25,
              rv.get("error") or rv.get("revisits"))

        # Nothing is stored: the next call does not know it
        cat2 = await call("list_eo_satellites")
        check("call satellite is gone after the call",
              "SENTINEL-3A-TEST" not in {r["satellite"] for r in cat2["satellites"]})
        err = await call("predict_passes", aoi=VALENCIA, days=1, satellites=["SENTINEL-3A-TEST"])
        check("call satellite name alone -> not kept from the earlier call", "error" in err, err)

        # The orbit's source is reported, also under sources; an unknown NORAD id is not called "unreachable"
        check("call satellite orbit source reported",
              any("NORAD 41335:" in n.get("orbit", "") and "warning" not in n
                  for n in fc3.get("defined_satellites", [])), fc3.get("defined_satellites"))
        check("call satellite orbit listed under sources",
              any(entry.get("gave", "").startswith("orbits") and "SENTINEL-3A-TEST" in entry.get("satellites", [])
                  for entry in fc3.get("sources", [])), fc3.get("sources"))
        ghost = await call("predict_passes", aoi=VALENCIA, days=1,
                           satellites=[{"name": "GHOST", "norad_id": 99999, "swath_km": 30}])
        check("unknown NORAD id -> no orbit data", "no current orbit data" in ghost.get("error", ""),
              ghost.get("error", "")[:80])

        # Without a swath, CEOS gives it (NORAD 41335 is Sentinel-3A)
        s3 = await call("forecast_observations", aoi=VALENCIA, days=1, satellites=[{"name": "X", "norad_id": 41335}])
        check("definition without swath -> CEOS swath",
              "[CEOS]" in str(s3.get("defined_satellites")), s3.get("error", s3.get("defined_satellites")))

    print(f"\n{'ALL PASSED' if not FAILED else f'{len(FAILED)} FAILED: {FAILED}'}")
    return 1 if FAILED else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
