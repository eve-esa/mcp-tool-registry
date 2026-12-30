"""
World Settlement Footprint (WSF) MCP Server
===========================================
An MCP server that tells an agent how much of an area is human settlement
today, and how that settlement grew over three decades, using two DLR
products derived from satellite imagery:

- WSF 2019: a global 10 m binary mask of settlement extent (Sentinel-1/2)
- WSF Evolution: a global ~30 m map of the year each pixel was first
  detected as settled, 1985 to 2015 (Landsat)

Only the pixels around the requested location are read from DLR's public
GeoTIFF tiles. No credentials are required.

Tools:
    get_settlement_share   — % and hectares of settlement within a radius (2019)
    get_settlement_growth  — settlement % per period 1985-2015 within a radius
    get_settlement_tracker — new settlement per half-year 2017-2026 within a radius (WSF Tracker, 10 m)
    assess_land_take       — land-take rate, trend and infill vs sprawl (planning indicators)

Usage:
    python server.py                               # streamable-http transport (default)
    python server.py --transport stdio             # stdio transport

Requirements:
    pip install "mcp[cli]==1.27.0" rasterio numpy python-dotenv
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import sys
from collections.abc import Callable
from pathlib import Path

import numpy as np
import rasterio
from dotenv import load_dotenv
from mcp.server.fastmcp import FastMCP
from rasterio.errors import RasterioIOError
from rasterio.windows import Window, from_bounds

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s - %(message)s",
    stream=sys.stderr,
)
logger = logging.getLogger("wsf-mcp")

_SERVER_DIR = Path(__file__).resolve().parent
load_dotenv(_SERVER_DIR / ".env", override=False)

# Where the tiles live and how a tile is named. {lon} and {lat} are the integer
# lower-left corner of the tile. Overridable to point at a mirror or test tiles.
WSF_BASE_URL = os.getenv("WSF_BASE_URL", "https://download.geoservice.dlr.de/WSF2019/files")
WSF_TILE_TEMPLATE = os.getenv("WSF_TILE_TEMPLATE", "WSF2019_v1_{lon}_{lat}.tif")
WSF_EVO_BASE_URL = os.getenv("WSF_EVO_BASE_URL", "https://download.geoservice.dlr.de/WSF_EVO/files")
WSF_EVO_TILE_TEMPLATE = os.getenv(
    "WSF_EVO_TILE_TEMPLATE", "WSFevolution_v1_{lon}_{lat}/WSFevolution_v1_{lon}_{lat}.tif"
)
TILE_SIZE_DEG = int(os.getenv("WSF_TILE_SIZE_DEG", "2"))

# WSF Tracker is ONE global file (not tiles). Pixel value 0 = no settlement; values 1..20 are the
# half-year in which settlement was first detected: 1 = 2016-07, 2 = 2017-01, ... 20 = 2026-01.
WSF_TRACKER_URL = os.getenv(
    "WSF_TRACKER_URL",
    "https://download.geoservice.dlr.de/WSFTRACKER/files/WSF_Tracker_20160701-20260101.tif",
)
TRACKER_MAX_VALUE = 20

SETTLEMENT_VALUE = 255
EVO_FIRST_YEAR = 1985
EVO_LAST_YEAR = 2015
EVO_MILESTONES = (1985, 1990, 1995, 2000, 2005, 2010, 2015)
MIN_RADIUS_M = 50
MAX_RADIUS_M = 5000
EARTH_RADIUS_M = 6_371_008.8

_GDAL_ENV = {
    "GDAL_DISABLE_READDIR_ON_OPEN": "EMPTY_DIR",
    "CPL_VSIL_CURL_ALLOWED_EXTENSIONS": ".tif",
    "GDAL_HTTP_TIMEOUT": "30",
    "GDAL_HTTP_MAX_RETRY": "2",
}

mcp = FastMCP("World Settlement Footprint", host="0.0.0.0", port=8000, stateless_http=True)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


class InputError(ValueError):
    """Invalid user input. The message is written for the agent to act on."""


def _validate(latitude: float, longitude: float, radius_m: float) -> None:
    if not -90 <= latitude <= 90:
        raise InputError(f"latitude must be between -90 and 90, got {latitude}.")
    if not -180 <= longitude <= 180:
        raise InputError(f"longitude must be between -180 and 180, got {longitude}.")
    if not MIN_RADIUS_M <= radius_m <= MAX_RADIUS_M:
        raise InputError(f"radius_m must be between {MIN_RADIUS_M} and {MAX_RADIUS_M} metres, got {radius_m}.")


def _make_path(base_url: str, template: str) -> Callable[[int, int], str]:
    def path(lon_origin: int, lat_origin: int) -> str:
        name = template.format(lon=lon_origin, lat=lat_origin)
        if base_url.startswith(("http://", "https://")):
            return f"/vsicurl/{base_url}/{name}"
        return str(Path(base_url) / name)

    return path


_tile_path = _make_path(WSF_BASE_URL, WSF_TILE_TEMPLATE)
_evo_tile_path = _make_path(WSF_EVO_BASE_URL, WSF_EVO_TILE_TEMPLATE)


def _bbox(latitude: float, longitude: float, radius_m: float) -> tuple[float, float, float, float]:
    dlat = math.degrees(radius_m / EARTH_RADIUS_M)
    dlon = math.degrees(radius_m / (EARTH_RADIUS_M * math.cos(math.radians(latitude))))
    return longitude - dlon, latitude - dlat, longitude + dlon, latitude + dlat


def _tiles_for_bbox(west: float, south: float, east: float, north: float) -> list[tuple[int, int]]:
    lon0 = math.floor(west / TILE_SIZE_DEG) * TILE_SIZE_DEG
    lat0 = math.floor(south / TILE_SIZE_DEG) * TILE_SIZE_DEG
    tiles = []
    lat = lat0
    while lat < north:
        lon = lon0
        while lon < east:
            tiles.append((lon, lat))
            lon += TILE_SIZE_DEG
        lat += TILE_SIZE_DEG
    return tiles


def _circle_values(
    tile_path: Callable[[int, int], str], latitude: float, longitude: float, radius_m: float
) -> tuple[np.ndarray, int]:
    """Return all pixel values whose centres fall inside the circle, and the number of missing tiles."""
    west, south, east, north = _bbox(latitude, longitude, radius_m)
    cos_lat = math.cos(math.radians(latitude))
    chunks: list[np.ndarray] = []
    missing = 0

    with rasterio.Env(**_GDAL_ENV):
        for lon0, lat0 in _tiles_for_bbox(west, south, east, north):
            try:
                src = rasterio.open(tile_path(lon0, lat0))
            except RasterioIOError:
                missing += 1  # DLR only ships tiles that contain land
                continue
            with src:
                # DLR tiles overlap slightly; read only this tile's nominal 2x2 degree cell.
                w = max(west, lon0)
                s = max(south, lat0)
                e = min(east, lon0 + TILE_SIZE_DEG)
                n = min(north, lat0 + TILE_SIZE_DEG)
                win = from_bounds(w, s, e, n, src.transform)
                win = win.round_offsets().round_lengths().intersection(Window(0, 0, src.width, src.height))
                data = src.read(1, window=win)
                if data.size == 0:
                    continue
                t = src.window_transform(win)
                rows, cols = np.indices(data.shape)
                dx = np.radians(t.c + (cols + 0.5) * t.a - longitude) * EARTH_RADIUS_M * cos_lat
                dy = np.radians(t.f + (rows + 0.5) * t.e - latitude) * EARTH_RADIUS_M
                values = data[(dx * dx + dy * dy) <= radius_m * radius_m]
                if src.nodata is not None:
                    values = values[values != src.nodata]
                chunks.append(values)

    values = np.concatenate(chunks) if chunks else np.array([], dtype=np.int32)
    return values, missing


def _no_data_error(missing: int) -> dict:
    if missing:
        return {
            "error": "No WSF data for this area. It is most likely open water, or the tile could not be downloaded."
        }
    return {"error": "Only no-data pixels in this area."}


def _interpret(percent: float) -> str:
    if percent >= 60:
        return "densely settled (urban core)"
    if percent >= 30:
        return "mostly settled (urban / suburban)"
    if percent >= 10:
        return "partly settled (village or urban fringe)"
    if percent > 0:
        return "sparsely settled (rural)"
    return "no settlement detected"


def _settlement_share(latitude: float, longitude: float, radius_m: float) -> dict:
    values, missing = _circle_values(_tile_path, latitude, longitude, radius_m)
    if values.size == 0:
        return _no_data_error(missing)

    circle_ha = math.pi * radius_m * radius_m / 10_000
    share = float(np.count_nonzero(values == SETTLEMENT_VALUE)) / values.size
    return {
        "center": {"latitude": latitude, "longitude": longitude},
        "radius_m": radius_m,
        "settlement_percent": round(100 * share, 1),
        "settlement_area_ha": round(share * circle_ha, 1),
        "total_area_ha": round(circle_ha, 1),
        "interpretation": _interpret(100 * share),
        "data_year": 2019,
        "resolution_m": 10,
        "source": "World Settlement Footprint 2019, DLR (CC BY 4.0)",
        "source_url": "https://geoservice.dlr.de/web/maps/eoc:wsf2019",
    }


def _settlement_growth(latitude: float, longitude: float, radius_m: float) -> dict:
    values, missing = _circle_values(_evo_tile_path, latitude, longitude, radius_m)
    if values.size == 0:
        return _no_data_error(missing)

    total = values.size
    circle_ha = math.pi * radius_m * radius_m / 10_000
    years = values[(values >= EVO_FIRST_YEAR) & (values <= EVO_LAST_YEAR)]

    timeline = []
    for year in EVO_MILESTONES:
        share = float(np.count_nonzero(years <= year)) / total
        timeline.append(
            {
                "year": year,
                "settlement_percent": round(100 * share, 1),
                "settlement_area_ha": round(share * circle_ha, 1),
            }
        )

    start, end = timeline[0], timeline[-1]
    new_ha = round(end["settlement_area_ha"] - start["settlement_area_ha"], 1)
    periods = [
        {
            "period": f"{a['year'] + 1}-{b['year']}",
            "new_ha": round(b["settlement_area_ha"] - a["settlement_area_ha"], 1),
        }
        for a, b in zip(timeline, timeline[1:], strict=False)
    ]
    fastest = max(periods, key=lambda p: p["new_ha"]) if new_ha > 0 else None

    return {
        "center": {"latitude": latitude, "longitude": longitude},
        "radius_m": radius_m,
        "timeline": timeline,
        "change_1985_2015": {
            "percentage_points": round(end["settlement_percent"] - start["settlement_percent"], 1),
            "new_settlement_ha": new_ha,
            "growth_factor": round(end["settlement_area_ha"] / start["settlement_area_ha"], 2)
            if start["settlement_area_ha"] > 0
            else None,
        },
        "fastest_growth_period": fastest,
        "note": "1985 includes all settlement that existed by 1985. At ~30 m resolution a pixel counts as settled "
        "if it is partly built, so these percentages are HIGHER than the 10 m WSF 2019 figure for the same area. "
        "A lower 2019 value is a resolution effect, not a decline.",
        "source": "World Settlement Footprint Evolution 1985-2015, DLR (CC BY 4.0)",
        "source_url": "https://geoservice.dlr.de/web/maps/eoc:wsfevolution",
    }


LAND_TAKE_PERIODS = ((1986, 1995), (1996, 2005), (2006, 2015))
NEIGHBOURHOOD_M = 100  # radius used to judge whether new settlement grew inside or next to existing fabric
DISCLAIMER = (
    "Indicators from satellite data at ~30 m to inform planning discussions; not a legal assessment of any "
    "plan, permit or plot. Report this to the user."
)
POLICY_CONTEXT = {
    "germany_land_take_target": "Federal target: under 30 ha/day of new settlement and transport area by 2030, "
    "net zero land take by 2050 (German Sustainability Strategy; Umweltbundesamt). This is a national total: "
    "do not compare a local ha/year rate with it directly; compare the local trend direction instead.",
    "germany_baugb_1a": "BauGB §1a(2): use land sparingly; prioritise reuse, densification and other inner "
    "development (Innenentwicklung) over new land take.",
    "eu": "EU aim of no net land take by 2050.",
    "disclaimer": DISCLAIMER,
}


def _box_sum(a: np.ndarray, r: int) -> np.ndarray:
    """Sum of a over a (2r+1) x (2r+1) window around each pixel (zero padded)."""
    p = np.pad(a, ((r + 1, r), (r + 1, r))).astype(np.int64)
    c = p.cumsum(0).cumsum(1)
    k = 2 * r + 1
    return c[k:, k:] - c[:-k, k:] - c[k:, :-k] + c[:-k, :-k]


def _land_take(latitude: float, longitude: float, radius_m: float) -> dict:
    from rasterio.merge import merge

    margin = NEIGHBOURHOOD_M * 2
    west, south, east, north = _bbox(latitude, longitude, radius_m + margin)
    with rasterio.Env(**_GDAL_ENV):
        sources = []
        for lon0, lat0 in _tiles_for_bbox(west, south, east, north):
            try:
                sources.append(rasterio.open(_evo_tile_path(lon0, lat0)))
            except RasterioIOError:
                continue
        if not sources:
            return _no_data_error(1)
        try:
            mosaic, t = merge(sources, bounds=(west, south, east, north), nodata=0)
        finally:
            for s in sources:
                s.close()
    data = mosaic[0]

    cos_lat = math.cos(math.radians(latitude))
    rows, cols = np.indices(data.shape)
    dx = np.radians(t.c + (cols + 0.5) * t.a - longitude) * EARTH_RADIUS_M * cos_lat
    dy = np.radians(t.f + (rows + 0.5) * t.e - latitude) * EARTH_RADIUS_M
    inside = dx * dx + dy * dy <= radius_m * radius_m
    pixel_ha = (math.radians(abs(t.a)) * EARTH_RADIUS_M) ** 2 * cos_lat / 10_000
    r_px = max(1, round(NEIGHBOURHOOD_M / (math.radians(abs(t.e)) * EARTH_RADIUS_M)))
    window = (2 * r_px + 1) ** 2

    periods = []
    totals = {"infill": 0, "edge_expansion": 0, "outlying": 0}
    for y0, y1 in LAND_TAKE_PERIODS:
        existing = ((data >= EVO_FIRST_YEAR) & (data < y0)).astype(np.int8)
        new = inside & (data >= y0) & (data <= y1)
        share_around = _box_sum(existing, r_px) / window
        counts = {
            "infill": int(np.count_nonzero(new & (share_around >= 0.5))),
            "edge_expansion": int(np.count_nonzero(new & (share_around > 0) & (share_around < 0.5))),
            "outlying": int(np.count_nonzero(new & (share_around == 0))),
        }
        n_new = sum(counts.values())
        for key, v in counts.items():
            totals[key] += v
        periods.append(
            {
                "period": f"{y0}-{y1}",
                "new_ha": round(n_new * pixel_ha, 1),
                "ha_per_year": round(n_new * pixel_ha / (y1 - y0 + 1), 1),
                "infill_percent": round(100 * counts["infill"] / n_new, 1) if n_new else None,
            }
        )

    n_total = sum(totals.values())
    if n_total == 0:
        return {
            "center": {"latitude": latitude, "longitude": longitude},
            "radius_m": radius_m,
            "summary": "No new settlement detected between 1986 and 2015 in this area.",
            "policy_context": POLICY_CONTEXT,
        }

    early, late = periods[1]["ha_per_year"], periods[2]["ha_per_year"]
    if early == 0:
        trend = "new land take started after 2005" if late > 0 else "no land take in either period"
    else:
        change = (late - early) / early
        trend = "slowing" if change < -0.1 else "accelerating" if change > 0.1 else "stable"
    shares = {k: round(100 * v / n_total, 1) for k, v in totals.items()}
    dominant = max(shares, key=shares.get)

    return {
        "center": {"latitude": latitude, "longitude": longitude},
        "radius_m": radius_m,
        "land_take_by_period": periods,
        "land_take_trend_2006_2015_vs_1996_2005": trend,
        "growth_pattern_1986_2015_percent": shares,
        "dominant_growth_pattern": dominant,
        "note": DISCLAIMER,
        "definitions": {
            "infill": f"new settlement where at least half of the surroundings within {NEIGHBOURHOOD_M} m were "
            "already settled (inner development)",
            "edge_expansion": "new settlement adjoining existing settlement at its edge",
            "outlying": f"new settlement with no existing settlement within {NEIGHBOURHOOD_M} m (leapfrog / greenfield)",
        },
        "policy_context": POLICY_CONTEXT,
        "source": "World Settlement Footprint Evolution 1985-2015, DLR (CC BY 4.0)",
        "source_url": "https://geoservice.dlr.de/web/maps/eoc:wsfevolution",
    }


def _tracker_label(value: int) -> str:
    """Pixel value 1..20 -> the date label DLR gives it (1 = 2016-07-01, 2 = 2017-01-01, ...)."""
    months = 6 + 6 * (value - 1)  # months after 2016-01
    return f"{2016 + months // 12}-{months % 12 + 1:02d}-01"


def _tracker_counts(latitude: float, longitude: float, radius_m: float) -> tuple[np.ndarray, int, float]:
    """Count Tracker pixels per value (index 0..20) inside the circle.

    Returns (counts, pixels_in_circle, pixel_area_ha). Only the small window around the point is
    downloaded from the single global file.
    """
    west, south, east, north = _bbox(latitude, longitude, radius_m)
    cos_lat = math.cos(math.radians(latitude))
    path = f"/vsicurl/{WSF_TRACKER_URL}" if WSF_TRACKER_URL.startswith(("http://", "https://")) else WSF_TRACKER_URL
    with rasterio.Env(**_GDAL_ENV), rasterio.open(path) as src:
        win = from_bounds(west, south, east, north, src.transform).round_offsets().round_lengths()
        win = win.intersection(Window(0, 0, src.width, src.height))
        data = src.read(1, window=win)
        t = src.window_transform(win)
    if data.size == 0:
        return np.zeros(TRACKER_MAX_VALUE + 1, dtype=np.int64), 0, 0.0
    rows, cols = np.indices(data.shape)
    dx = np.radians(t.c + (cols + 0.5) * t.a - longitude) * EARTH_RADIUS_M * cos_lat
    dy = np.radians(t.f + (rows + 0.5) * t.e - latitude) * EARTH_RADIUS_M
    inside = dx * dx + dy * dy <= radius_m * radius_m
    values = data[inside]
    counts = np.bincount(values[values <= TRACKER_MAX_VALUE], minlength=TRACKER_MAX_VALUE + 1)
    pixel_ha = (math.radians(abs(t.a)) * EARTH_RADIUS_M) ** 2 * cos_lat / 10_000
    return counts, int(values.size), pixel_ha


def _settlement_tracker(latitude: float, longitude: float, radius_m: float) -> dict:
    counts, n_pixels, pixel_ha = _tracker_counts(latitude, longitude, radius_m)
    if n_pixels == 0:
        return _no_data_error(1)

    circle_ha = math.pi * radius_m * radius_m / 10_000
    ha = counts * pixel_ha
    baseline_ha = float(ha[1])
    half_years = [
        {"first_detected": _tracker_label(v), "new_ha": round(float(ha[v]), 1)}
        for v in range(2, TRACKER_MAX_VALUE + 1)
    ]
    new_ha = float(ha[2:].sum())
    peak = max(half_years, key=lambda h: h["new_ha"]) if new_ha > 0 else None
    total_ha = baseline_ha + new_ha

    peak_text = (
        f"The largest half-year was {peak['first_detected'][:7]} with {peak['new_ha']} ha "
        "(single half-years can jump because of satellite image dates)."
        if peak
        else "No new settlement was detected."
    )
    summary = (
        f"Before 2017, {round(baseline_ha, 1)} ha of this circle was already settled (existing, NOT new construction). "
        f"From 2017-01 to 2026-01, {round(new_ha, 1)} ha of new settlement was detected. {peak_text} "
        f"Settled area now: {round(total_ha, 1)} ha ({round(100 * total_ha / circle_ha, 1)}% of the circle). "
        "Always state the already-existing part before the new part."
    )

    return {
        "summary": summary,
        "center": {"latitude": latitude, "longitude": longitude},
        "radius_m": radius_m,
        "total_area_ha": round(circle_ha, 1),
        "settlement_already_present_at_start_ha": round(baseline_ha, 1),
        "new_settlement_by_half_year": half_years,
        "new_settlement_total_ha_2017_2026": round(new_ha, 1),
        "settlement_now_ha": round(total_ha, 1),
        "settlement_now_percent": round(100 * total_ha / circle_ha, 1),
        "peak_half_year": peak,
        "note": "Each pixel (10 m) is labelled with the half-year in which settlement was first detected. "
        "Pixels labelled 2016-07 are treated as settlement that already existed when the Tracker begins "
        "(an interpretation, not new construction in 2016-07). Individual half-years can jump because of "
        "satellite image dates, so look at the overall trend rather than a single half-year. "
        "The Tracker is 10 m; WSF Evolution (1985-2015) is ~30 m, so do not add the two series together "
        "or compare their absolute levels directly.",
        "data_range": "2016-07 to 2026-01",
        "resolution_m": 10,
        "source": "World Settlement Footprint Tracker, DLR",
        "source_url": "https://geoservice.dlr.de/web/datasets/wsf_tracker",
    }


def _run_error(exc: Exception) -> str:
    if isinstance(exc, InputError):
        return json.dumps({"error": str(exc)})
    logger.exception("WSF request failed")
    return json.dumps({"error": f"Could not read WSF data: {exc}. Try again or use a smaller radius."})


# ---------------------------------------------------------------------------
# Tools
# ---------------------------------------------------------------------------


@mcp.tool()
async def get_settlement_share(
    latitude: float,
    longitude: float,
    radius_m: float = 1000,
) -> str:
    """Measure how much of a circular area is human settlement today, from DLR's World Settlement Footprint 2019.

    Use this for questions like "how built-up is the area around this
    station?", "is this site urban or rural?", or "compare settlement density
    of town A and town B" (call once per place). Settlement means any
    building-related surface detected at 10 m resolution in 2019 imagery.
    If you only have a place name, geocode it first to get coordinates.

    For how settlement grew over time (1985-2015), use get_settlement_growth
    instead. Not suitable for building height or land use type.

    Args:
        latitude: Latitude of the circle centre in decimal degrees (WGS84).
        longitude: Longitude of the circle centre in decimal degrees (WGS84).
        radius_m: Circle radius in metres, from 50 to 5000. Defaults to 1000.

    Returns:
        JSON with settlement_percent, settlement_area_ha, total_area_ha, a short
        interpretation (e.g. "densely settled (urban core)"), data_year and source.
        On failure, {"error": "..."} with the reason.
    """
    try:
        _validate(latitude, longitude, radius_m)
        result = await asyncio.to_thread(_settlement_share, latitude, longitude, radius_m)
    except Exception as exc:
        return _run_error(exc)
    return json.dumps(result)


@mcp.tool()
async def get_settlement_growth(
    latitude: float,
    longitude: float,
    radius_m: float = 1000,
) -> str:
    """Show how settlement grew within a circular area from 1985 to 2015, from DLR's WSF Evolution.

    Use this for questions like "how much did this area urbanise since 1985?",
    "when did this suburb grow fastest?", or "compare the growth of town A and
    town B" (call once per place). If you only have a place name, geocode it
    first to get coordinates. For the current (2019) extent, combine with
    get_settlement_share.

    Args:
        latitude: Latitude of the circle centre in decimal degrees (WGS84).
        longitude: Longitude of the circle centre in decimal degrees (WGS84).
        radius_m: Circle radius in metres, from 50 to 5000. Defaults to 1000.

    Returns:
        JSON with a timeline of settlement_percent and settlement_area_ha for
        1985, 1990, 1995, 2000, 2005, 2010 and 2015, the total change
        1985-2015 (percentage points, new hectares, growth factor) and the
        fastest-growing five-year period. On failure, {"error": "..."}.
    """
    try:
        _validate(latitude, longitude, radius_m)
        result = await asyncio.to_thread(_settlement_growth, latitude, longitude, radius_m)
    except Exception as exc:
        return _run_error(exc)
    return json.dumps(result)


@mcp.tool()
async def assess_land_take(
    latitude: float,
    longitude: float,
    radius_m: float = 2000,
) -> str:
    """Assess land take and growth pattern around a point (1986-2015) as planning-policy indicators, from DLR's WSF Evolution.

    Use this for planning and policy questions such as "is land take around
    this town slowing down?", "did this area grow by infill or by sprawl?",
    or "has development here followed the inner-development-first principle?".
    It reports new settlement per period (hectares and hectares per year),
    whether the rate is slowing or accelerating, and the share of growth that
    was infill, edge expansion, or outlying (greenfield), with German and EU
    policy context. If you only have a place name, geocode it first.

    These are indicators from ~30 m satellite data to inform a discussion.
    Do not present them as a legal assessment of a plan, permit or plot.

    Args:
        latitude: Latitude of the circle centre in decimal degrees (WGS84).
        longitude: Longitude of the circle centre in decimal degrees (WGS84).
        radius_m: Circle radius in metres, from 50 to 5000. Defaults to 2000
            (municipal or district scale works best).

    Returns:
        JSON with land_take_by_period (new_ha, ha_per_year, infill_percent for
        1986-1995, 1996-2005, 2006-2015), land_take_trend, growth_pattern
        percentages, dominant_growth_pattern, definitions, policy_context and
        source. On failure, {"error": "..."}.
    """
    try:
        _validate(latitude, longitude, radius_m)
        result = await asyncio.to_thread(_land_take, latitude, longitude, radius_m)
    except Exception as exc:
        return _run_error(exc)
    return json.dumps(result)


@mcp.tool()
async def get_settlement_tracker(
    latitude: float,
    longitude: float,
    radius_m: float = 1000,
) -> str:
    """Show new settlement per half-year from 2017 to 2026 within a circular area, from DLR's WSF Tracker.

    Use this for recent change: "how much has this area been built up since
    2017?", "when did construction peak here?", "is development still going
    on?". For the long history 1985-2015 use get_settlement_growth; for the
    2019 extent use get_settlement_share. The Tracker (10 m) and Evolution
    (~30 m) differ in resolution, so do not add or directly compare them.
    If you only have a place name, geocode it first.

    Args:
        latitude: Latitude of the circle centre in decimal degrees (WGS84).
        longitude: Longitude of the circle centre in decimal degrees (WGS84).
        radius_m: Circle radius in metres, from 50 to 5000. Defaults to 1000.

    Returns:
        JSON with settlement_already_present_at_start_ha (existing when the
        Tracker begins), new_settlement_by_half_year (hectares first detected
        in each half-year 2017-01 to 2026-01), the total new hectares,
        settlement_now_ha and percent, the peak half-year, and a note.
        On failure, {"error": "..."}.
    """
    try:
        _validate(latitude, longitude, radius_m)
        result = await asyncio.to_thread(_settlement_tracker, latitude, longitude, radius_m)
    except Exception as exc:
        return _run_error(exc)
    return json.dumps(result)


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="World Settlement Footprint MCP Server")
    parser.add_argument("--transport", choices=["stdio", "streamable-http"], default="streamable-http")
    parser.add_argument("--port", type=int, default=8000)
    args = parser.parse_args()

    mcp.settings.port = args.port

    if args.transport == "stdio":
        mcp.run(transport="stdio")
    else:
        mcp.run(transport="streamable-http")
