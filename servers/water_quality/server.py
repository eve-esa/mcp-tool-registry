"""
Water Quality — MCP Server
==========================
Satellite water-quality indicators (suspended sediment / turbidity and
chlorophyll-a / algal blooms) for any lake, river or coast, from Sentinel-2 L2A
on Microsoft Planetary Computer. Everything is computed server-side by the
Planetary Computer data API, so no imagery is downloaded and no account is needed.

Indices (water pixels only, Sentinel-2 scene classification SCL == 6):
    NDTI = (B04 - B03) / (B04 + B03)   turbidity / suspended sediment (Lacaux et al. 2007)
    NDCI = (B05 - B04) / (B05 + B04)   chlorophyll-a (Mishra & Mishra 2012)

Tools:
    get_water_quality — water quality near a place for one day (vs. the same weeks in earlier years) or
                        for a period such as a flood (before vs. after, with recovery), plus the official
                        bathing-water classification nearby (Europe) and station measurements (USA)

Layout:
    server.py      the tool, input checks and the two reports (this file)
    sentinel2.py   Planetary Computer calls, choice of clear images
    indicators.py  levels, baseline comparison, recovery and findings (no network)
    bathing.py     official bathing-water classification: EEA, and the Environment Agency in Great Britain
    usgs.py        daily values of USGS monitoring stations in the USA
    common.py      helpers shared by these modules

Environment:
    USGS_API_KEY   optional, gives a higher USGS rate limit; the tool works without it

Usage:
    python server.py                       # streamable HTTP on :8000/mcp
    python server.py --transport stdio     # stdio transport

Requirements:
    pip install -r requirements.txt
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import sys
from datetime import date as Date
from datetime import datetime, timedelta
from pathlib import Path

import bathing
import httpx
import indicators
import sentinel2
import usgs
from common import short_error
from dotenv import load_dotenv
from fastmcp import FastMCP

load_dotenv(Path(__file__).resolve().parent / ".env", override=False)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s — %(message)s",
    stream=sys.stderr,
)
logging.getLogger("httpx").setLevel(logging.WARNING)  # one INFO line per request, dozens per call
logger = logging.getLogger("water-quality-mcp")

TIMEOUT = 90
MAX_SIDE_DEG = 0.2  # ~20 km; keeps one statistics request at a few seconds
SOURCES = [
    "Sentinel-2 L2A, Copernicus / ESA, via Microsoft Planetary Computer",
    "NDTI turbidity index: Lacaux et al. (2007), Remote Sensing of Environment 106(1)",
    "NDCI and chlorophyll-a fit: Mishra & Mishra (2012), Remote Sensing of Environment 117",
    "WHO (2003) Guidelines for safe recreational water environments, Vol. 1, ch. 8 (cyanobacteria)",
]
CAVEATS = [
    "Satellite indices do not measure bacteria (E. coli, enterococci), chemical pollutants, "
    "or toxins in fish. Check official bathing-water results and local advisories.",
    "NDTI and NDCI are relative indicators. The chlorophyll-a value is an approximate "
    "empirical estimate, not a lab measurement, and NDCI also responds to sediment. The estimate was "
    "fitted on MERIS satellite bands and has not been calibrated for Sentinel-2.",
    "The reflectance is corrected for land, not for water, so very clear or dark water is less certain.",
    "Only open-water pixels are used. Rivers narrower than about 60 m, and shallow or "
    "very muddy water, may be missed or mixed with land. A dense algal scum may be classified as "
    "vegetation and left out, so no bloom signal does not prove that there is no bloom.",
    "Sentinel-2 cannot see through clouds, so the nearest clear image may be days away from the requested date.",
]
PERIOD_CAVEAT = (
    "The baseline of a period comes from the weeks before it. A difference that appears weeks after the period can "
    "be the season rather than the event."
)
DAY_LIMITS = {"window_days": (0, 60), "baseline_days": (10, 365), "after_days": (1, 365)}
RELATIVE_DAYS = {"yesterday": -1, "today": 0, "tomorrow": 1}

mcp = FastMCP("Water Quality")

READ_ONLY = {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": True}


# ---------------------------------------------------------------------------
# Input checks
# ---------------------------------------------------------------------------


def _error(message: str, **details) -> str:
    """Log a failure and return it as {"error": message} JSON, with any partial results."""
    logger.warning("Tool error: %s", message)
    return json.dumps({"error": message, **details})


def _parse_date(value: str, name: str) -> Date:
    """A YYYY-MM-DD date, or 'today', 'yesterday' or 'tomorrow' (server clock, UTC)."""
    text = value.strip().casefold()
    if text in RELATIVE_DAYS:
        return Date.today() + timedelta(days=RELATIVE_DAYS[text])
    try:
        return datetime.fromisoformat(value.strip()).date()
    except ValueError:
        raise ValueError(
            f"{name}: could not read the date {value!r}. Use YYYY-MM-DD, 'today', 'yesterday' or 'tomorrow'."
        ) from None


def _check_days(**values: int) -> None:
    for name, value in values.items():
        low, high = DAY_LIMITS[name]
        if not low <= value <= high:
            raise ValueError(f"{name} must be between {low} and {high}, got {value}.")


def _future_note(requested: Date, today: Date) -> str | None:
    if requested <= today:
        return None
    days = (requested - today).days
    return (
        f"The requested date {requested} is {days} day{'s' if days != 1 else ''} after today ({today}). "
        "Satellites cannot forecast: this is the most recent data up to today, not a prediction."
    )


def _area_of_interest(
    latitude: float | None, longitude: float | None, radius_km: float, bbox: str | None
) -> tuple[list[float], dict]:
    """Return ([west, south, east, north], GeoJSON Feature) for a point+radius or a bbox."""
    if bbox:
        try:
            west, south, east, north = (float(v) for v in bbox.split(","))
        except ValueError as exc:
            raise ValueError(f"bbox must be 'west,south,east,north', got {bbox!r}") from exc
    else:
        if latitude is None or longitude is None:
            raise ValueError("Give latitude and longitude, or a bbox 'west,south,east,north'.")
        if not (-90 <= latitude <= 90 and -180 <= longitude <= 180):
            raise ValueError(f"latitude must be -90 to 90 and longitude -180 to 180, got {latitude}, {longitude}.")
        if radius_km <= 0:
            raise ValueError("radius_km must be positive.")
        dlat = radius_km / 111.32
        dlon = radius_km / (111.32 * max(math.cos(math.radians(latitude)), 0.01))
        west, south, east, north = longitude - dlon, latitude - dlat, longitude + dlon, latitude + dlat

    if not (-180 <= west < east <= 180 and -90 <= south < north <= 90):
        raise ValueError(f"Invalid area: west={west}, south={south}, east={east}, north={north}.")
    if east - west > MAX_SIDE_DEG or north - south > MAX_SIDE_DEG:
        raise ValueError(
            f"Area is too large ({east - west:.2f}° x {north - south:.2f}°). Keep each side under "
            f"{MAX_SIDE_DEG}° (about 20 km): use a smaller radius_km or a box around the stretch of water."
        )
    ring = [[west, south], [east, south], [east, north], [west, north], [west, south]]
    feature = {"type": "Feature", "properties": {}, "geometry": {"type": "Polygon", "coordinates": [ring]}}
    return [west, south, east, north], feature


# ---------------------------------------------------------------------------
# Reports
# ---------------------------------------------------------------------------


def _not_read(errors: list[str]) -> dict:
    """The images the service did not deliver, as a result field; empty when there are none."""
    return {"images_not_read": {"count": len(errors), "reasons": sorted(set(errors))}} if errors else {}


def _not_read_findings(errors: list[str]) -> list[str]:
    if not errors:
        return []
    return [
        f"{len(errors)} satellite images could not be read ({', '.join(sorted(set(errors)))}), so a better image or a "
        "fuller baseline may exist. Try again later."
    ]


def _no_image(message: str, hint: str, errors: list[str], **details) -> str:
    """No usable image: say whether the images were unusable or the service did not deliver them."""
    if errors:
        reasons = ", ".join(sorted(set(errors)))
        message = (
            f"Planetary Computer did not deliver {len(errors)} of the images ({reasons}), and none of the others was "
            "usable. This says nothing about clouds or the water."
        )
        hint = "Try again later."
    return _error(f"{message} {hint}", **details, **_not_read(errors))


async def _attempt(work) -> tuple:
    """(result, None) or (None, exception), so that a failure in one source does not discard the others."""
    try:
        return await work, None
    except Exception as exc:
        return None, exc


def _satellite_failed(exc: Exception, **details) -> str:
    """The satellite part failed: a short error, with what the other sources returned."""
    if isinstance(exc, httpx.HTTPError):
        return _error(f"Planetary Computer request failed: {short_error(exc)}. Try again later.", **details)
    logger.error("Satellite analysis failed", exc_info=exc)
    return _error(f"The water-quality analysis failed: {short_error(exc)}", **details)


def _ground_data(official: dict, field: dict | None) -> dict:
    """Official classification and station measurements, as result fields."""
    return {"official_bathing_water": official, **({"field_measurements": field} if field else {})}


def _sources(official: dict, field: dict | None) -> list[str]:
    return [*SOURCES, official.get("source", bathing.EEA_SOURCE), *([usgs.USGS_SOURCE] if field else [])]


async def _snapshot_report(day: Date, area: list[float], feature: dict, window_days: int) -> str:
    """A single day: the clear image nearest `day`, against the same weeks in earlier years."""
    today = Date.today()
    anchor = min(day, today)  # a future date looks at the latest data up to today
    win_start, win_end = anchor - timedelta(days=window_days), min(anchor + timedelta(days=window_days), today)
    future = _future_note(day, today)

    center_lat, center_lon = (area[1] + area[3]) / 2, (area[0] + area[2]) / 2
    async with httpx.AsyncClient(timeout=TIMEOUT) as client:
        images = asyncio.gather(
            sentinel2.usable_scenes(client, feature, win_start, win_end, max_scenes=3, target=anchor),
            sentinel2.same_season_scenes(client, feature, anchor),
        )
        (satellite, failure), official, field = await asyncio.gather(
            _attempt(images),
            bathing.official_bathing(client, center_lat, center_lon, day.year),
            usgs.field_measurements(client, center_lat, center_lon, day),
        )

    location = {"bbox": [round(v, 5) for v in area], "start_date": day.isoformat(), "end_date": day.isoformat()}
    if future:
        location["date_note"] = future
    ground = _ground_data(official, field)
    if failure:
        return _satellite_failed(failure, location=location, **ground)
    (current, checked, errors), (history, history_errors) = satellite
    if not current:
        return _no_image(
            f"No clear Sentinel-2 image with at least {sentinel2.MIN_WATER_PIXELS} readable water pixels between "
            f"{win_start} and {win_end} ({checked} dates checked). An image is skipped when cloud covers "
            "the area or when the water is too dark to read (common with the low winter sun).",
            "Try a larger window_days, a larger radius_km, or coordinates closer to open water.",
            errors,
            location=location,
            **ground,
        )

    errors = [*errors, *history_errors]
    history = sentinel2.full_view(history, history)
    scene = sentinel2.full_view(current, history)[0]
    described = indicators.describe(scene)
    described["days_from_requested"] = (Date.fromisoformat(scene["date"]) - day).days
    baseline = indicators.baseline(history, f"same weeks in the {sentinel2.BASELINE_YEARS} years before")
    change = indicators.change(scene, baseline)
    summary, reason = indicators.summarise(described, change)
    findings = [
        *indicators.findings(described, change),
        *_not_read_findings(errors),
        *bathing.bathing_findings(official),
        *usgs.field_findings(field),
    ]
    return json.dumps(
        {
            "indicators": summary,
            "indicators_reason": reason,
            "mode": "single_day",
            **({"date_note": future} if future else {}),
            "location": location,
            "observation": described,
            "baseline": baseline,
            "change": change,
            **ground,
            **_not_read(errors),
            "indicators_basis": indicators.INDICATORS_BASIS,
            "findings": [future, *findings] if future else findings,
            "caveats": CAVEATS,
            "sources": _sources(official, field),
        }
    )


async def _period_images(
    client: httpx.AsyncClient, feature: dict, start: Date, end: Date, after_end: Date, baseline_days: int
) -> tuple:
    """Clear images before and after a period: history, its description, after, dates checked, and errors of each."""
    base_end = start - timedelta(days=1)
    (history, _, history_errors), (after, checked, errors) = await asyncio.gather(
        sentinel2.usable_scenes(
            client,
            feature,
            base_end - timedelta(days=baseline_days),
            base_end,
            max_scenes=6,
            target=base_end,
            max_checked=18,
        ),
        sentinel2.usable_scenes(client, feature, end, after_end, max_scenes=12, max_checked=24),
    )
    basis = f"the clear images nearest before the event (up to 6, at most {baseline_days} days before)"
    if len(history) < sentinel2.MIN_BASELINE_SCENES:
        earlier, earlier_errors = await sentinel2.same_season_scenes(client, feature, start)
        history = [*earlier, *reversed(history)]
        history_errors = [*history_errors, *earlier_errors]
        basis += f", plus the same weeks in the {sentinel2.BASELINE_YEARS} years before (too few clear images)"
    return history, basis, after, checked, history_errors, errors


async def _period_report(
    start: Date, end: Date, area: list[float], feature: dict, baseline_days: int, after_days: int
) -> str:
    """A period: the baseline before `start` against the clear images after `end`, with recovery."""
    today = Date.today()
    if start > today:
        return _error(
            f"The period starts on {start}, after today ({today}): there is nothing to compare yet. "
            "For current conditions give a single day (start_date only)."
        )
    after_end = min(end + timedelta(days=after_days), today)
    center_lat, center_lon = (area[1] + area[3]) / 2, (area[0] + area[2]) / 2
    async with httpx.AsyncClient(timeout=TIMEOUT) as client:
        (satellite, failure), official, field = await asyncio.gather(
            _attempt(_period_images(client, feature, start, end, after_end, baseline_days)),
            bathing.official_bathing(client, center_lat, center_lon, start.year),
            usgs.field_measurements(client, center_lat, center_lon, end),  # the event itself, not the weeks after it
        )

    location = {"bbox": [round(v, 5) for v in area], "start_date": start.isoformat(), "end_date": end.isoformat()}
    ground = _ground_data(official, field)
    if failure:
        return _satellite_failed(failure, location=location, **ground)
    history, basis, after, checked, history_errors, errors = satellite
    history = sentinel2.full_view(history, history)
    after = sentinel2.full_view(after, history)
    baseline = indicators.baseline(history, basis)
    if not after:
        return _no_image(
            f"No clear Sentinel-2 image with open water between {end} and {after_end} ({checked} dates checked).",
            "Try a larger after_days or radius_km.",
            errors,
            location=location,
            baseline=baseline,
            **ground,
        )

    errors = [*errors, *history_errors]
    changes = [indicators.change(scene, baseline) for scene in after]
    rows = [indicators.row(scene, change, end) for scene, change in zip(after, changes, strict=True)]
    first = indicators.describe(after[0])
    first["days_after_period"] = rows[0]["days_after_period"]
    first["change"] = changes[0]
    recovery = indicators.recovery(rows)
    summary, reason = indicators.summarise(first, first["change"])
    return json.dumps(
        {
            "indicators": summary,
            "indicators_reason": reason,
            "mode": "period",
            "recovery": recovery,
            "location": location,
            "baseline": baseline,
            "first_clear_after_period": first,
            "after_period": rows,
            **ground,
            **_not_read(errors),
            "indicators_basis": indicators.INDICATORS_BASIS,
            "findings": [
                *indicators.findings(first, first["change"]),
                recovery["note"],
                *_not_read_findings(errors),
                *bathing.bathing_findings(official),
                *usgs.field_findings(field),
            ],
            "caveats": [*CAVEATS, PERIOD_CAVEAT],
            "sources": _sources(official, field),
        }
    )


# ---------------------------------------------------------------------------
# Tool
# ---------------------------------------------------------------------------


@mcp.tool(title="Satellite Water Quality", annotations=READ_ONLY)
async def get_water_quality(
    start_date: str,
    end_date: str | None = None,
    latitude: float | None = None,
    longitude: float | None = None,
    radius_km: float = 2.0,
    bbox: str | None = None,
    baseline_days: int = 90,
    window_days: int = 10,
    after_days: int = 90,
) -> str:
    """
    How the water of a lake, river, reservoir or coast looked from space: algae (chlorophyll-a) and turbidity
    (sediment) from Sentinel-2, for one day or for a period such as a flood.

    Use it for questions like "was there an algal bloom in Lake Trasimeno last August?", "is the river muddy
    after the rain?" or "how long did the flood keep the Po muddy?". The values are satellite estimates, not
    measurements. They do NOT say whether bathing or drinking is safe: satellites cannot see bacteria, so do not
    turn the result into swimming advice. For bathing safety point to `official_bathing_water` (the official
    grade of sites within 5 km, Europe only: a record per season, not a measurement on the day) and to local
    advisories. In the USA `field_measurements` has the newest USGS station values up to the last day asked about.

    Get the coordinates of the water body itself with a geocoding tool first. ALL water inside the box is
    measured: use a radius_km that just fits a small lake, and check that water_area_ha fits its size.

    A single day (no end_date) gives the clear image nearest that day in `observation`, compared with the same
    weeks in the 3 years before in `baseline` and `change`. A period compares clear images before start_date with
    those after end_date: `recovery` (turbidity only), `first_clear_after_period` and one `after_period` row per
    image.

    Returns JSON. `indicators` is 'normal', 'elevated' or 'strongly elevated', from fixed rules: report it as it
    is. For a period it describes the first clear image after it. `change` is null when fewer than 3 baseline
    images exist. `images_not_read` means the image service failed for some images. Pass on `findings` and the
    `caveats` that matter. A failure returns "error" with a hint on what to change.

    Args:
        start_date: First day, YYYY-MM-DD, or "today", "yesterday" or "tomorrow". Work out other relative dates
            yourself. A future single day returns the latest data with a date_note: satellites cannot forecast.
        end_date: Last day of a period, same formats. Omit for a single day.
        latitude: Latitude of a point on or next to the water (WGS84).
        longitude: Longitude of a point on or next to the water (WGS84).
        radius_km: Half-size of the square box around the point, in km (default 2). Up to 5 for a narrow river,
            so that the box contains enough water.
        bbox: Optional 'west,south,east,north' instead of latitude/longitude, each side under 0.2 degrees. Do not
            pass a geocoder's box of a town: it is mostly land.
        baseline_days: Period only: days before start_date searched for the baseline, 10-365 (default 90).
        window_days: Single day only: days before and after the day searched for a clear image, 0-60 (default 10).
        after_days: Period only: days after end_date searched for clear images, 1-365 (default 90, up to 12
            images).
    """
    try:
        start = _parse_date(start_date, "start_date")
        end = _parse_date(end_date, "end_date") if end_date else start
        if end < start:
            raise ValueError("end_date must not be before start_date.")
        _check_days(baseline_days=baseline_days, window_days=window_days, after_days=after_days)
        area, feature = _area_of_interest(latitude, longitude, radius_km, bbox)
    except ValueError as exc:
        return _error(str(exc))

    try:
        if end == start:
            return await _snapshot_report(start, area, feature, window_days)
        return await _period_report(start, end, area, feature, baseline_days, after_days)
    except Exception as exc:
        logger.exception("get_water_quality failed")
        return _error(f"The water-quality analysis failed: {short_error(exc)}")


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="Water Quality MCP Server")
    parser.add_argument(
        "--transport",
        choices=["stdio", "streamable-http"],
        default="streamable-http",
        help="Transport type (default: streamable-http)",
    )
    parser.add_argument("--port", type=int, default=8000, help="Port for HTTP transport")
    args = parser.parse_args()

    if args.transport == "stdio":
        mcp.run(transport="stdio")
    else:
        # port=8000 is the AgentCore contract. --port still overrides it.
        mcp.run(
            transport="streamable-http",
            host="0.0.0.0",
            port=args.port,
            path="/mcp",
            stateless_http=True,
        )
