"""
OrbitCast — MCP Server
======================
Forecasts future Earth-observation acquisitions: when a satellite will image an area, whether ESA has scheduled
it, whether an optical image will be clear, when it can be downloaded, and which areas will be imaged in a time
window.

Sentinel-1/2 are discovered from ESA's plans and Landsat 8/9 is built in. Any other satellite can be used in
the `satellites` argument of a call, for that call only: find_satellite gives its name; the orbit comes from
CelesTrak and the swath from its CEOS instrument (orbitcast/ceos.py), unless the call sets them.

This file is the MCP interface only. One function per tool, with the docstring the model reads. The rest
is in the orbitcast/ folder.

Tools:
    forecast_observations    when will my area be imaged? (timeline, labels, download time; optional map files)
    observed_areas           which areas will be imaged in a time window? (map files + coverage)
    predict_passes           orbit geometry only
    get_acquisition_plan     ESA's scheduled data takes
    next_revisit_after       same-geometry revisits of a reference scene
    list_eo_satellites       the satellite catalogue
    find_satellite           look any satellite up by name or NORAD id (orbit saved? instruments, swath)

At start-up the server downloads the orbit data and ESA's plans in the background (warm-up), so the first
call does not wait for them.

Data (open, no credentials): CelesTrak GP (TLE, saved in the image at build), sentinels.copernicus.eu acquisition
plans, Open-Meteo.

observed_areas and forecast_observations(save_map=True) write a GeoJSON file and a PNG preview outside this folder
and list their absolute paths under "files" in the JSON. The launcher (shared/eve_mcp_runtime) attaches those
files. python server.py returns the paths and sends no bytes.

Usage:
    python -m eve_mcp_runtime server.py            # HTTP, with file attachment (the Docker image runs this)
    python server.py                               # HTTP without the launcher, http://localhost:8000/mcp
    python server.py --transport stdio             # stdio for MCP clients (Claude Desktop, Cursor)
    python test.py                                 # end-to-end checks against the live data sources
    python -m pytest test_unit.py                  # offline checks, no network


Environment (optional):
    ORBITCAST_CACHE        cache folder (default ~/.cache/orbitcast, else the temp dir)
    ORBITCAST_OUTPUT       GeoJSON/PNG output folder (default <system temp dir>/orbitcast_outputs)
    ORBITCAST_LATENCY_H    download delay per mission, e.g. "S1=12,S2=24" (default 24 h)
    ORBITCAST_SATELLITES   restrict the catalogue, e.g. "SENTINEL-1C,SENTINEL-2B"
    ORBITCAST_WARMUP       "0" disables the start-up download of orbit data and ESA plans
"""

from __future__ import annotations

import argparse
import contextlib
import json
import logging
import os
import sys
import threading

from fastmcp import FastMCP
from orbitcast import catalog, ceos, coverage, forecast, geojson, orbits
from pydantic import BaseModel, Field

