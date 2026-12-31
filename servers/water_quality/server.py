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
    get_water_quality — water quality near a place for one day (vs. the preceding months) or for a
                        period such as a flood (before vs. after, with recovery), plus the official
                        EU bathing-water classification of nearby sites (EEA)

Usage:
    python server.py                                          # streamable-http transport (default)
    python server.py --transport stdio                        # stdio transport
    python server.py --transport streamable-http --port 8000  # explicit HTTP

Requirements:
    pip install "mcp[cli]==1.27.0" httpx
"""

from __future__ import annotations

import asyncio
import json
import math
import os
import re
from datetime import date as Date
from datetime import datetime, timedelta
from statistics import median

import httpx
from mcp.server.fastmcp import FastMCP

PC_STAC_SEARCH_URL = "https://planetarycomputer.microsoft.com/api/stac/v1/search"
PC_STATISTICS_URL = "https://planetarycomputer.microsoft.com/api/data/v1/item/statistics"
COLLECTION = "sentinel-2-l2a"

# Index values lie in [-1, 1]. Shifting them by +2 and multiplying by the water
# mask puts water pixels in [1, 3] and everything else at 0. The data API ignores
# `nodata` for expressions and has no where(), so a histogram limited to [1, 3]
# is how we get statistics over water pixels only.
SHIFT = 2.0
HIST_BINS = 400
HIST_RANGE = "1,3"

MAX_SIDE_DEG = 0.2  # ~20 km; keeps one statistics request at a few seconds
MIN_WATER_PIXELS = 100  # 1 ha of open water at 10 m
MAX_LOCAL_CLOUD = 0.2  # cloud + cloud shadow fraction inside the area
PIXEL_HA = 0.01  # one 10 m pixel
SCENE_CLOUD_PREFILTER = 80  # tile-wide eo:cloud_cover, before the local check
# Dark water: over very dark water the (land-tuned) L2A correction leaves values around zero, and a ratio
# of two such bands is noise. A water pixel counts as readable when B03, B04 and B05 are all above
# MIN_REFLECTANCE (raw value 20, or 1020 with the +1000 offset). The limit only accepts or rejects a whole
# image: removing single pixels shifts the median of the ones that stay.
# 0.002 is our own choice, not a published value. On 67 clear images of 10 European lakes (summer and winter
# 2025/26) it rejected 26 dark ones, 17 of which gave a "moderate" or "high" level without the limit.
# 0.005 also rejected clear summer images (Ohrid, Maggiore).
MIN_REFLECTANCE = 0.002
MIN_READABLE_SHARE = 0.5
# ESA: L2A reflectance with a sun zenith angle above 70 degrees "should not be used for quantitative/scientific
# analysis" (Sentinel-2 L2A Data Quality Report, June 2022, section 5.4). That is a sun lower than 20 degrees.
MIN_SUN_ELEVATION = 20.0
# Cloud, shadow or haze over the water can pass a cloud limit measured over the whole box. An image that shows
# less than this share of the usual water area is used only when there is no better one.
MIN_WATER_SHARE = 0.5

# Baseline of a single day: the same weeks in earlier years, so that a normal summer is compared with summers.
BASELINE_YEARS = 3
SEASON_DAYS = 15  # days before and after the same date in each earlier year
SCENES_PER_YEAR = 2
MIN_BASELINE_SCENES = 3  # with fewer images there is no baseline: one or two do not show the normal spread
# "higher" and "lower": the step from the baseline median must be larger than 0.05 and than 1.5 times the normal
# spread of the baseline images. Both numbers are our own choice. On 54 normal images of 4 lakes this gave 9 false
# "higher" (19 with the 0.05 step alone), and it still saw all 6 muddy images after the Po flood of May 2023.
INDEX_STEP = 0.05
SPREAD_FACTOR = 1.5

# WHO (2003) Guidelines for safe recreational water environments, Vol. 1, ch. 8:
# chlorophyll-a with cyanobacteria dominance, 10 µg/L = relatively low and
# 50 µg/L = moderate probability of adverse health effects.
WHO_CHL_LOW = 10.0
WHO_CHL_MODERATE = 50.0
# The chlorophyll-a curve (Mishra & Mishra 2012) was fitted on turbid, productive water. It already
# gives 14 µg/L at NDCI 0 and ~25 µg/L at NDCI 0.1, so below a clear bloom level it cannot say
# "low" or "moderate" against the WHO steps. It is used only from NDCI 0.1 up; below that the
# tool reports the NDCI class and no µg/L number.
NDCI_DETECTION = 0.1
NDCI_NO_BLOOM_SIGNAL = "no clear bloom signal"

# Official EU bathing-water classification (Bathing Water Directive 2006/7/EC), from the EEA.
# The map service finds designated sites near a point (classifications to 2022); the SQL API
# has the classification per season up to the latest reported one.
EEA_SITES_URL = (
    "https://water.discomap.eea.europa.eu/arcgis/rest/services/BathingWater/BathingWater_Dyna_WM/MapServer/0/query"
)
EEA_SQL_URL = "https://discodata.eea.europa.eu/sql"
BATHING_SEARCH_KM = 5.0
BATHING_MAX_SITES = 3
EEA_TIMEOUT_S = 30
EEA_SOURCE = "EEA bathing water quality, EU Bathing Water Directive 2006/7/EC (discomap.eea.europa.eu, WISE_BWD)"

# Official classification of bathing waters in Great Britain, from the Environment Agency (Defra Data
# Services, Open Government Licence v3). It is a linked-data API with no radius search: sites are
# selected with a latitude/longitude box (min-/max-samplingPoint.lat/long) and the distance is computed here.
UK_BWQ_URL = "https://environment.data.gov.uk/doc/bathing-water.json"
UK_TIMEOUT_S = 30
UK_PAGE_SIZE = 50
UK_USER_AGENT = "eve-water-quality-mcp/0.1 (satellite water quality screening)"
UK_SOURCE = (
    "Environment Agency bathing water quality, England (Defra Data Services, environment.data.gov.uk/bwq, "
    "Open Government Licence v3)"
)
# Rough box around Great Britain: inside it the UK service is asked, because the EEA no longer covers the UK.
UK_BOX = (49.8, 55.9, -8.7, 1.9)  # south, north, west, east
UK_BASIS = (
    "Official annual classification of designated bathing waters (Excellent > Good > Sufficient > Poor), "
    "assessed by the Environment Agency from E. coli and intestinal enterococci measured at the site over "
    "four seasons. It is the site's track record, not a measurement on the visit day. The pollution-risk "
    "forecast is the Environment Agency's own daily short-term prediction, valid until the time given."
)
# Measured water data in the USA from the USGS Water Data OGC API (daily values at monitoring stations).
# The USA has no official bathing classification, so this is reported separately as field measurements.
# The key is optional (higher rate limit) and is read from the environment, never stored in the code.
USGS_DAILY_URL = "https://api.waterdata.usgs.gov/ogcapi/v1/collections/daily/items"
USGS_TIMEOUT_S = 25
USGS_RADIUS_KM = 25.0
USGS_LOOKBACK_DAYS = 60
USGS_MAX_STATIONS = 3
USGS_LIMIT = 10000  # rows per page; the rows are not sorted by date, so every page must be read
USGS_USER_AGENT = "eve-water-quality-mcp/0.1 (satellite water quality screening)"
USGS_SOURCE = "USGS Water Data APIs, daily values (api.waterdata.usgs.gov/ogcapi, public domain)"
# USGS parameter code -> name; daily statistic preference: mean (00003), median (00008), then any.
USGS_PARAMETERS = {
    "00010": "water_temperature",
    "00300": "dissolved_oxygen",
    "00400": "ph",
    "63680": "turbidity",
    "32316": "chlorophyll_a",
}
USGS_STATISTIC_ORDER = ("00003", "00008")
# south, north, west, east: lower 48, Alaska, Hawaii, Puerto Rico
USGS_BOXES = (
    (24.4, 49.6, -125.0, -66.9),
    (54.0, 71.5, -170.0, -130.0),
    (18.5, 22.5, -161.0, -154.5),
    (17.8, 18.6, -67.4, -65.2),
)
USGS_BASIS = (
    "Daily values measured by USGS sensors and samplers at monitoring stations (often on rivers, not at the "
    "swimming spot). Provisional values may change. These are measurements of the water, not a bathing-water "
    "classification: the USA has no equivalent official grade, and bacteria are not included."
)
BATHING_BASIS = (
    "Official classification of designated bathing sites per season (Excellent > Good > Sufficient > Poor), "
    "assessed by the national authority from measured E. coli and intestinal enterococci over four seasons. "
    "It is the site's track record, not a measurement on the visit day."
)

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
    "very muddy water, may be missed or mixed with land.",
    "Sentinel-2 cannot see through clouds, so the nearest clear image may be days away from the requested date.",
]

mcp = FastMCP("Water Quality", host="0.0.0.0", port=8000, stateless_http=True)


# ---------------------------------------------------------------------------
# Pure helpers
# ---------------------------------------------------------------------------


WEEKDAYS = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]
NUMBER_WORDS = {
    "a": 1, "an": 1, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5,
    "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10, "eleven": 11, "twelve": 12,
}  # fmt: skip
WRITTEN_DATE_FORMATS = ["%Y-%m-%d", "%d %B %Y", "%d %b %Y", "%B %d %Y", "%b %d %Y", "%d.%m.%Y"]
WRITTEN_DAY_FORMATS = ["%d %B", "%d %b", "%B %d", "%b %d"]


def _resolve_date(expression: str, today: Date) -> dict:
    """The date meant by 'today', 'tomorrow', '3 days ago', 'last Saturday', 'this weekend', '29th Sept 2026'...

    Returns {"date": Date, "interpretation": str} plus "end_date" for a weekend and "alternative"
    when the words fit two dates. Raises ValueError for anything it does not understand.
    """
    text = " ".join(expression.casefold().replace(",", " ").split())
    text = re.sub(r"^(on|the) ", "", text)
    if text in ("", "today", "now", "tonight", "this morning", "this afternoon", "this evening"):
        return {"date": today, "interpretation": "today"}
    if text in ("day after tomorrow", "the day after tomorrow"):
        return {"date": today + timedelta(days=2), "interpretation": "the day after tomorrow"}
    if text in ("day before yesterday", "the day before yesterday"):
        return {"date": today - timedelta(days=2), "interpretation": "the day before yesterday"}
    if text.startswith("tomorrow"):
        return {"date": today + timedelta(days=1), "interpretation": "tomorrow"}
    if text.startswith("yesterday"):
        return {"date": today - timedelta(days=1), "interpretation": "yesterday"}

    number = r"(\d+|" + "|".join(NUMBER_WORDS) + r")"
    match = re.fullmatch(number + r" (day|days|week|weeks) ago", text) or re.fullmatch(
        r"in " + number + r" (day|days|week|weeks)", text
    )
    if not match:
        match = re.fullmatch(number + r" (day|days|week|weeks) from now", text)
    if match:
        count = int(match.group(1)) if match.group(1).isdigit() else NUMBER_WORDS[match.group(1)]
        days = count * (7 if match.group(2).startswith("week") else 1)
        sign = -1 if text.endswith("ago") else 1
        return {"date": today + timedelta(days=sign * days), "interpretation": text}

    this_saturday = today + timedelta(days=5 - today.weekday())  # Saturday of the current Monday-Sunday week
    if text in ("weekend", "this weekend"):
        return {"date": this_saturday, "end_date": this_saturday + timedelta(days=1), "interpretation": "this weekend"}
    if text == "last weekend":
        sat = this_saturday - timedelta(days=7)
        return {"date": sat, "end_date": sat + timedelta(days=1), "interpretation": "last weekend"}
    if text == "next weekend":
        sat = this_saturday if today.weekday() < 5 else this_saturday + timedelta(days=7)
        return {
            "date": sat,
            "end_date": sat + timedelta(days=1),
            "interpretation": "the next weekend that has not started",
            "alternative": (sat + timedelta(days=7)).isoformat(),
        }

    match = re.fullmatch(r"(last|next|this)? ?(" + "|".join(WEEKDAYS) + r")", text)
    if match:
        which, target = match.group(1), WEEKDAYS.index(match.group(2))
        back = (today.weekday() - target) % 7  # 0 when the weekday is today
        ahead = (target - today.weekday()) % 7
        if which == "last":
            day = today - timedelta(days=back or 7)
            return {"date": day, "interpretation": f"the most recent {match.group(2)} before today"}
        if which == "next":
            day = today + timedelta(days=ahead or 7)
            return {
                "date": day,
                "interpretation": f"the next {match.group(2)} after today",
                "alternative": (day + timedelta(days=7)).isoformat(),
            }
        if which == "this":
            day = today + timedelta(days=target - today.weekday())
            return {"date": day, "interpretation": f"{match.group(2)} of this week (Monday to Sunday)"}
        day = today - timedelta(days=back)
        return {
            "date": day,
            "interpretation": f"the most recent {match.group(2)}, for a visit in the past",
            "alternative": (today + timedelta(days=ahead or 7)).isoformat(),
        }

    written = re.sub(r"(\d+)(st|nd|rd|th)\b", r"\1", text)
    written = re.sub(r"\b(in|of)\b", " ", written)
    written = re.sub(r"\bsept\b", "sep", written)
    written = " ".join(written.split())
    for fmt in WRITTEN_DATE_FORMATS:
        try:
            return {"date": datetime.strptime(written, fmt).date(), "interpretation": "written date"}
        except ValueError:
            pass
    for fmt in WRITTEN_DAY_FORMATS:
        try:
            parsed = datetime.strptime(f"{written} {today.year}", f"{fmt} %Y").date()
        except ValueError:
            continue
        result = {"date": parsed, "interpretation": "day and month, current year"}
        if parsed > today:
            result["alternative"] = parsed.replace(year=today.year - 1).isoformat()
        return result

    raise ValueError(
        f"Could not read the date {expression!r}. Use YYYY-MM-DD, or words such as 'today', 'yesterday', "
        "'tomorrow', '3 days ago', 'in 2 days', 'last Saturday', 'this weekend' or '29 September 2026'."
    )


def _parse_date(value: str, name: str) -> Date:
    """A YYYY-MM-DD date, or a relative one such as 'today', 'yesterday' or 'tomorrow' (server clock, UTC)."""
    try:
        return Date.fromisoformat(value.strip()[:10])
    except ValueError:
        pass
    try:
        return _resolve_date(value, Date.today())["date"]
    except ValueError as exc:
        raise ValueError(f"{name}: {exc}") from exc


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


def _has_offset(properties: dict) -> bool:
    """Scenes from processing baseline 04.00 (Jan 2022) on have +1000 added to every band."""
    try:
        return float(properties.get("s2:processing_baseline", "0")) >= 4.0
    except ValueError:
        return True


def _expression(offset: bool) -> str:
    """Five bands: shifted NDTI and NDCI on water, water mask, readable-water mask, cloud mask.

    Water is SCL 6. Readable water also has B03, B04 and B05 above MIN_REFLECTANCE; _scene() uses its share
    to reject an image that is too dark.
    """
    o = "-2000" if offset else ""
    floor = round(MIN_REFLECTANCE * 10000) + (1000 if offset else 0)
    water = "(SCL==6)"
    ndti = f"((B04-B03)/(B04+B03{o})+{SHIFT:g})*{water}"
    ndci = f"((B05-B04)/(B05+B04{o})+{SHIFT:g})*{water}"
    readable = f"((SCL==6)&(B03>{floor})&(B04>{floor})&(B05>{floor}))"
    cloud = "(SCL==3)|(SCL==8)|(SCL==9)|(SCL==10)"
    return ";".join([ndti, ndci, water, readable, cloud])


def _hist_summary(counts: list[float], edges: list[float]) -> dict | None:
    """Mean, p10, median and p90 of an index from its shifted histogram."""
    n = sum(counts)
    if n <= 0:
        return None
    mids = [(edges[i] + edges[i + 1]) / 2 - SHIFT for i in range(len(counts))]
    mean = sum(m * c for m, c in zip(mids, counts, strict=True)) / n

    def percentile(p: float) -> float:
        acc = 0.0
        for m, c in zip(mids, counts, strict=True):
            acc += c
            if acc >= p * n:
                return m
        return mids[-1]

    return {
        "mean": round(mean, 3),
        "p10": round(percentile(0.10), 3),
        "median": round(percentile(0.50), 3),
        "p90": round(percentile(0.90), 3),
    }


def _chl_from_ndci(ndci: float) -> float | None:
    """Approximate chlorophyll-a (µg/L) from NDCI, Mishra & Mishra (2012) fit.

    The fit was calibrated on turbid, productive waters where clear water was never sampled.
    It already gives 14 µg/L at NDCI 0, above the WHO 10 µg/L step, so below NDCI_DETECTION
    (0.1, ~25 µg/L) it returns None rather than a number that could be read against WHO.
    """
    if ndci < NDCI_DETECTION:
        return None
    ndci = min(ndci, 0.6)
    return round(14.039 + 86.115 * ndci + 194.325 * ndci**2, 1)


def _algae_level(ndci: float) -> str:
    """WHO 2003 steps on the chlorophyll-a estimate, used only at a clear bloom level (NDCI >= 0.1).

    Below that there is no µg/L number, so the level is "low" meaning "no clear bloom signal in
    NDCI". It is an NDCI class, not a WHO "relatively low" statement.
    """
    chl = _chl_from_ndci(ndci)
    if chl is None:
        return "low"
    if chl >= WHO_CHL_MODERATE:
        return "high"
    if chl >= WHO_CHL_LOW:
        return "moderate"
    return "low"


def _who_guidance(chl: float | None) -> str | None:
    """WHO 2003 wording for a chlorophyll-a estimate; None when there is no estimate."""
    if chl is None:
        return None
    if chl >= WHO_CHL_MODERATE:
        return "moderate probability of adverse health effects (WHO 2003, 50 µg/L, if cyanobacteria dominate)"
    if chl >= WHO_CHL_LOW:
        return "relatively low probability of adverse health effects (WHO 2003, 10 µg/L, if cyanobacteria dominate)"
    return "below the WHO 10 µg/L step"


def _turbidity_level(ndti: float) -> str:
    # Heuristic bands: clear water is usually well below -0.15, sediment-laden water near or above 0.
    if ndti >= 0.0:
        return "high"
    if ndti >= -0.15:
        return "moderate"
    return "low"


# ---------------------------------------------------------------------------
# Planetary Computer calls
# ---------------------------------------------------------------------------


async def _search(client: httpx.AsyncClient, feature: dict, start: Date, end: Date) -> list[dict]:
    body = {
        "collections": [COLLECTION],
        "intersects": feature["geometry"],
        "datetime": f"{start.isoformat()}T00:00:00Z/{end.isoformat()}T23:59:59Z",
        "query": {"eo:cloud_cover": {"lt": SCENE_CLOUD_PREFILTER}},
        "limit": 200,
        "fields": {
            "include": [
                "id",
                "properties.datetime",
                "properties.eo:cloud_cover",
                "properties.s2:processing_baseline",
                "properties.s2:mean_solar_zenith",
            ]
        },
    }
    resp = await client.post(PC_STAC_SEARCH_URL, json=body)
    resp.raise_for_status()
    return resp.json().get("features", [])


async def _item_statistics(client: httpx.AsyncClient, item: dict, feature: dict) -> dict | None:
    params = {
        "collection": COLLECTION,
        "item": item["id"],
        "expression": _expression(_has_offset(item["properties"])),
        "asset_as_band": "true",
        "histogram_bins": str(HIST_BINS),
        "histogram_range": HIST_RANGE,
    }
    for attempt in range(2):
        resp = await client.post(PC_STATISTICS_URL, params=params, json=feature)
        if resp.status_code < 500:
            break
        await asyncio.sleep(1 + attempt)
    if resp.status_code != 200:
        return None
    bands = list(resp.json().get("properties", {}).get("statistics", {}).values())
    if len(bands) != 5:
        return None
    ndti, ndci, water, readable, cloud = bands
    if not water["valid_pixels"]:  # the tile has no data in this box: every mean is null
        return None
    return {
        "ndti_hist": tuple(ndti["histogram"]),
        "ndci_hist": tuple(ndci["histogram"]),
        "pixels": water["valid_pixels"],
        "water_fraction": water["mean"],
        "readable_fraction": readable["mean"],
        "cloud_fraction": cloud["mean"],
    }


async def _scene(client: httpx.AsyncClient, day: str, items: list[dict], feature: dict) -> dict | None:
    """Statistics for one acquisition date, from the tile that covers most of the area.

    Neighbouring tiles overlap, so adding them up would count the same pixels twice.
    The area is at most 0.2 degrees, which one 110 km tile almost always covers.
    """
    results = await asyncio.gather(*(_item_statistics(client, i, feature) for i in items))
    candidates = [(r, i) for r, i in zip(results, items, strict=True) if r]
    if not candidates:
        return None
    best, item = max(candidates, key=lambda c: (c[0]["pixels"], -c[0]["cloud_fraction"]))
    water_pixels = round(best["pixels"] * best["water_fraction"])
    readable_share = best["readable_fraction"] / best["water_fraction"] if best["water_fraction"] else 0.0
    zenith = item["properties"].get("s2:mean_solar_zenith")  # missing on a few items
    sun = None if zenith is None else round(90 - zenith, 1)
    scene = {
        "date": day,
        "items": [item["id"]],
        "water_pixels": water_pixels,
        "water_area_ha": round(water_pixels * PIXEL_HA, 1),
        "water_fraction": round(best["water_fraction"], 3),
        "cloud_fraction_local": round(best["cloud_fraction"], 3),
        "ndti": _hist_summary(*best["ndti_hist"]),
        "ndci": _hist_summary(*best["ndci_hist"]),
        "water_readable_share": round(readable_share, 3),
        "sun_elevation_deg": sun,
    }
    scene["usable"] = (
        water_pixels >= MIN_WATER_PIXELS
        and scene["ndti"] is not None
        and scene["ndci"] is not None
        and scene["cloud_fraction_local"] <= MAX_LOCAL_CLOUD
        and readable_share >= MIN_READABLE_SHARE
        and (sun is None or sun >= MIN_SUN_ELEVATION)
    )
    return scene


def _group_by_day(items: list[dict]) -> dict[str, list[dict]]:
    """Group items by acquisition date, keeping only the latest reprocessing of each tile.

    Item ids look like S2B_MSIL2A_20240728T095549_R122_T32TQQ_20240728T114034:
    the fifth field is the tile and the last one the processing time.
    """
    latest: dict[tuple[str, str], dict] = {}
    for item in items:
        parts = item["id"].split("_")
        key = (item["properties"]["datetime"][:10], parts[4] if len(parts) == 6 else item["id"])
        if key not in latest or item["id"] > latest[key]["id"]:
            latest[key] = item
    groups: dict[str, list[dict]] = {}
    for (day, _), item in sorted(latest.items()):
        groups.setdefault(day, []).append(item)
    return groups


async def _usable_scenes(
    client: httpx.AsyncClient,
    feature: dict,
    start: Date,
    end: Date,
    max_scenes: int,
    target: Date | None = None,
    max_checked: int = 9,
) -> tuple[list[dict], int]:
    """Clear scenes with enough water in [start, end], nearest to `target` (or earliest) first."""
    groups = _group_by_day(await _search(client, feature, start, end))
    if target is not None:
        order = sorted(groups, key=lambda d: (abs((Date.fromisoformat(d) - target).days), d))
    else:
        order = sorted(groups)
    usable: list[dict] = []
    checked = 0
    for i in range(0, min(len(order), max_checked), 3):
        batch = order[i : i + 3]
        scenes = await asyncio.gather(*(_scene(client, d, groups[d], feature) for d in batch))
        checked += len(batch)
        usable += [s for s in scenes if s and s["usable"]]
        if len(usable) >= max_scenes:
            break
    if target is not None:
        usable.sort(key=lambda s: abs((Date.fromisoformat(s["date"]) - target).days))
    else:
        usable.sort(key=lambda s: s["date"])
    return usable[:max_scenes], checked


async def _same_season_scenes(client: httpx.AsyncClient, feature: dict, day: Date) -> list[dict]:
    """Clear scenes from the same weeks as `day` in the BASELINE_YEARS years before it, oldest first."""
    middles = [day - timedelta(days=round(365.25 * years)) for years in range(BASELINE_YEARS, 0, -1)]
    span = timedelta(days=SEASON_DAYS)
    found = await asyncio.gather(
        *(_usable_scenes(client, feature, m - span, m + span, SCENES_PER_YEAR, target=m) for m in middles)
    )
    return sorted((scene for scenes, _ in found for scene in scenes), key=lambda s: s["date"])


def _full_view(scenes: list[dict], reference: list[dict]) -> list[dict]:
    """The scenes that show the usual water area; the input unchanged when none does (a real low water level).

    The cloud limit is measured over the whole box, land included, so a cloud on the water itself can pass it.
    The water then loses area compared with the `reference` scenes, whatever hides it. Each scene gets
    `water_share_of_usual`.
    """
    areas = sorted(s["water_area_ha"] for s in reference)
    if len(areas) < MIN_BASELINE_SCENES:
        return scenes
    usual = areas[len(areas) // 2]
    for scene in scenes:
        scene["water_share_of_usual"] = round(scene["water_area_ha"] / usual, 2)
    return [s for s in scenes if s["water_share_of_usual"] >= MIN_WATER_SHARE] or scenes


# ---------------------------------------------------------------------------
# Official bathing-water classification (EEA)
# ---------------------------------------------------------------------------

_SAFE_ID = re.compile(r"^[A-Za-z0-9_.-]+$")


def _short_error(exc: Exception) -> str:
    """The reason in a few words: httpx puts the whole request address into its message."""
    if isinstance(exc, httpx.HTTPStatusError):
        return f"HTTP {exc.response.status_code}"
    if isinstance(exc, (TimeoutError, httpx.TimeoutException)):
        return "no answer in time"
    return (str(exc).splitlines() or [""])[0][:120] or type(exc).__name__


def _haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 6371.0 * 2 * math.asin(math.sqrt(a))


def _quality_label(value: str | None) -> str | None:
    """'1 - Excellent' (SQL API) or 'Excellent' (map service) -> 'Excellent'."""
    if not value:
        return None
    return value.split(" - ", 1)[-1].strip()


async def _eea_sites(client: httpx.AsyncClient, lat: float, lon: float) -> list[dict]:
    """Designated bathing sites within BATHING_SEARCH_KM, nearest first.

    The map layer also holds a copy of every site with countryCode 'EU', all stacked on one
    placeholder point near Ljubljana (46.265 N, 14.473 E); those copies are excluded.
    """
    params = {
        "where": "countryCode <> 'EU'",
        "geometry": f"{lon},{lat}",
        "geometryType": "esriGeometryPoint",
        "inSR": "4326",
        "distance": str(int(BATHING_SEARCH_KM * 1000)),
        "units": "esriSRUnit_Meter",
        "outFields": "bathingWaterIdentifier,bathingWaterName,countryCode,bwWaterCategory,latitude,longitude,"
        "qualityStatus,qualityStatus_alias,bwProfileLink",
        "returnGeometry": "false",
        "f": "json",
    }
    resp = await client.get(EEA_SITES_URL, params=params)
    resp.raise_for_status()
    data = resp.json()
    if "error" in data:
        raise RuntimeError(data["error"].get("message", "map service error"))
    sites: list[dict] = []
    seen: set[str] = set()
    for feature in data.get("features", []):
        a = feature.get("attributes", {})
        if a.get("latitude") is None or a.get("longitude") is None or not a.get("bathingWaterIdentifier"):
            continue
        if a.get("countryCode") == "EU" or a["bathingWaterIdentifier"] in seen:
            continue
        seen.add(a["bathingWaterIdentifier"])
        sites.append(
            {
                "id": a["bathingWaterIdentifier"],
                "name": a.get("bathingWaterName"),
                "country": a.get("countryCode"),
                "water_type": a.get("bwWaterCategory"),
                "distance_km": round(_haversine_km(lat, lon, a["latitude"], a["longitude"]), 2),
                "map_quality": _quality_label(a.get("qualityStatus")),
                "map_season": int(a["qualityStatus_alias"])
                if str(a.get("qualityStatus_alias", "")).isdigit()
                else None,
                "profile_link": a.get("bwProfileLink"),
            }
        )
    sites.sort(key=lambda site: site["distance_km"])
    return sites[:BATHING_MAX_SITES]


async def _eea_seasons(client: httpx.AsyncClient, ids: list[str], since: int) -> dict[str, dict[int, str]]:
    """Classification per season and site from the EEA SQL API, from `since` onwards."""
    ids = [i for i in ids if _SAFE_ID.match(i)]
    if not ids:
        return {}
    id_list = ",".join(f"'{i}'" for i in ids)
    query = (
        "SELECT bathingWaterIdentifier, season, quality FROM [WISE_BWD].[latest].[assessment_BathingWaterStatus] "
        f"WHERE bathingWaterIdentifier IN ({id_list}) AND season >= {int(since)}"
    )
    resp = await client.get(EEA_SQL_URL, params={"query": query})
    resp.raise_for_status()
    seasons: dict[str, dict[int, str]] = {}
    for row in resp.json().get("results", []):
        label = _quality_label(row.get("quality"))
        if label and row.get("season") is not None:
            seasons.setdefault(row["bathingWaterIdentifier"], {})[int(row["season"])] = label
    return seasons


def _site_entry(site: dict, seasons: dict[int, str]) -> dict:
    if not seasons and site["map_quality"] and site["map_season"]:
        seasons = {site["map_season"]: site["map_quality"]}
    latest = max(seasons) if seasons else None
    return {
        "name": site["name"],
        "id": site["id"],
        "country": site["country"],
        "water_type": site["water_type"],
        "distance_km": site["distance_km"],
        "latest_classification": seasons[latest] if latest else None,
        "latest_season": latest,
        "classification_by_season": {str(year): seasons[year] for year in sorted(seasons)},
        "profile_link": site["profile_link"],
    }


def _in_great_britain(lat: float, lon: float) -> bool:
    south, north, west, east = UK_BOX
    return south <= lat <= north and west <= lon <= east


def _ld(value):
    """Value of a linked-data node: {'_value': 'x'} -> 'x', plain values unchanged, else None."""
    if isinstance(value, dict):
        return value.get("_value")
    return value if isinstance(value, (str, int, float, bool)) else None


async def _uk_get(client: httpx.AsyncClient, params: dict) -> dict:
    """GET on the Environment Agency API; one retry after a pause when it answers 429 (rate limit)."""
    for attempt in (0, 1):
        resp = await client.get(UK_BWQ_URL, params=params, headers={"User-Agent": UK_USER_AGENT})
        if resp.status_code == 429 and attempt == 0:
            await asyncio.sleep(3)
            continue
        resp.raise_for_status()
        return resp.json()
    raise RuntimeError("unreachable")


def _uk_site(item: dict, lat: float, lon: float) -> dict | None:
    point = item.get("samplingPoint") or {}
    s_lat, s_lon = point.get("lat"), point.get("long")
    ident = item.get("eubwidNotation")
    if not isinstance(s_lat, (int, float)) or not isinstance(s_lon, (int, float)) or not ident:
        return None
    compliance = item.get("latestComplianceAssessment") or {}
    label = _ld((compliance.get("complianceClassification") or {}).get("name"))
    year = re.search(r"/year/(\d{4})", str(compliance.get("_about", "")))
    types = " ".join(item["type"]) if isinstance(item.get("type"), list) else str(item.get("type", ""))
    risk = item.get("latestRiskPrediction") or {}
    risk_level = _ld((risk.get("riskLevel") or {}).get("name"))
    return {
        "id": ident,
        "name": _ld(item.get("name")),
        "country": _ld((item.get("country") or {}).get("name")),
        "water_type": "Coastal"
        if "CoastalBathingWater" in types
        else "Inland"
        if "InlandBathingWater" in types
        else None,
        "distance_km": round(_haversine_km(lat, lon, s_lat, s_lon), 2),
        "classification": label,
        "season": int(year.group(1)) if year else None,
        "forecast": {
            "pollution_risk": risk_level,
            "valid_until": _ld(risk.get("expiresAt")),
            "heavy_rain_affects_quality": item.get("waterQualityImpactedByHeavyRain"),
        }
        if risk_level
        else None,
        "profile_link": f"https://environment.data.gov.uk/bwq/profiles/profile.html?site={ident}",
    }


async def _uk_sites(client: httpx.AsyncClient, lat: float, lon: float) -> list[dict]:
    """Designated bathing waters within BATHING_SEARCH_KM, nearest first (box query, then exact distance)."""
    dlat = BATHING_SEARCH_KM / 111.0
    dlon = BATHING_SEARCH_KM / (111.0 * max(math.cos(math.radians(lat)), 0.2))
    data = await _uk_get(
        client,
        {
            "min-samplingPoint.lat": f"{lat - dlat:.5f}",
            "max-samplingPoint.lat": f"{lat + dlat:.5f}",
            "min-samplingPoint.long": f"{lon - dlon:.5f}",
            "max-samplingPoint.long": f"{lon + dlon:.5f}",
            "_pageSize": UK_PAGE_SIZE,
        },
    )
    items = (data.get("result") or {}).get("items") or []
    sites = [s for s in (_uk_site(i, lat, lon) for i in items if isinstance(i, dict)) if s]
    sites = [s for s in sites if s["distance_km"] <= BATHING_SEARCH_KM]
    sites.sort(key=lambda s: s["distance_km"])
    return sites[:BATHING_MAX_SITES]


async def _official_bathing_uk(client: httpx.AsyncClient, lat: float, lon: float) -> dict:
    """Nearest designated bathing waters in Great Britain from the Environment Agency. Never raises."""
    try:
        sites = await asyncio.wait_for(_uk_sites(client, lat, lon), UK_TIMEOUT_S)
    except Exception as exc:
        return {
            "error": f"Environment Agency bathing-water sites could not be retrieved: {_short_error(exc)}",
            "source": UK_SOURCE,
        }
    if not sites:
        return {
            "sites": [],
            "search_radius_km": BATHING_SEARCH_KM,
            "note": f"No Environment Agency bathing water within {BATHING_SEARCH_KM:g} km, so there is no official "
            "classification for this spot. The service covers England (and Wales); Scotland and Northern Ireland "
            "are not included. This is not a sign of good or bad quality.",
            "source": UK_SOURCE,
        }
    entries = []
    for s in sites:
        entry = {
            "name": s["name"],
            "id": s["id"],
            "country": s["country"],
            "water_type": s["water_type"],
            "distance_km": s["distance_km"],
            "latest_classification": s["classification"],
            "latest_season": s["season"],
            "classification_by_season": {str(s["season"]): s["classification"]}
            if s["season"] and s["classification"]
            else {},
            "profile_link": s["profile_link"],
        }
        if s["forecast"]:
            entry["pollution_risk_forecast"] = s["forecast"]
        entries.append(entry)
    return {"basis": UK_BASIS, "search_radius_km": BATHING_SEARCH_KM, "sites": entries, "source": UK_SOURCE}


async def _official_bathing(client: httpx.AsyncClient, lat: float, lon: float, visit_year: int) -> dict:
    """Nearest designated bathing sites and their classification: Environment Agency in Great Britain,
    EEA elsewhere in Europe. Never raises."""
    if _in_great_britain(lat, lon):
        return await _official_bathing_uk(client, lat, lon)
    try:
        sites = await asyncio.wait_for(_eea_sites(client, lat, lon), EEA_TIMEOUT_S)
    except Exception as exc:
        return {"error": f"EEA bathing-water sites could not be retrieved: {_short_error(exc)}", "source": EEA_SOURCE}
    if not sites:
        return {
            "sites": [],
            "search_radius_km": BATHING_SEARCH_KM,
            "note": f"No EU-designated bathing water within {BATHING_SEARCH_KM:g} km, so there is no official "
            "classification for this spot. The EEA covers EU countries and a few others (not the UK since 2020, "
            "nor the USA). This is not a sign of good or bad quality.",
            "source": EEA_SOURCE,
        }
    note = None
    try:
        since = min(visit_year, Date.today().year - 2) - 2
        seasons = await asyncio.wait_for(_eea_seasons(client, [s["id"] for s in sites], since), EEA_TIMEOUT_S)
    except Exception:
        seasons = {}
        note = "Recent seasons were unavailable; classifications are from the EEA map service."
    result = {
        "basis": BATHING_BASIS,
        "search_radius_km": BATHING_SEARCH_KM,
        "sites": [_site_entry(site, seasons.get(site["id"], {})) for site in sites],
        "source": EEA_SOURCE,
    }
    if note:
        result["note"] = note
    return result


def _bathing_findings(official: dict) -> list[str]:
    if "error" in official:
        return ["Official bathing-water data could not be retrieved this time."]
    if not official.get("sites"):
        return [official["note"]]
    nearest = official["sites"][0]
    if not nearest["latest_classification"]:
        return [
            f"The nearest official bathing site, {nearest['name']} ({nearest['distance_km']} km), has no classification yet."
        ]
    uk = official.get("source") == UK_SOURCE
    notes = [
        f"Official {'Environment Agency' if uk else 'EU'} bathing-water classification of the nearest site, "
        f"{nearest['name']} ({nearest['distance_km']} km away, {str(nearest['water_type']).lower()}): "
        f"{nearest['latest_classification']} in {nearest['latest_season']}, based on measured E. coli and enterococci."
    ]
    forecast = nearest.get("pollution_risk_forecast")
    if forecast and forecast.get("pollution_risk"):
        valid = f", valid until {forecast['valid_until']}" if forecast.get("valid_until") else ""
        notes.append(
            f"The Environment Agency's short-term pollution-risk forecast for {nearest['name']} is "
            f"'{forecast['pollution_risk']}'{valid}. This is a prediction, not a measurement."
        )
    poor = [site["name"] for site in official["sites"] if site["latest_classification"] == "Poor"]
    if poor:
        notes.append(
            f"Classified Poor: {', '.join(poor)}. Poor means the site failed the EU minimum standard, and "
            "authorities must take measures such as advising against bathing."
        )
    return notes


def _in_usgs_area(lat: float, lon: float) -> bool:
    return any(s <= lat <= n and w <= lon <= e for s, n, w, e in USGS_BOXES)


async def _usgs_get(client: httpx.AsyncClient, url: str, params: dict | None) -> dict:
    """GET on the USGS API; one retry after a pause on 429. The optional key goes in a header."""
    headers = {"User-Agent": USGS_USER_AGENT}
    key = os.environ.get("USGS_API_KEY")
    if key:
        headers["X-Api-Key"] = key
    for attempt in (0, 1):
        resp = await client.get(url, params=params, headers=headers)
        if resp.status_code == 429 and attempt == 0:
            await asyncio.sleep(3)
            continue
        resp.raise_for_status()
        return resp.json()
    raise RuntimeError("unreachable")


async def _usgs_rows(client: httpx.AsyncClient, params: dict) -> list[dict]:
    """All rows of a USGS query, following the "next" links. A failed page fails the query: no partial result."""
    rows: list[dict] = []
    url: str | None = USGS_DAILY_URL
    query: dict | None = params
    while url:
        data = await _usgs_get(client, url, query)
        rows.extend(data.get("features") or [])
        url = next((link.get("href") for link in data.get("links") or [] if link.get("rel") == "next"), None)
        if url and not url.startswith(f"{USGS_DAILY_URL}?"):
            raise ValueError("unexpected next-page link")  # the key must only go to the USGS API
        query = None  # the next link already carries the query
    return rows


def _usgs_pick(features: list[dict], lat: float, lon: float) -> dict[str, dict]:
    """Per station, the latest value of each parameter (preferred statistic first), within the radius."""
    stations: dict[str, dict] = {}
    for feat in features:
        if not isinstance(feat, dict):
            continue
        props, geom = feat.get("properties") or {}, feat.get("geometry") or {}
        coords = geom.get("coordinates")
        name = USGS_PARAMETERS.get(str(props.get("parameter_code")))
        station = props.get("monitoring_location_id")
        if not name or not station or not isinstance(coords, list) or len(coords) < 2:
            continue
        try:
            value = float(props["value"])
            day = str(props["time"])[:10]
            Date.fromisoformat(day)
            dist = _haversine_km(lat, lon, float(coords[1]), float(coords[0]))
        except (KeyError, TypeError, ValueError):
            continue
        if dist > USGS_RADIUS_KM:
            continue
        stat = str(props.get("statistic_id"))
        rank = USGS_STATISTIC_ORDER.index(stat) if stat in USGS_STATISTIC_ORDER else len(USGS_STATISTIC_ORDER)
        entry = stations.setdefault(station, {"station": station, "distance_km": round(dist, 2), "measurements": {}})
        current = entry["measurements"].get(name)
        if current is None or (rank, -Date.fromisoformat(day).toordinal()) < (
            current["_rank"],
            -Date.fromisoformat(current["date"]).toordinal(),
        ):
            entry["measurements"][name] = {
                "value": value,
                "unit": str(props.get("unit_of_measure") or "").lstrip("_"),
                "date": day,
                "statistic_code": stat,
                "approval_status": props.get("approval_status"),
                "_rank": rank,
            }
    return stations


async def _field_measurements(client: httpx.AsyncClient, lat: float, lon: float, day: Date) -> dict | None:
    """Latest USGS daily water measurements near a point in the USA. None outside the USA. Never raises."""
    if not _in_usgs_area(lat, lon):
        return None
    end = min(day, Date.today())
    start = end - timedelta(days=USGS_LOOKBACK_DAYS)
    dlat = USGS_RADIUS_KM / 111.0
    dlon = USGS_RADIUS_KM / (111.0 * max(math.cos(math.radians(lat)), 0.2))
    bbox = f"{lon - dlon:.5f},{lat - dlat:.5f},{lon + dlon:.5f},{lat + dlat:.5f}"

    async def one(code: str) -> list[dict]:
        return await _usgs_rows(
            client,
            {
                "f": "json",
                "limit": USGS_LIMIT,
                "bbox": bbox,
                "datetime": f"{start.isoformat()}/{end.isoformat()}",
                "parameter_code": code,
            },
        )

    try:
        results = await asyncio.wait_for(asyncio.gather(*(one(c) for c in USGS_PARAMETERS)), USGS_TIMEOUT_S)
    except Exception as exc:
        return {"error": f"USGS measurements could not be retrieved: {_short_error(exc)}", "source": USGS_SOURCE}
    stations = _usgs_pick([f for feats in results for f in feats], lat, lon)
    ordered = sorted(stations.values(), key=lambda s: (-len(s["measurements"]), s["distance_km"]))
    ordered = sorted(ordered[: USGS_MAX_STATIONS * 2], key=lambda s: s["distance_km"])[:USGS_MAX_STATIONS]
    for s in ordered:
        s["profile_link"] = f"https://waterdata.usgs.gov/monitoring-location/{s['station']}/"
        for m in s["measurements"].values():
            m.pop("_rank", None)
    base = {
        "basis": USGS_BASIS,
        "search_radius_km": USGS_RADIUS_KM,
        "window": {"from": start.isoformat(), "to": end.isoformat()},
        "source": USGS_SOURCE,
    }
    if not ordered:
        return {
            **base,
            "stations": [],
            "note": f"No USGS station within {USGS_RADIUS_KM:g} km reported temperature, oxygen, pH, turbidity or "
            f"chlorophyll between {start} and {end}. This is not a sign of good or bad quality.",
        }
    return {**base, "stations": ordered}


def _field_findings(field: dict | None) -> list[str]:
    if not field or "error" in field:
        return ["USGS field measurements could not be retrieved this time."] if field else []
    if not field.get("stations"):
        return [field["note"]]
    s = field["stations"][0]
    end = Date.fromisoformat(field["window"]["to"])

    def age(day: str) -> str:
        days = (end - Date.fromisoformat(day)).days
        return day + (", the reference day" if days == 0 else f", {days} day{'s' if days != 1 else ''} before")

    parts = [
        f"{name.replace('_', ' ')} {m['value']:g} {m['unit']} ({age(m['date'])}, {str(m['approval_status']).lower()})"
        for name, m in s["measurements"].items()
    ]
    return [
        f"USGS station {s['station']} ({s['distance_km']} km away) measured: {'; '.join(parts)}. "
        "Station data describe the water at the station, not necessarily at the swimming spot."
    ]


# ---------------------------------------------------------------------------
# Output shaping
# ---------------------------------------------------------------------------


def _describe(scene: dict) -> dict:
    ndti, ndci = scene["ndti"], scene["ndci"]
    chl_median, chl_p90 = _chl_from_ndci(ndci["median"]), _chl_from_ndci(ndci["p90"])
    return {
        "date": scene["date"],
        "water_area_ha": scene["water_area_ha"],
        "cloud_fraction_local": scene["cloud_fraction_local"],
        "water_share_of_usual": scene.get("water_share_of_usual"),
        "water_readable_share": scene.get("water_readable_share"),
        "sun_elevation_deg": scene.get("sun_elevation_deg"),
        "turbidity": {
            "ndti_median": ndti["median"],
            "ndti_p90": ndti["p90"],
            "level": _turbidity_level(ndti["median"]),
            "level_basis": "heuristic NDTI bands: <-0.15 low, -0.15..0 moderate, >=0 high",
        },
        "algae": {
            "ndci_median": ndci["median"],
            "ndci_p90": ndci["p90"],
            "chl_a_ug_per_l_median_est": chl_median,
            "chl_a_ug_per_l_p90_est": chl_p90,
            "level": _algae_level(ndci["median"]),
            "hotspot_level": _algae_level(ndci["p90"]),
            "who_guidance": _who_guidance(chl_median),
            "level_basis": (
                f"NDCI < {NDCI_DETECTION}: '{NDCI_NO_BLOOM_SIGNAL}' (level low), no µg/L value, because the "
                "chlorophyll-a curve already gives 14 µg/L at NDCI 0 and was fitted on turbid, productive water. "
                f"NDCI >= {NDCI_DETECTION}: chlorophyll-a estimate against the WHO 2003 recreational steps, "
                "10 µg/L = relatively low and 50 µg/L = moderate probability of adverse health effects "
                "(cyanobacteria dominant); tool levels: <50 moderate, >=50 high"
            ),
        },
        "sentinel2_items": scene["items"],
    }


def _baseline(scenes: list[dict], period: str) -> dict:
    """Median and spread of the baseline scenes, or only a note when there are too few to compare with."""
    found = {"period": period, "scenes": len(scenes), "dates": [s["date"] for s in scenes]}
    if len(scenes) < MIN_BASELINE_SCENES:
        return {**found, "note": f"Too few clear images for a baseline (at least {MIN_BASELINE_SCENES} needed)."}
    ndti, ndci = [s["ndti"]["median"] for s in scenes], [s["ndci"]["median"] for s in scenes]
    ndci_med = round(median(ndci), 3)
    return {
        **found,
        "ndti_median": round(median(ndti), 3),
        "ndti_spread": _spread(ndti),
        "ndci_median": ndci_med,
        "ndci_spread": _spread(ndci),
        "chl_a_ug_per_l_est": _chl_from_ndci(ndci_med),
    }


def _chl_delta(ndci_now: float, ndci_before: float) -> float | None:
    now, before = _chl_from_ndci(ndci_now), _chl_from_ndci(ndci_before)
    return None if now is None or before is None else round(now - before, 1)


def _spread(values: list[float]) -> float:
    """Robust standard deviation (from the median absolute deviation): one odd image does not widen it."""
    middle = median(values)
    return round(1.4826 * median(abs(v - middle) for v in values), 3)


def _versus(value: float, middle: float, spread: float) -> str:
    """'higher' or 'lower' only for a step that is large against the normal scatter of the baseline."""
    limit = max(INDEX_STEP, SPREAD_FACTOR * spread)
    if value - middle > limit:
        return "higher"
    if value - middle < -limit:
        return "lower"
    return "similar"


def _change(scene: dict, baseline: dict) -> dict | None:
    if "ndti_median" not in baseline:
        return None
    ndti, ndci = scene["ndti"]["median"], scene["ndci"]["median"]
    return {
        "ndti_delta": round(ndti - baseline["ndti_median"], 3),
        "ndci_delta": round(ndci - baseline["ndci_median"], 3),
        "chl_a_ug_per_l_delta_est": _chl_delta(ndci, baseline["ndci_median"]),
        "turbidity_vs_baseline": _versus(ndti, baseline["ndti_median"], baseline["ndti_spread"]),
        "algae_vs_baseline": _versus(ndci, baseline["ndci_median"], baseline["ndci_spread"]),
    }


INDICATORS_BASIS = (
    "Fixed rules on two optical indicators from one satellite image, turbidity (NDTI) and algae (NDCI). "
    "'strongly elevated' when the algae level or the turbidity level is high (median of the water pixels); "
    "'elevated' when either level is moderate; otherwise 'normal'. The 90th percentile (p90) and the change "
    "against the baseline are reported but do not change this summary: the top 10% of water pixels is often "
    "shore, boats or noise rather than a bloom, and a rise inside the low range is still clear water. This "
    "describes what the water looks like from space. It is not bathing advice: whether bathing is safe "
    "depends mostly on bacteria, which satellites cannot see (see official_bathing_water)."
)


def _indicators(described: dict, change: dict | None) -> tuple[str, str]:
    """One fixed-rule summary of the satellite indicators (see INDICATORS_BASIS), and why.

    The labels describe the indicators only. They are not a swimming verdict: two optical indices from
    one image cannot say whether bathing is safe, and the official EEA class is reported separately.
    """
    algae, turb = described["algae"], described["turbidity"]
    severe = [
        reason
        for reason, hit in [
            ("algae level high (likely algal bloom)", algae["level"] == "high"),
            ("turbidity level high (very muddy water)", turb["level"] == "high"),
        ]
        if hit
    ]
    if severe:
        return "strongly elevated", "; ".join(severe)
    caution = [
        reason
        for reason, hit in [
            ("algae level moderate", algae["level"] == "moderate"),
            ("turbidity level moderate", turb["level"] == "moderate"),
        ]
        if hit
    ]
    if caution:
        return "elevated", "; ".join(caution)
    risen = [k for k in ("algae", "turbidity") if (change or {}).get(f"{k}_vs_baseline") == "higher"]
    if risen:
        return "normal", f"algae and turbidity low, but {' and '.join(risen)} higher than the baseline"
    return "normal", "algae and turbidity low"


def _row(scene: dict, change: dict | None, period_end: Date) -> dict:
    """One compact line of the after-period series."""
    return {
        "date": scene["date"],
        "days_after_period": (Date.fromisoformat(scene["date"]) - period_end).days,
        "turbidity_level": _turbidity_level(scene["ndti"]["median"]),
        "ndti_median": scene["ndti"]["median"],
        "turbidity_vs_baseline": change["turbidity_vs_baseline"] if change else None,
        "algae_level": _algae_level(scene["ndci"]["median"]),
        "ndci_median": scene["ndci"]["median"],
        "algae_vs_baseline": change["algae_vs_baseline"] if change else None,
        "water_area_ha": scene["water_area_ha"],
    }


def _recovery(rows: list[dict]) -> dict:
    """When turbidity came back to the baseline after a period.

    Suspended sediment is the flood signal. Algae are left out because they often rise in
    summer on their own, so they would keep a recovered river looking "affected".
    """
    first = rows[0]
    if first["turbidity_vs_baseline"] is None:
        return {"status": "unknown", "note": "Too few clear images before the event to compare with."}
    if first["turbidity_vs_baseline"] != "higher":
        return {
            "status": "no_effect_seen",
            "note": f"Turbidity was not above the baseline on the first clear image after the event "
            f"({first['date']}, day {first['days_after_period']}).",
        }
    higher = [row["turbidity_vs_baseline"] == "higher" for row in rows]
    for i in range(1, len(rows)):
        # One image near the baseline can be chance, so the next clear image has to agree
        if higher[i] or higher[i + 1 : i + 2] == [True]:
            continue
        before = next(rows[k] for k in range(i - 1, -1, -1) if higher[k])
        row, confirmed = rows[i], i + 1 < len(rows)
        later = [r["date"] for r, h in zip(rows[i:], higher[i:], strict=True) if h]
        note = (
            f"Turbidity was above the baseline until at least {before['date']} (day {before['days_after_period']} "
            f"after the event) and back to it on {row['date']} (day {row['days_after_period']}), "
            + ("confirmed by the next clear image." if confirmed else "but no later clear image confirms it yet.")
            + " Clouds hide the days in between."
        )
        if later:
            note += f" It was above the baseline again on {', '.join(later)}."
        return {
            "status": "recovered" if confirmed else "possibly_recovered",
            "last_elevated_date": before["date"],
            "last_elevated_day": before["days_after_period"],
            "back_to_baseline_date": row["date"],
            "back_to_baseline_day": row["days_after_period"],
            "higher_again_dates": later,
            "note": note,
        }
    last = next(row for row, h in zip(reversed(rows), reversed(higher), strict=True) if h)
    return {
        "status": "not_recovered",
        "last_elevated_date": last["date"],
        "last_elevated_day": last["days_after_period"],
        "note": f"Turbidity was still above the baseline on {last['date']} (day {last['days_after_period']}), and no "
        "two clear images in a row were back to it. Use a larger after_days to look further.",
    }


def _findings(described: dict, change: dict | None) -> list[str]:
    notes = []
    algae, turb = described["algae"], described["turbidity"]
    muddy = turb["level"] == "high" or bool(change and change["turbidity_vs_baseline"] == "higher")
    if muddy and algae["level"] != "low":
        # NDCI also rises with suspended sediment, so a chlorophyll signal in muddy water is ambiguous.
        notes.append(
            f"Estimated chlorophyll-a is ~{algae['chl_a_ug_per_l_median_est']} µg/L, but the water is muddy and "
            "sediment also raises this index, so an algal bloom cannot be confirmed from this image."
        )
    elif algae["level"] == "high":
        notes.append(
            f"Chlorophyll-a is very high (~{algae['chl_a_ug_per_l_median_est']} µg/L): a likely algal bloom. "
            "If it is cyanobacteria (blue-green algae), WHO (2003) rates this level a moderate probability "
            "of adverse health effects for swimmers."
        )
    elif algae["level"] == "moderate":
        notes.append(
            f"Chlorophyll-a is elevated (~{algae['chl_a_ug_per_l_median_est']} µg/L, hotspots "
            f"~{algae['chl_a_ug_per_l_p90_est']} µg/L): algae are present. WHO (2003) advises avoiding "
            "visible scum or green, discoloured water."
        )
    elif algae["hotspot_level"] != "low":
        notes.append(
            f"Chlorophyll-a is low in most of the water. The highest 10% of water pixels reach "
            f"~{algae['chl_a_ug_per_l_p90_est']} µg/L; on its own this is often shore pixels or noise, not a bloom."
        )
    else:
        notes.append("No sign of an algal bloom in the open water.")
    if turb["level"] == "high":
        notes.append("The water carries a lot of suspended sediment (muddy water).")
    if change and change["turbidity_vs_baseline"] == "higher":
        notes.append(
            "Turbidity is higher than in the baseline images. This often follows heavy rain or floods, "
            "which also wash in runoff and sewer overflows."
        )
    if change and change["algae_vs_baseline"] == "higher" and not muddy:
        notes.append("The chlorophyll index is higher than in the baseline images: algae may be growing.")
    if (described["water_share_of_usual"] or 1) < MIN_WATER_SHARE:
        notes.append(
            f"Only {described['water_share_of_usual']:.0%} of the usual water area is visible in this image: cloud "
            "or shadow may hide the rest, or the water level is low."
        )
    return notes


# ---------------------------------------------------------------------------
# Tools
# ---------------------------------------------------------------------------


async def _snapshot_report(
    day: Date,
    area: list[float],
    feature: dict,
    window_days: int,
) -> str:
    """A single day: the clear image nearest `day`, against the same weeks in earlier years."""
    today = Date.today()
    anchor = min(day, today)  # a future date looks at the latest data up to today
    win_start, win_end = anchor - timedelta(days=window_days), min(anchor + timedelta(days=window_days), today)
    future = _future_note(day, today)

    center_lat, center_lon = (area[1] + area[3]) / 2, (area[0] + area[2]) / 2
    try:
        async with httpx.AsyncClient(timeout=90) as client:
            (current, checked), history, official, field = await asyncio.gather(
                _usable_scenes(client, feature, win_start, win_end, max_scenes=3, target=anchor),
                _same_season_scenes(client, feature, anchor),
                _official_bathing(client, center_lat, center_lon, day.year),
                _field_measurements(client, center_lat, center_lon, day),
            )
    except httpx.HTTPError as exc:
        return json.dumps({"error": f"Planetary Computer request failed: {exc}"})

    location = {"bbox": [round(v, 5) for v in area], "start_date": day.isoformat(), "end_date": day.isoformat()}
    if future:
        location["date_note"] = future
    if not current:
        return json.dumps(
            {
                "error": (
                    f"No clear Sentinel-2 image with at least {MIN_WATER_PIXELS} readable water pixels between "
                    f"{win_start} and {win_end} ({checked} dates checked). An image is skipped when cloud covers "
                    "the area or when the water is too dark to read (common with the low winter sun). Try a "
                    "larger window_days, a larger radius_km, or coordinates closer to open water."
                ),
                "location": location,
                "official_bathing_water": official,
                **({"field_measurements": field} if field else {}),
            }
        )

    history = _full_view(history, history)
    scene = _full_view(current, history)[0]
    described = _describe(scene)
    described["days_from_requested"] = (Date.fromisoformat(scene["date"]) - day).days
    baseline = _baseline(history, f"same weeks in the {BASELINE_YEARS} years before")
    change = _change(scene, baseline)
    summary, reason = _indicators(described, change)
    findings = [*_findings(described, change), *_bathing_findings(official), *_field_findings(field)]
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
            "official_bathing_water": official,
            **({"field_measurements": field} if field else {}),
            "indicators_basis": INDICATORS_BASIS,
            "findings": [future, *findings] if future else findings,
            "caveats": CAVEATS,
            "sources": [*SOURCES, official.get("source", EEA_SOURCE), *([USGS_SOURCE] if field else [])],
        }
    )


async def _period_report(
    start: Date,
    end: Date,
    area: list[float],
    feature: dict,
    baseline_days: int,
    after_days: int,
) -> str:
    """A period: the baseline before `start` against the clear images after `end`, with recovery."""
    today = Date.today()
    if start > today:
        return json.dumps(
            {
                "error": f"The period starts on {start}, after today ({today}): there is nothing to compare yet. "
                "For current conditions give a single day (start_date only)."
            }
        )
    base_end = start - timedelta(days=1)
    after_end = min(end + timedelta(days=after_days), today)
    center_lat, center_lon = (area[1] + area[3]) / 2, (area[0] + area[2]) / 2
    try:
        async with httpx.AsyncClient(timeout=90) as client:
            (history, _), (after, checked), official, field = await asyncio.gather(
                _usable_scenes(
                    client,
                    feature,
                    base_end - timedelta(days=baseline_days),
                    base_end,
                    max_scenes=6,
                    target=base_end,
                    max_checked=18,
                ),
                _usable_scenes(client, feature, end, after_end, max_scenes=12, max_checked=24),
                _official_bathing(client, center_lat, center_lon, start.year),
                _field_measurements(client, center_lat, center_lon, after_end),
            )
            basis = f"the {baseline_days} days before the event"
            if len(history) < MIN_BASELINE_SCENES:
                history = [*await _same_season_scenes(client, feature, start), *reversed(history)]
                basis += f", plus the same weeks in the {BASELINE_YEARS} years before (too few clear images)"
    except httpx.HTTPError as exc:
        return json.dumps({"error": f"Planetary Computer request failed: {exc}"})

    location = {"bbox": [round(v, 5) for v in area], "start_date": start.isoformat(), "end_date": end.isoformat()}
    history = _full_view(history, history)
    after = _full_view(after, history)
    baseline = _baseline(history, basis)
    if not after:
        return json.dumps(
            {
                "error": (
                    f"No clear Sentinel-2 image with open water between {end} and {after_end} "
                    f"({checked} dates checked). Try a larger after_days or radius_km."
                ),
                "location": location,
                "baseline": baseline,
                "official_bathing_water": official,
                **({"field_measurements": field} if field else {}),
            }
        )

    changes = [_change(scene, baseline) for scene in after]
    rows = [_row(scene, change, end) for scene, change in zip(after, changes, strict=True)]
    first = _describe(after[0])
    first["days_after_period"] = rows[0]["days_after_period"]
    first["change"] = changes[0]
    recovery = _recovery(rows)
    summary, reason = _indicators(first, first["change"])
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
            "official_bathing_water": official,
            **({"field_measurements": field} if field else {}),
            "indicators_basis": INDICATORS_BASIS,
            "findings": [
                *_findings(first, first["change"]),
                recovery["note"],
                *_bathing_findings(official),
                *_field_findings(field),
            ],
            "caveats": CAVEATS,
            "sources": [*SOURCES, official.get("source", EEA_SOURCE), *([USGS_SOURCE] if field else [])],
        }
    )


@mcp.tool()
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
    """Satellite water quality (algal bloom / chlorophyll-a and turbidity / sediment) of a lake,
    river, reservoir or coast near a place, for one day or for a period such as a flood.

    Use this when the user asks whether water was clean or safe at a place and time ("I swam in
    Lake Garda on 2024-08-10, was the water OK?", "was there an algal bloom where I fished?",
    "is the river muddy after the rain?") and for events ("did the flood make the river muddy?",
    "how long did it stay muddy?"). First get coordinates with a geocoding tool, then call this
    with the coordinates of the water body itself (not of a town near it). ALL water inside the box is
    measured: for a small lake use a radius_km that just fits it, so that a river or harbour next to it is
    left out, and check that water_area_ha fits the size of the lake.

    One date convention for both uses: `start_date`, and optionally `end_date`.
      - Single day (no end_date, or end_date == start_date): the clear Sentinel-2 image (10 m)
        nearest that day, compared with the same weeks in the 3 years before. Result has
        `observation`, `change` and `baseline`.
      - Period (end_date after start_date, e.g. the first and last day of a flood, storm or spill):
        a baseline of clear images before `start_date` (plus the same weeks in earlier years when there
        are fewer than 3), against the clear images in the
        `after_days` after `end_date` (clouds usually hide the water during the event itself).
        Result has `recovery` (judged on turbidity; "recovered" needs two clear images in a row back at
        the baseline, "possibly_recovered" is one image only), `first_clear_after_period` and
        `after_period` (a compact row per clear image). For effects further down a river, call it again with downstream coordinates.

    Both results contain:
      - indicators (first key): 'normal', 'elevated' or 'strongly elevated', from fixed rules on
        turbidity and algae (algae: NDCI below 0.1 is 'no clear bloom signal' with no µg/L value; from NDCI 0.1 up
        the chlorophyll-a estimate follows WHO 2003 recreational steps, 10 µg/L relatively low and
        50 µg/L moderate probability of adverse health effects). Report it as returned; do not raise or lower it. It says
        what the water looks like from space, NOT whether bathing is safe: do not turn it into
        swimming advice ("safe", "avoid", "take care"). For bathing safety point to
        official_bathing_water and local advisories. For a period it describes the first clear
        image after the period, not the whole period.
      - baseline: the same indicators in at least 3 other images, to tell an unusual event (bloom, flood
        sediment) from the normal state of the water. "higher" in `change` means more than their normal
        spread; it does not change `indicators`. With fewer images there is no comparison and `change` is null.
      - official_bathing_water: the official classification (Excellent / Good / Sufficient /
        Poor) of up to 3 designated bathing sites within 5 km, from measured E. coli and
        enterococci: the Environment Agency in Great Britain (with its daily pollution-risk
        forecast), the EEA elsewhere in the EU. It is each site's record by season, not a
        measurement on the day; elsewhere, or away from designated sites, the list is empty.
      - findings: short plain-language notes. Always pass on the caveats: satellites do not
        measure bacteria, pollutants or toxins in fish, and are no substitute for official
        bathing-water monitoring.

    Args:
        start_date: First day, YYYY-MM-DD, or "today", "yesterday" or "tomorrow". Work out any other
            relative date ("last Saturday") yourself from today's date. For a single day this is
            the day itself. A future single day returns the latest data up to today with a
            date_note: satellites cannot forecast. A period cannot start in the future.
        end_date: Last day of a period, YYYY-MM-DD (same formats). Omit for a single day.
        latitude: Latitude of a point on or next to the water (WGS84).
        longitude: Longitude of a point on or next to the water (WGS84).
        radius_km: Half-size of the square box around the point, in km (default 2). Increase it
            (up to 5) for a narrow river so that the box contains enough water.
        bbox: Optional 'west,south,east,north' instead of latitude/longitude. Each side must
            be under 0.2 degrees. Do not pass a geocoder's bounding box of a town or village:
            it is often too small and mostly land. Use its latitude/longitude with radius_km.
        baseline_days: Period only: days before start_date used as the baseline (default 90).
        window_days: Single day only: search this many days before and after the day for a clear
            image (default 10).
        after_days: Period only: days after end_date to look for clear images (default 90, up to
            12 images).

    Returns:
        JSON with mode ("single_day" or "period"), indicators, location, baseline,
        official_bathing_water, findings, caveats and sources, plus the mode-specific fields above,
        or {"error": ...} with a hint on what to change.
    """
    try:
        start = _parse_date(start_date, "start_date")
        end = _parse_date(end_date, "end_date") if end_date else start
        if end < start:
            raise ValueError("end_date must not be before start_date.")
        area, feature = _area_of_interest(latitude, longitude, radius_km, bbox)
    except ValueError as exc:
        return json.dumps({"error": str(exc)})

    if end == start:
        return await _snapshot_report(start, area, feature, window_days)
    return await _period_report(start, end, area, feature, baseline_days, after_days)


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="Water Quality MCP Server")
    parser.add_argument(
        "--transport",
        choices=["stdio", "streamable-http"],
        default="streamable-http",
        help="Transport type (default: streamable-http)",
    )
    parser.add_argument("--port", type=int, default=8000)
    args = parser.parse_args()

    mcp.settings.port = args.port

    if args.transport == "stdio":
        mcp.run(transport="stdio")
    else:
        mcp.run(transport="streamable-http")
