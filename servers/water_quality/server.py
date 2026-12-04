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
    get_water_quality      — water quality near a place on a date, vs. the preceding months, plus the
                             official EU bathing-water classification of nearby sites (EEA)
    compare_water_quality  — before vs. after an event (flood, heavy rain, spill) at a place
    search_local_news      — local news (sewage spills, swimming bans, algae warnings) around a date,
                             in the local language (Google News RSS)
    resolve_date           — today's date, and the calendar date meant by "tomorrow", "last Saturday", ...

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
import re
import unicodedata
import xml.etree.ElementTree as ET
import zoneinfo
from datetime import date as Date
from datetime import datetime, timedelta
from email.utils import parsedate_to_datetime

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

# WHO (2003) Guidelines for safe recreational water environments, Vol. 1, ch. 8:
# chlorophyll-a with cyanobacteria dominance, 10 µg/L = relatively low and
# 50 µg/L = moderate probability of adverse health effects.
WHO_CHL_LOW = 10.0
WHO_CHL_MODERATE = 50.0
NDCI_DETECTION = 0.0  # below this the chlorophyll-a fit is not reliable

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
    "empirical estimate, not a lab measurement, and NDCI also responds to sediment.",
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
FUTURE_NOTE = "Satellites cannot forecast: for a future date the tools show the latest data up to today."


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
    """Four bands: shifted NDTI on water, shifted NDCI on water, water mask, cloud mask."""
    o = "-2000" if offset else ""
    water = "(SCL==6)"
    ndti = f"((B04-B03)/(B04+B03{o})+{SHIFT:g})*{water}"
    ndci = f"((B05-B04)/(B05+B04{o})+{SHIFT:g})*{water}"
    cloud = "(SCL==3)|(SCL==8)|(SCL==9)|(SCL==10)"
    return ";".join([ndti, ndci, water, cloud])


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

    The fit was calibrated on productive waters and gives at least ~5 µg/L for any NDCI,
    overestimating clear lakes. Below NDCI 0 (~14 µg/L) it returns None rather than a
    number that could be read against the WHO thresholds.
    """
    if ndci < NDCI_DETECTION:
        return None
    ndci = min(ndci, 0.6)
    return round(14.039 + 86.115 * ndci + 194.325 * ndci**2, 1)


def _algae_level(ndci: float) -> str:
    """WHO 2003 bands on the chlorophyll-a estimate; below the reliable range it is low."""
    chl = _chl_from_ndci(ndci)
    if chl is None:
        return "low"
    if chl >= WHO_CHL_MODERATE:
        return "high"
    if chl >= WHO_CHL_LOW:
        return "moderate"
    return "low"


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
            "include": ["id", "properties.datetime", "properties.eo:cloud_cover", "properties.s2:processing_baseline"]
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
    if len(bands) != 4:
        return None
    ndti, ndci, water, cloud = bands
    return {
        "ndti_hist": tuple(ndti["histogram"]),
        "ndci_hist": tuple(ndci["histogram"]),
        "pixels": water["valid_pixels"],
        "water_fraction": water["mean"],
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
    water_pixels = int(sum(best["ndti_hist"][0]))
    scene = {
        "date": day,
        "items": [item["id"]],
        "water_pixels": water_pixels,
        "water_area_ha": round(water_pixels * PIXEL_HA, 1),
        "water_fraction": round(best["water_fraction"], 3),
        "cloud_fraction_local": round(best["cloud_fraction"], 3),
        "ndti": _hist_summary(*best["ndti_hist"]),
        "ndci": _hist_summary(*best["ndci_hist"]),
    }
    scene["usable"] = water_pixels >= MIN_WATER_PIXELS and scene["cloud_fraction_local"] <= MAX_LOCAL_CLOUD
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


# ---------------------------------------------------------------------------
# Official bathing-water classification (EEA)
# ---------------------------------------------------------------------------

_SAFE_ID = re.compile(r"^[A-Za-z0-9_.-]+$")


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


async def _official_bathing(client: httpx.AsyncClient, lat: float, lon: float, visit_year: int) -> dict:
    """Nearest designated EU bathing sites and their classification. Never raises."""
    try:
        sites = await asyncio.wait_for(_eea_sites(client, lat, lon), EEA_TIMEOUT_S)
    except Exception as exc:
        return {"error": f"EEA bathing-water sites could not be retrieved: {exc}", "source": EEA_SOURCE}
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
        return ["Official EU bathing-water data could not be retrieved this time."]
    if not official.get("sites"):
        return [official["note"]]
    nearest = official["sites"][0]
    if not nearest["latest_classification"]:
        return [
            f"The nearest official bathing site, {nearest['name']} ({nearest['distance_km']} km), has no classification yet."
        ]
    notes = [
        f"Official EU bathing-water classification of the nearest site, {nearest['name']} "
        f"({nearest['distance_km']} km away, {str(nearest['water_type']).lower()}): "
        f"{nearest['latest_classification']} in {nearest['latest_season']}, based on measured E. coli and enterococci."
    ]
    poor = [site["name"] for site in official["sites"] if site["latest_classification"] == "Poor"]
    if poor:
        notes.append(
            f"Classified Poor: {', '.join(poor)}. Poor means the site failed the EU minimum standard, and "
            "authorities must take measures such as advising against bathing."
        )
    return notes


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
            "level_basis": (
                "WHO 2003 recreational guidance: <10 µg/L low, 10-50 moderate, >=50 high. "
                "chl_a is null when NDCI < 0: below ~14 µg/L the estimate is unreliable, reported as low"
            ),
        },
        "sentinel2_items": scene["items"],
    }


def _baseline(scenes: list[dict]) -> dict | None:
    if not scenes:
        return None
    ndti = sorted(s["ndti"]["median"] for s in scenes)
    ndci = sorted(s["ndci"]["median"] for s in scenes)
    mid = len(scenes) // 2
    ndti_med = ndti[mid] if len(scenes) % 2 else round((ndti[mid - 1] + ndti[mid]) / 2, 3)
    ndci_med = ndci[mid] if len(scenes) % 2 else round((ndci[mid - 1] + ndci[mid]) / 2, 3)
    return {
        "scenes": len(scenes),
        "dates": [s["date"] for s in scenes],
        "ndti_median": ndti_med,
        "ndci_median": ndci_med,
        "chl_a_ug_per_l_est": _chl_from_ndci(ndci_med),
    }


def _chl_delta(ndci_now: float, ndci_before: float) -> float | None:
    now, before = _chl_from_ndci(ndci_now), _chl_from_ndci(ndci_before)
    return None if now is None or before is None else round(now - before, 1)


def _change(scene: dict, baseline: dict | None) -> dict | None:
    if baseline is None:
        return None
    d_ndti = round(scene["ndti"]["median"] - baseline["ndti_median"], 3)
    d_ndci = round(scene["ndci"]["median"] - baseline["ndci_median"], 3)
    return {
        "ndti_delta": d_ndti,
        "ndci_delta": d_ndci,
        "chl_a_ug_per_l_delta_est": _chl_delta(scene["ndci"]["median"], baseline["ndci_median"]),
        "turbidity_vs_baseline": "higher" if d_ndti > 0.05 else "lower" if d_ndti < -0.05 else "similar",
        "algae_vs_baseline": "higher" if d_ndci > 0.05 else "lower" if d_ndci < -0.05 else "similar",
    }


SCREENING_BASIS = (
    "Rules on the satellite indicators only: 'avoid' when the algae level is high or the turbidity level "
    "is high (very muddy water); 'take care' when either level is moderate, algae hotspots are not low, or "
    "either indicator is higher than the baseline; otherwise 'no concerns seen'."
)


def _screening(described: dict, change: dict | None) -> tuple[str, str]:
    """One fixed-rule summary of the satellite indicators (see SCREENING_BASIS), and why."""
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
        return "avoid", "; ".join(severe)
    change = change or {}
    caution = [
        reason
        for reason, hit in [
            ("algae level moderate", algae["level"] == "moderate"),
            ("turbidity level moderate", turb["level"] == "moderate"),
            ("algae hotspots in part of the water", algae["level"] == "low" and algae["hotspot_level"] != "low"),
            ("algae higher than in the preceding months", change.get("algae_vs_baseline") == "higher"),
            ("turbidity higher than in the preceding months", change.get("turbidity_vs_baseline") == "higher"),
        ]
        if hit
    ]
    if caution:
        return "take care", "; ".join(caution)
    return "no concerns seen", "algae and turbidity low and not above the preceding months"


def _row(scene: dict, change: dict | None, event_end: Date) -> dict:
    """One compact line of the after-event series."""
    return {
        "date": scene["date"],
        "days_after_event": (Date.fromisoformat(scene["date"]) - event_end).days,
        "turbidity_level": _turbidity_level(scene["ndti"]["median"]),
        "ndti_median": scene["ndti"]["median"],
        "turbidity_vs_baseline": change["turbidity_vs_baseline"] if change else None,
        "algae_level": _algae_level(scene["ndci"]["median"]),
        "ndci_median": scene["ndci"]["median"],
        "algae_vs_baseline": change["algae_vs_baseline"] if change else None,
        "water_area_ha": scene["water_area_ha"],
    }


def _recovery(rows: list[dict]) -> dict:
    """When turbidity came back to the baseline after an event.

    Suspended sediment is the flood signal. Algae are left out because they often rise in
    summer on their own, so they would keep a recovered river looking "affected".
    """
    first = rows[0]
    if first["turbidity_vs_baseline"] is None:
        return {"status": "unknown", "note": "No clear image before the event to compare with."}
    if first["turbidity_vs_baseline"] != "higher":
        return {
            "status": "no_effect_seen",
            "note": f"Turbidity was not above the baseline on the first clear image after the event "
            f"({first['date']}, day {first['days_after_event']}).",
        }
    for before, row in zip(rows, rows[1:], strict=False):
        if row["turbidity_vs_baseline"] != "higher":
            return {
                "status": "recovered",
                "last_elevated_date": before["date"],
                "last_elevated_day": before["days_after_event"],
                "back_to_baseline_date": row["date"],
                "back_to_baseline_day": row["days_after_event"],
                "note": f"Turbidity stayed above the baseline until at least {before['date']} "
                f"(day {before['days_after_event']} after the event) and was back to it on the next clear image, "
                f"{row['date']} (day {row['days_after_event']}). Clouds hide the days in between.",
            }
    last = rows[-1]
    return {
        "status": "not_recovered",
        "last_elevated_date": last["date"],
        "last_elevated_day": last["days_after_event"],
        "note": f"Turbidity was still above the baseline on the last clear image checked, {last['date']} "
        f"(day {last['days_after_event']}). Use a larger after_days to look further.",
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
            "If it is cyanobacteria (blue-green algae), WHO rates this a moderate-or-higher risk for "
            "swimming, and cyanotoxins can accumulate in fish."
        )
    elif algae["level"] == "moderate":
        notes.append(
            f"Chlorophyll-a is elevated (~{algae['chl_a_ug_per_l_median_est']} µg/L, hotspots "
            f"~{algae['chl_a_ug_per_l_p90_est']} µg/L): algae are present; avoid visible scum or green, "
            "discoloured water."
        )
    elif algae["hotspot_level"] != "low":
        notes.append(
            f"Chlorophyll-a is low in most of the water, but parts reach ~{algae['chl_a_ug_per_l_p90_est']} µg/L: "
            "avoid visible scum or green, discoloured water there."
        )
    else:
        notes.append("No sign of an algal bloom in the open water.")
    if turb["level"] == "high":
        notes.append("The water carries a lot of suspended sediment (muddy water).")
    if change and change["turbidity_vs_baseline"] == "higher":
        notes.append(
            "Turbidity is higher than in the preceding months. This often follows heavy rain or floods, "
            "which also wash in runoff and sewer overflows; authorities commonly advise avoiding bathing "
            "for 1-3 days after heavy rain."
        )
    if change and change["algae_vs_baseline"] == "higher" and not muddy:
        notes.append("Chlorophyll is higher than in the preceding months: algae are growing.")
    return notes


# ---------------------------------------------------------------------------
# Local news (Google News RSS)
# ---------------------------------------------------------------------------

NEWS_RSS_URL = "https://news.google.com/rss/search"
NEWS_MAX_RESULTS = 8
NEWS_MAX_BYTES = 2_000_000
NEWS_SOURCE = "Google News RSS search (unofficial feed): headlines, outlets and dates of local news reports"
NEWS_NOTE = (
    "Unverified news headlines, not measurements. Read the dates: a later report may say a ban was lifted or "
    "a spill was cleaned up. No news is not evidence that the water was safe."
)

# Water-quality terms per language: algae / cyanobacteria, bathing bans and advisories, sewage.
NEWS_TERMS = {
    "el": ["λύματα", "απαγόρευση κολύμβησης", "θαλάσσια ρύπανση", "κυανοβακτήρια"],
    "de": ["Blaualgen", "Badeverbot", "Badewarnung", "Abwasser"],
    "it": ["divieto di balneazione", "liquami", "alghe", "batteri fecali"],
    "fr": ["baignade interdite", "interdiction de baignade", "cyanobactéries", "eaux usées"],
    "es": ["prohibido el baño", "aguas residuales", "vertido", "cianobacterias"],
    "pt": ["interdição a banhos", "esgotos", "cianobactérias", "bactérias"],
    "nl": ["blauwalg", "zwemverbod", "negatief zwemadvies", "rioolwater"],
    "pl": ["sinice", "zakaz kąpieli", "ścieki", "bakterie coli"],
    "no": ["blågrønnalger", "badeforbud", "kloakk", "algeoppblomstring"],
    "sv": ["algblomning", "badförbud", "avrådan från bad", "avlopp"],
    "da": ["blågrønalger", "badeforbud", "spildevand", "alger"],
    "fi": ["sinilevä", "uimakielto", "jätevesi", "levä"],
    "en": ["sewage", "toxic algae", "swimming ban", "bathing water", "beach closure"],
}

# Google News editions checked live: country -> (hl, ceid language, term language)
NEWS_LOCALES = {
    "GR": ("el", "el", "el"),
    "DE": ("de", "de", "de"),
    "AT": ("de", "de", "de"),
    "CH": ("de", "de", "de"),
    "IT": ("it", "it", "it"),
    "FR": ("fr", "fr", "fr"),
    "ES": ("es", "es", "es"),
    "PT": ("pt-PT", "pt-150", "pt"),
    "NL": ("nl", "nl", "nl"),
    "PL": ("pl", "pl", "pl"),
    "NO": ("no", "no", "no"),
    "SE": ("sv", "sv", "sv"),
    "DK": ("da", "da", "da"),
    "FI": ("fi", "fi", "fi"),
    "US": ("en-US", "en", "en"),
    "GB": ("en-GB", "en", "en"),
    "IE": ("en-IE", "en", "en"),
    "AU": ("en-AU", "en", "en"),
    "CA": ("en-CA", "en", "en"),
    "NZ": ("en-NZ", "en", "en"),
}

COUNTRY_NAMES = {
    "greece": "GR", "germany": "DE", "austria": "AT", "switzerland": "CH", "italy": "IT", "france": "FR",
    "spain": "ES", "portugal": "PT", "netherlands": "NL", "the netherlands": "NL", "poland": "PL",
    "norway": "NO", "sweden": "SE", "denmark": "DK", "finland": "FI", "united states": "US", "usa": "US",
    "united kingdom": "GB", "uk": "GB", "england": "GB", "scotland": "GB", "wales": "GB", "ireland": "IE",
    "australia": "AU", "canada": "CA", "new zealand": "NZ",
}  # fmt: skip


def _country_code(country: str) -> str:
    code = country.strip()
    code = COUNTRY_NAMES.get(code.lower(), code.upper())
    if code not in NEWS_LOCALES:
        raise ValueError(
            f"Local news search does not cover {country!r}. Supported countries: {', '.join(sorted(NEWS_LOCALES))}."
        )
    return code


def _fold(text: str) -> str:
    """Lower case without accents, so 'λύματα' matches 'ΛΥΜΆΤΩΝ' and 'Badeverbot' matches 'badeverbote'."""
    decomposed = unicodedata.normalize("NFKD", text.casefold())
    return "".join(ch for ch in decomposed if not unicodedata.combining(ch))


def _term_in_text(term: str, folded_text: str) -> bool:
    """Every word of the term appears in the text by its stem (inflected forms count)."""
    stems = [w[: max(4, min(len(w) - 2, 6))] for w in _fold(term).split()]
    return all(stem in folded_text for stem in stems)


def _news_query(place: str, terms: list[str], start: Date, end: Date) -> str:
    group = " OR ".join(f'"{t}"' if " " in t else t for t in terms)
    # Google's after:/before: are only accurate to about a day; results are filtered by date afterwards.
    after, before = start - timedelta(days=1), end + timedelta(days=1)
    return f"{place} ({group}) after:{after.isoformat()} before:{before.isoformat()}"


def _parse_news(xml_text: str, terms: list[str], visit: Date, start: Date, end: Date) -> list[dict]:
    """News items published in [start, end], titles mentioning a water topic first, then nearest the visit."""
    items = []
    seen = set()
    for item in ET.fromstring(xml_text).findall("./channel/item"):
        title = (item.findtext("title") or "").strip()
        outlet = (item.findtext("source") or "").strip()
        if outlet and title.endswith(f" - {outlet}"):
            title = title[: -len(outlet) - 3]
        try:
            published = parsedate_to_datetime(item.findtext("pubDate") or "").date()
        except (TypeError, ValueError):
            continue
        if not start <= published <= end or _fold(title) in seen:
            continue
        seen.add(_fold(title))
        matched = [t for t in terms if _term_in_text(t, _fold(title))]
        items.append(
            {
                "date": published.isoformat(),
                "days_from_visit": (published - visit).days,
                "outlet": outlet,
                "title": title,
                "topic_in_title": bool(matched),
                "matched_terms": matched,
                "link": item.findtext("link"),
            }
        )
    items.sort(key=lambda i: (not i["topic_in_title"], abs(i["days_from_visit"]), i["date"]))
    return items[:NEWS_MAX_RESULTS]


# ---------------------------------------------------------------------------
# Tools
# ---------------------------------------------------------------------------


@mcp.tool()
async def get_water_quality(
    date: str,
    latitude: float | None = None,
    longitude: float | None = None,
    radius_km: float = 1.0,
    bbox: str | None = None,
    window_days: int = 10,
    baseline_days: int = 90,
) -> str:
    """Satellite water quality (algal bloom / chlorophyll-a and turbidity / sediment) of a lake,
    river, reservoir or coast near a place on a given date, compared with the preceding months.

    Use this when the user asks whether water was clean or safe at a place and time, e.g.
    "I swam in Lake Garda on 2024-08-10, was the water OK?", "was there an algal bloom where I
    fished?", "is the river muddy after the rain?". First get coordinates with a geocoding tool,
    then call this with the coordinates of the water body (not of a town centre far from it).

    Uses the clear Sentinel-2 image (10 m) nearest to `date` and only its open-water pixels.
    The result contains:
      - observation: turbidity (NDTI) and algae (NDCI, estimated chlorophyll-a in µg/L) with
        levels; the algae level follows WHO 2003 recreational guidance (<10 low, 10-50
        moderate, >=50 µg/L high).
      - baseline / change: the same indicators over `baseline_days` before the date, so you can
        tell an unusual event (bloom, flood sediment) from the normal state of the water.
      - screening (first key): 'no concerns seen', 'take care' or 'avoid', from fixed rules on
        these indicators, with screening_reason. Report it as returned; do not raise or lower it.
      - official_bathing_water: the official EU classification (Excellent / Good / Sufficient /
        Poor) of up to 3 designated bathing sites within 5 km, from measured E. coli and
        enterococci (EEA). It is each site's record by season, not a measurement on the visit
        day; outside the EU, or away from designated sites, the list is empty.
      - findings: short plain-language notes. Always pass on the caveats: satellites do not
        measure bacteria, pollutants or toxins in fish, and are no substitute for official
        bathing-water monitoring.
    For floods or heavy rain upstream, also check recent events (e.g. GDACS) and consider
    compare_water_quality.

    Args:
        date: Date of the visit, YYYY-MM-DD, or "today", "yesterday" or "tomorrow". For other
            relative dates call resolve_date first. A future date returns the latest data up to
            today with a date_note: satellites cannot forecast.
        latitude: Latitude of a point on or next to the water (WGS84).
        longitude: Longitude of a point on or next to the water (WGS84).
        radius_km: Half-size of the square box around the point, in km (default 1). Increase
            it (2-5) for a river so that the box contains enough water.
        bbox: Optional 'west,south,east,north' instead of latitude/longitude. Each side must
            be under 0.2 degrees. Do not pass a geocoder's bounding box of a town or village:
            it is often too small and mostly land. Use its latitude/longitude with radius_km.
        window_days: Search this many days before and after `date` for a clear image (default 10).
        baseline_days: Length of the earlier period used as the baseline (default 90).

    Returns:
        JSON with screening, location, observation, baseline, change, official_bathing_water,
        findings, caveats and sources, or {"error": ...} with a hint on what to change (the
        official bathing-water block is still included when no clear image is found).
    """
    try:
        day = _parse_date(date, "date")
        area, feature = _area_of_interest(latitude, longitude, radius_km, bbox)
    except ValueError as exc:
        return json.dumps({"error": str(exc)})

    today = Date.today()
    anchor = min(day, today)  # a future date looks at the latest data up to today
    win_start, win_end = anchor - timedelta(days=window_days), min(anchor + timedelta(days=window_days), today)
    future = _future_note(day, today)
    base_end = win_start - timedelta(days=1)
    base_start = base_end - timedelta(days=baseline_days)

    center_lat, center_lon = (area[1] + area[3]) / 2, (area[0] + area[2]) / 2
    try:
        async with httpx.AsyncClient(timeout=90) as client:
            (current, checked), (history, _), official = await asyncio.gather(
                _usable_scenes(client, feature, win_start, win_end, max_scenes=1, target=anchor),
                _usable_scenes(client, feature, base_start, base_end, max_scenes=4, target=base_end),
                _official_bathing(client, center_lat, center_lon, day.year),
            )
    except httpx.HTTPError as exc:
        return json.dumps({"error": f"Planetary Computer request failed: {exc}"})

    location = {"bbox": [round(v, 5) for v in area], "requested_date": day.isoformat()}
    if future:
        location["date_note"] = future
    if not current:
        return json.dumps(
            {
                "error": (
                    f"No clear Sentinel-2 image with at least {MIN_WATER_PIXELS} water pixels between "
                    f"{win_start} and {win_end} ({checked} dates checked). Try a larger window_days, a "
                    "larger radius_km, or coordinates closer to open water."
                ),
                "location": location,
                "official_bathing_water": official,
            }
        )

    scene = current[0]
    described = _describe(scene)
    described["days_from_requested"] = (Date.fromisoformat(scene["date"]) - day).days
    baseline = _baseline(history)
    change = _change(scene, baseline)
    screening, reason = _screening(described, change)
    findings = [*_findings(described, change), *_bathing_findings(official)]
    return json.dumps(
        {
            "screening": screening,
            "screening_reason": reason,
            **({"date_note": future} if future else {}),
            "location": location,
            "observation": described,
            "baseline": baseline or {"note": "No clear image found in the baseline period."},
            "change": change,
            "official_bathing_water": official,
            "screening_basis": SCREENING_BASIS,
            "findings": [future, *findings] if future else findings,
            "caveats": CAVEATS,
            "sources": [*SOURCES, EEA_SOURCE],
        }
    )


@mcp.tool()
async def compare_water_quality(
    event_start: str,
    event_end: str,
    latitude: float | None = None,
    longitude: float | None = None,
    radius_km: float = 2.0,
    bbox: str | None = None,
    baseline_days: int = 60,
    after_days: int = 90,
) -> str:
    """Compare water quality (turbidity / sediment and algae / chlorophyll-a) before and after an
    event such as a flood, heavy rain, storm or spill, at a lake, river stretch or coast.

    Use this to see whether an event changed the water and for how long, e.g. after a GDACS flood
    event ("did the flood make the river downstream muddy?", "how long did the river stay muddy
    after the flood?", "is the lake still affected two weeks later?").
    Take event dates from the event source (e.g. GDACS fromdate/todate). For effects further down
    a river, call it again with coordinates of points downstream.

    Clouds usually hide the water during a flood, so this compares a baseline of clear images
    before `event_start` with the clear images in the `after_days` after `event_end`. For "how
    long" questions use the `recovery` field: the last clear image still above the baseline and
    the first one back to it (judged on turbidity, since algae also rise with the season).

    Args:
        event_start: First day of the event, YYYY-MM-DD.
        event_end: Last day of the event, YYYY-MM-DD (same as event_start for a one-day event).
        latitude: Latitude of a point on or next to the water (WGS84).
        longitude: Longitude of a point on or next to the water (WGS84).
        radius_km: Half-size of the square box around the point, in km (default 2).
        bbox: Optional 'west,south,east,north' instead of latitude/longitude, sides < 0.2 degrees.
            Not a geocoder's town bounding box (too small, mostly land): use latitude/longitude.
        baseline_days: Days before event_start used as the baseline (default 60).
        after_days: Days after event_end to look for clear images (default 90, up to 12 images).

    Returns:
        JSON with the baseline, the first clear image after the event in full, a compact row for
        each clear image after the event (levels and change from the baseline), the recovery
        summary, a screening ('no concerns seen', 'take care' or 'avoid', from fixed rules, for
        the first clear image), findings, caveats and sources.
    """
    try:
        start = _parse_date(event_start, "event_start")
        end = _parse_date(event_end, "event_end")
        if end < start:
            raise ValueError("event_end must not be before event_start.")
        if start > Date.today():
            raise ValueError(
                f"The event starts on {start}, after today ({Date.today()}): there is nothing to compare yet. "
                "For current conditions use get_water_quality."
            )
        area, feature = _area_of_interest(latitude, longitude, radius_km, bbox)
    except ValueError as exc:
        return json.dumps({"error": str(exc)})

    base_end = start - timedelta(days=1)
    after_end = min(end + timedelta(days=after_days), Date.today())
    try:
        async with httpx.AsyncClient(timeout=90) as client:
            (history, _), (after, checked) = await asyncio.gather(
                _usable_scenes(
                    client, feature, base_end - timedelta(days=baseline_days), base_end, max_scenes=4, target=base_end
                ),
                _usable_scenes(client, feature, end, after_end, max_scenes=12, max_checked=24),
            )
    except httpx.HTTPError as exc:
        return json.dumps({"error": f"Planetary Computer request failed: {exc}"})

    location = {"bbox": [round(v, 5) for v in area], "event": [start.isoformat(), end.isoformat()]}
    baseline = _baseline(history)
    if not after:
        return json.dumps(
            {
                "error": (
                    f"No clear Sentinel-2 image with open water between {end} and {after_end} "
                    f"({checked} dates checked). Try a larger after_days or radius_km."
                ),
                "location": location,
                "baseline": baseline,
            }
        )

    changes = [_change(scene, baseline) for scene in after]
    rows = [_row(scene, change, end) for scene, change in zip(after, changes, strict=True)]
    first = _describe(after[0])
    first["days_after_event"] = rows[0]["days_after_event"]
    first["change"] = changes[0]
    recovery = _recovery(rows)
    screening, reason = _screening(first, first["change"])
    return json.dumps(
        {
            "screening": screening,
            "screening_reason": reason,
            "recovery": recovery,
            "location": location,
            "baseline": baseline or {"note": "No clear image found in the baseline period."},
            "first_clear_after_event": first,
            "after_event": rows,
            "screening_basis": SCREENING_BASIS,
            "findings": [*_findings(first, first["change"]), recovery["note"]],
            "caveats": CAVEATS,
            "sources": SOURCES,
        }
    )


@mcp.tool()
async def search_local_news(
    place: str,
    date: str,
    country: str,
    days_before: int = 7,
    days_after: int = 3,
    extra_terms: str | None = None,
) -> str:
    """Search local news, in the local language, for water-quality incidents near a place around a
    date: sewage spills, swimming bans and bathing advisories, algae and cyanobacteria warnings.

    Use this together with get_water_quality for "was it safe to swim / fish at X on date Y"
    questions. It finds what satellites and official classifications cannot show, e.g. a burst
    sewage pipe and a swimming ban at a beach a few days before the visit. The search terms are
    chosen in the country's language automatically; the place can be given in English.

    Results are headlines with outlet and date, not measurements. Report them as unverified local
    news, mention the outlet and date, and read the dates together: a later report may say that a
    ban was lifted before the visit. No results does not mean the water was safe.

    Args:
        place: Place name as the user gave it, e.g. "Heraklion" or "Ammoudara, Heraklion". A town
            or beach name works better than a region.
        date: Date of the visit, YYYY-MM-DD, or "today", "yesterday" or "tomorrow" (for other
            relative dates call resolve_date first). For a future visit it searches the days up to today.
        country: Country of the place, as a two-letter code ("GR") or English name ("Greece").
            Covered: GR, DE, AT, CH, IT, FR, ES, PT, NL, PL, NO, SE, DK, FI, US, GB, IE, AU, CA, NZ.
        days_before: Days before the visit to search (default 7, max 60).
        days_after: Days after the visit to search, e.g. for a later all-clear (default 3, max 30).
        extra_terms: Optional comma-separated extra search words in the local language.

    Returns:
        JSON with the query, the date window, up to 8 results (date, days_from_visit, outlet,
        title, topic_in_title, link), a note on how to read them, and the source.
    """
    try:
        visit = _parse_date(date, "date")
        code = _country_code(country)
        if not place.strip():
            raise ValueError("place must not be empty.")
        if not (0 <= days_before <= 60 and 0 <= days_after <= 30):
            raise ValueError("days_before must be 0-60 and days_after 0-30.")
    except ValueError as exc:
        return json.dumps({"error": str(exc)})

    hl, ceid_lang, term_lang = NEWS_LOCALES[code]
    terms = list(NEWS_TERMS[term_lang])
    if extra_terms:
        terms += [t.strip() for t in extra_terms.split(",") if t.strip()]
    today = Date.today()
    start = min(visit, today) - timedelta(days=days_before)  # a future visit: the days up to today
    end = min(visit + timedelta(days=days_after), today)
    future = _future_note(visit, today)
    query = _news_query(place.strip(), terms, start, end)
    params = {"q": query, "hl": hl, "gl": code, "ceid": f"{code}:{ceid_lang}"}

    try:
        async with httpx.AsyncClient(
            timeout=40, headers={"User-Agent": "Mozilla/5.0 (water-quality MCP server)"}
        ) as client:
            resp = await client.get(NEWS_RSS_URL, params=params)
        resp.raise_for_status()
        if "xml" not in resp.headers.get("content-type", "") or len(resp.content) > NEWS_MAX_BYTES:
            raise ValueError(f"unexpected response ({resp.headers.get('content-type')}, {len(resp.content)} bytes)")
        results = _parse_news(resp.text, terms, visit, start, end)
    except (httpx.HTTPError, ValueError, ET.ParseError) as exc:
        return json.dumps({"error": f"Google News search failed: {exc}", "query": query})

    return json.dumps(
        {
            "query": query,
            "country": code,
            "language": hl,
            "visit_date": visit.isoformat(),
            **({"date_note": future} if future else {}),
            "window": [start.isoformat(), end.isoformat()],
            "results": results,
            "note": NEWS_NOTE if results else "No local news found for these terms and dates. " + NEWS_NOTE,
            "source": NEWS_SOURCE,
        },
        ensure_ascii=False,
    )


@mcp.tool()
def resolve_date(expression: str = "today", timezone: str = "UTC") -> str:
    """Today's date, and the calendar date meant by a relative or written-out day.

    Call this first whenever a question uses a relative date ("today", "tomorrow", "yesterday",
    "last Saturday", "3 days ago", "in 2 days", "this weekend") or writes a date out ("29th Sept
    2026"), then pass the returned `date` (YYYY-MM-DD) to the other tools. Do not work out dates
    yourself. A bare weekday ("on Saturday") returns the most recent one, for a visit in the past;
    if the person is planning a visit, use `alternative` (the next one) instead.

    The water tools cannot see the future: for a future date they return the latest data up to
    today, and the answer must say it is not a forecast.

    Args:
        expression: The day as the person said it, in English (default "today").
        timezone: IANA time zone of the place, e.g. "Europe/Rome" or "America/Los_Angeles", so
            "today" is the local day there (default "UTC").

    Returns:
        JSON with date, weekday, days_from_today, relation (past / today / future),
        interpretation, today and its weekday, the time zone, plus end_date for a weekend and
        alternative when the words fit two dates.
    """
    try:
        now = datetime.now(zoneinfo.ZoneInfo(timezone.strip() or "UTC"))
    except (zoneinfo.ZoneInfoNotFoundError, ValueError):
        return json.dumps({"error": f"Unknown time zone {timezone!r}. Use an IANA name such as 'Europe/Rome'."})
    today = now.date()
    try:
        resolved = _resolve_date(expression, today)
    except ValueError as exc:
        return json.dumps({"error": str(exc), "today": today.isoformat()})

    day = resolved["date"]
    offset = (day - today).days
    out = {
        "date": day.isoformat(),
        "weekday": WEEKDAYS[day.weekday()].capitalize(),
        "days_from_today": offset,
        "relation": "today" if offset == 0 else "future" if offset > 0 else "past",
        "interpretation": resolved["interpretation"],
        "today": today.isoformat(),
        "today_weekday": WEEKDAYS[today.weekday()].capitalize(),
        "timezone": timezone.strip() or "UTC",
        "local_time": now.strftime("%H:%M"),
    }
    for key in ("end_date", "alternative"):
        if key in resolved:
            value = resolved[key]
            out[key] = value.isoformat() if isinstance(value, Date) else value
    if offset > 0:
        out["note"] = FUTURE_NOTE
    return json.dumps(out)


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