logging.basicConfig(level=logging.INFO, stream=sys.stderr, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
logger = logging.getLogger("orbitcast-mcp")

# Instructions are optional, but help the model at the initialization of the MCP server
INSTRUCTIONS = (
    "Forecasts future Earth-observation acquisitions: when Sentinel-1, Sentinel-2 or Landsat will image an area "
    "(forecast_observations), which areas will be imaged in a time window (observed_areas), and when each image "
    "can be downloaded. Every result has a confidence label: planned (in ESA's plan), geometric (not confirmed), "
    "likely_usable / cloudy (optical only). Use days=N for 'the next N days'; do not guess dates. Areas are "
    "coordinates, not place names. Other satellites can be used per call in the satellites argument: call "
    "find_satellite first for their exact name; never guess a NORAD id or a swath."
)


def _warm_up() -> None:
    """Download the orbit data and ESA's plans, so the first tool call does not wait for them."""
    for step in (catalog.refresh_catalog, orbits.load_tles, forecast.sync_plans):
        try:
            step()
        except Exception as ex:  # warm-up is best effort: the tools retry on demand
            logger.warning("warm-up %s failed: %s", step.__name__, ex)
    logger.info("warm-up done")


@contextlib.asynccontextmanager
async def _lifespan(_server):
    """Start the warm-up in a background thread when the server starts (ORBITCAST_WARMUP=0 disables it)."""
    if os.getenv("ORBITCAST_WARMUP", "1") != "0":
        threading.Thread(target=_warm_up, name="orbitcast-warm-up", daemon=True).start()
    yield


mcp = FastMCP("OrbitCast", instructions=INSTRUCTIONS, lifespan=_lifespan)


class SatelliteSpec(BaseModel):
    """A satellite not in the catalogue, for this call only (results are 'geometric')."""

    name: str = Field(description='the name find_satellite gives, e.g. "ALOS 2"')
    norad_id: int = Field(0, description="only from find_satellite or the user, never guessed; the name is enough")
    tle_line1: str = Field("", description="with tle_line2, only TLE lines the user gave; never write them")
    tle_line2: str = ""
    instrument: str = Field("", description="which instrument's swath to use (see find_satellite); default the "
                                           "widest")
    swath_km: float = Field(0.0, description="only to override the known swath, or when find_satellite lists none: "
                                             "full width, centred on the track; for a satellite that tilts to its "
                                             "target, the width it can reach")
    near_km: float | None = Field(None, description="SAR instead of swath_km: near edge, km right of track")
    far_km: float | None = Field(None, description="far edge, km right of track")
    optical: bool | None = Field(None, description="false for radar; default from the instrument, else true")
    descending_only: bool = False
    latency_h: float = Field(24.0, description="hours to download")


def _run(fn, *args, satellites: list[str | SatelliteSpec] | None = None, **kwargs) -> str:
    """
    Refresh the satellite catalogue, run the tool and return its result (or the error) as JSON.

    Satellites defined as objects in `satellites` exist only while this call runs; all the names are passed to
    `fn` as satellite_names.
    """
    try:
        catalog.refresh_catalog()
        entries = [entry if isinstance(entry, str) else entry.model_dump() for entry in satellites or []]
        with catalog.call_satellites(entries) as satellite_names:
            if satellite_names is not None:
                kwargs["satellite_names"] = satellite_names
            result = fn(*args, **kwargs)
            if catalog.call_notes():  # where each satellite object's orbit came from (and any id mismatch)
                result["defined_satellites"] = catalog.call_notes()
            return json.dumps(result)
    except Exception as ex:  # Every failure is reported to the model as data
        logger.info("%s failed: %s", getattr(fn, "__name__", fn), ex)
        return json.dumps({"error": str(ex)})


@mcp.tool()
def forecast_observations(aoi: str, start: str = "", end: str = "", days: int = 0,
                          missions: list[str] | None = None, satellites: list[str | SatelliteSpec] | None = None,
                          max_cloud_pct: float = 30.0, min_coverage_pct: float = 20.0, save_map: bool = False,
                          filename: str = "") -> str:
    """
    Upcoming satellite images of an area, in time order: the main tool for questions like 'when will Sentinel-1
    next see this flood?' or 'will I get a clear Sentinel-2 image before Friday?'. Combines orbit prediction,
    ESA's acquisition plans and, for optical passes only, the forecast cloud cover. Radar (Sentinel-1) is not
    affected by cloud or smoke.

    Each image has expected_available_utc (acquisition + typical latency, 24 h by default): use it for 'when can
    I get the image?'. next_by_mission gives the next usable image per mission. Passes for which ESA's plan has
    no data take are dropped (counted in 'skipped').

    Labels: planned = in ESA's plan; geometric = not confirmed (beyond the plan, or no plan exists);
    likely_usable = optical, forecast cloud <= max_cloud_pct; cloudy = optical, above it.
    Sentinel-1 mode: IW = 250 km wide swath (default over land), EW = extra wide (sea, polar), SM = stripmap.
    Polarisation: DV = VV+VH, DH = HH+HV, SV = VV, SH = HH.

    With save_map=true the footprints are also saved as a GeoJSON file and a PNG map, listed under "files", and
    each image gets the pass_id that labels it on the map.

    Args:
        aoi: coordinates, never a place name (work them out yourself): a point 'lon,lat', longitude first,
            e.g. '-0.38,39.47' for Valencia (a 10 km box); 'west,south,east,north' in degrees; or a GeoJSON polygon.
        start: ISO-8601 UTC start; leave empty for now (past dates are rejected).
        end: ISO-8601 UTC end (max 30 days ahead). Prefer days.
        days: window length from start, e.g. 7 for 'the next 7 days' (default 10).
        missions: any of "S1", "S2", "LANDSAT" (default all).
        satellites: added to missions; given alone, only these. Each entry is a catalogue name, e.g.
            "SENTINEL-1C", or the name find_satellite gives for any other satellite, e.g. "ALOS 2" (its swath and
            sensor type are filled in), or an object to set them, e.g. {"name": "ENMAP", "swath_km": 750}.
        max_cloud_pct: cloud threshold for likely_usable (default 30).
        min_coverage_pct: ignore passes covering less of the area (default 20).
        save_map: also save the footprint map (GeoJSON + PNG).
        filename: optional map file name.
    """
    return _run(geojson.forecast_report, aoi, start, end, missions, max_cloud_pct, min_coverage_pct, days,
                save_map=save_map, filename=filename, satellites=satellites)


@mcp.tool()
def observed_areas(region: str = "", start: str = "", days: float = 1.0, missions: list[str] | None = None,
                   satellites: list[str | SatelliteSpec] | None = None, filename: str = "") -> str:
    """
    Which areas will be imaged in a future time window: the reverse of forecast_observations, for questions like
    'what will Sentinel-1 image over Spain tomorrow?' or 'how much of my region gets an image this week?'. Not
    for the past: OrbitCast cannot tell what was already imaged.

    Footprints come from ESA's plans for Sentinel-1/2 ('planned', all modes) and from orbit prediction beyond a
    plan and for other satellites ('geometric': where the satellite CAN image). They are saved as a GeoJSON file
    and a PNG map, listed under "files". The result gives footprints per satellite and, with a region, the % of
    it covered per mission and per day. A bbox also contains sea: say '% of the area' unless a real outline was
    passed.

    Args:
        region: coordinates, never a place name (work them out yourself): 'west,south,east,north' in degrees,
            e.g. '-9.5,36,3.4,43.8' for Spain; a point 'lon,lat' (longitude first); or GeoJSON. Up to 25 million
            km2. Empty = whole world (max 3 days).
        start: ISO-8601 UTC start; leave empty for now.
        days: window length, e.g. 1 for 'tomorrow', 7 for 'this week' (max 10 with a region).
        missions: any of "S1", "S2", "LANDSAT" (default all).
        satellites: added to missions; given alone, only these. Each entry is a catalogue name, e.g.
            "SENTINEL-1C", or the name find_satellite gives for any other satellite, e.g. "ALOS 2" (its swath and
            sensor type are filled in), or an object to set them, e.g. {"name": "ENMAP", "swath_km": 750}.
        filename: optional map file name.
    """
    return _run(coverage.observed_areas, region, start, days, missions, filename=filename, satellites=satellites)


@mcp.tool()
def predict_passes(aoi: str, start: str = "", end: str = "", days: int = 0,
                   satellites: list[str | SatelliteSpec] | None = None, min_coverage_pct: float = 10.0) -> str:
    """
    When satellites fly over an area, from orbit data and each sensor's swath only. Every pass is 'geometric':
    the satellite CAN image the area, nothing is confirmed. Use forecast_observations to know which passes will
    produce an image.

    Args:
        aoi: coordinates, never a place name (work them out yourself): a point 'lon,lat', longitude first,
            e.g. '-0.38,39.47' for Valencia (a 10 km box); 'west,south,east,north' in degrees; or a GeoJSON polygon.
        start: ISO-8601 UTC start; leave empty for now.
        end: ISO-8601 UTC end (max 30 days ahead). Prefer days.
        days: window length from start (default 7).
        satellites: default every catalogue satellite. Each entry is a catalogue name, e.g. "SENTINEL-1C", or the
            name find_satellite gives for any other satellite, e.g. "ALOS 2" (its swath and sensor type are filled
            in), or an object to set them, e.g. {"name": "ENMAP", "swath_km": 750}.
        min_coverage_pct: drop passes covering less of the area (default 10).
    """
    return _run(forecast.passes, aoi, start, end, min_coverage_pct=min_coverage_pct, days=days,
                satellites=satellites)


@mcp.tool()
def get_acquisition_plan(mission: str, aoi: str, start: str = "", end: str = "", days: int = 0) -> str:
    """
    The data takes ESA has scheduled over an area, from the official Sentinel-1 or Sentinel-2 acquisition plans
    (all 'planned'). Plans reach about two weeks ahead; sources.esa_plan_horizon_utc says how far per satellite.
    A data take is a recording strip: the area is seen somewhere between its start and end time.

    Args:
        mission: "S1" (gives mode and polarisation) or "S2".
        aoi: coordinates, never a place name (work them out yourself): a point 'lon,lat', longitude first,
            e.g. '-0.38,39.47' for Valencia (a 10 km box); 'west,south,east,north' in degrees; or a GeoJSON polygon.
        start: ISO-8601 UTC start; leave empty for now.
        end: ISO-8601 UTC end. Prefer days.
        days: window length from start (default 10).
    """
    return _run(forecast.acquisition_plan, mission, aoi, start, end, days)


@mcp.tool()
def next_revisit_after(satellite: str | SatelliteSpec, reference_time_utc: str, aoi: str, count: int = 3) -> str:
    """
    Next acquisitions with the same viewing geometry (same relative orbit) as a reference scene, for before/after
    change detection or InSAR. Catalogue satellites use the exact repeat cycle (S1 12 d, S2 10 d, Landsat 16 d),
    each date checked by orbit within 30 days. A satellite object is searched in its orbit: the next passes of the
    next 30 days in the same direction over the same ground track.

    Args:
        satellite: platform of the reference scene: a catalogue name, e.g. "SENTINEL-1C", or any other
            satellite as in forecast_observations.
        reference_time_utc: sensing time of the reference scene, ISO-8601 UTC (required).
        aoi: coordinates, never a place name (work them out yourself): a point 'lon,lat', longitude first,
            e.g. '-0.38,39.47' for Valencia (a 10 km box); 'west,south,east,north' in degrees; or a GeoJSON polygon.
        count: how many revisits to return (default 3, max 10).
    """
    return _run(_revisits, reference_time_utc, aoi, count, satellites=[satellite])


def _revisits(reference_time_utc: str, aoi: str, count: int, satellite_names: list[str]) -> dict:
    """next_revisit_after for the one satellite resolved by _run."""
    return forecast.revisits(satellite_names[0], reference_time_utc, aoi, count)


@mcp.tool()
def list_eo_satellites() -> str:
    """
    The satellites OrbitCast forecasts without extra input: the Sentinel-1/2 units ESA currently plans for and
    Landsat 8/9, with sensor, swath, repeat cycle, download latency and the age of the orbit data. Any other
    satellite can be used per call in the satellites argument (find_satellite gives its name).
    """
    return _run(forecast.catalogue)


@mcp.tool()
def find_satellite(query: str) -> str:
    """
    Look a satellite up by name, other name or NORAD id, before using any satellite outside the catalogue: the
    exact name to pass in satellites, its NORAD id, status, whether its orbit is saved, and its imaging
    instruments with their swath (radar: the band it can reach). Never guess a NORAD id or a swath: use this.
    Names and instruments come from the CEOS MIM database, orbits from CelesTrak.

    Args:
        query: a name or part of one, e.g. "RADARSAT", "KOMPSAT-3A", "EnMAP", or a NORAD id, e.g. "44322".
    """
    return _run(ceos.find, query)


# The tool functions
TOOLS = [forecast_observations, observed_areas, predict_passes, get_acquisition_plan, next_revisit_after,
         list_eo_satellites, find_satellite]


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="OrbitCast MCP server")
    parser.add_argument(
        "--transport",
        choices=["stdio", "http"],
        default="http",
        help="http (default) serves streamable-http on port 8000, as AgentCore needs; stdio for local MCP clients",
    )
    parser.add_argument("--port", type=int, default=8000, help="HTTP port (default 8000)")
    args = parser.parse_args()
    if args.transport == "stdio":
        mcp.run(transport="stdio")
    else:
        # port=8000 is the AgentCore contract. --port still overrides it.
        mcp.run(transport="streamable-http", host="0.0.0.0", port=args.port, path="/mcp", stateless_http=True)
