"""Sentinel-2 L2A scenes and water statistics from the Microsoft Planetary Computer.

Finds the images of an area, reads NDTI and NDCI over their water pixels, and keeps the clear ones.
The statistics are computed by the Planetary Computer data API, so no imagery is downloaded.
"""

from __future__ import annotations

import asyncio
import logging
import math
from datetime import date as Date
from datetime import timedelta

import httpx
from common import short_error

logger = logging.getLogger("water-quality-mcp")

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
MIN_WATER_PIXELS = 100  # 1 ha of open water at 10 m
EARTH_RADIUS_KM = 6371.0
RETRY_STATUS = {429, 500, 502, 503, 504}
RETRY_DELAYS = (1, 3)  # seconds before the second and the third attempt
SEARCH_LIMIT = 1000  # the most one page can hold; a year of images at 65 degrees north is about 270
MAX_LOCAL_CLOUD = 0.2  # cloud + cloud shadow fraction inside the area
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


def has_offset(properties: dict) -> bool:
    """Scenes from processing baseline 04.00 (Jan 2022) on have +1000 added to every band."""
    try:
        return float(properties.get("s2:processing_baseline", "0")) >= 4.0
    except ValueError:
        return True


def expression(offset: bool) -> str:
    """Five bands: shifted NDTI and NDCI on water, water mask, readable-water mask, cloud mask.

    Water is SCL 6. Readable water also has B03, B04 and B05 above MIN_REFLECTANCE; scene() uses its share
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


def hist_summary(counts: list[float], edges: list[float]) -> dict | None:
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


async def post(client: httpx.AsyncClient, url: str, **kwargs) -> httpx.Response:
    """POST, repeated after a pause when the service is busy or down. Raises httpx.HTTPError if it still fails."""
    for delay in (*RETRY_DELAYS, None):
        resp = await client.post(url, **kwargs)
        if resp.status_code not in RETRY_STATUS or delay is None:
            break
        await asyncio.sleep(delay)
    resp.raise_for_status()
    return resp


def box_area_ha(feature: dict) -> float:
    """Area of the longitude/latitude box in hectares."""
    ring = feature["geometry"]["coordinates"][0]
    (west, south), (east, north) = ring[0], ring[2]
    height = math.sin(math.radians(north)) - math.sin(math.radians(south))
    return EARTH_RADIUS_KM**2 * math.radians(east - west) * height * 100


async def search(client: httpx.AsyncClient, feature: dict, start: Date, end: Date) -> list[dict]:
    body = {
        "collections": [COLLECTION],
        "intersects": feature["geometry"],
        "datetime": f"{start.isoformat()}T00:00:00Z/{end.isoformat()}T23:59:59Z",
        "query": {"eo:cloud_cover": {"lt": SCENE_CLOUD_PREFILTER}},
        "limit": SEARCH_LIMIT,
        "sortby": [{"field": "datetime", "direction": "asc"}],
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
    resp = await post(client, PC_STAC_SEARCH_URL, json=body)
    return resp.json().get("features", [])


async def item_statistics(client: httpx.AsyncClient, item: dict, feature: dict) -> dict | None:
    """Water statistics of one item in the box, or None when it has no data there.

    Raises httpx.HTTPError when the service does not answer: that is not the same as a cloudy image.
    """
    params = {
        "collection": COLLECTION,
        "item": item["id"],
        "expression": expression(has_offset(item["properties"])),
        "asset_as_band": "true",
        "histogram_bins": str(HIST_BINS),
        "histogram_range": HIST_RANGE,
    }
    resp = await post(client, PC_STATISTICS_URL, params=params, json=feature)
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
        # The API returns at most 1024 pixels per side, so a pixel is larger than 10 m in a large box.
        # The area comes from the size of the box, not from the number of pixels.
        "area_ha": box_area_ha(feature) * water["valid_percent"] / 100,
        "water_fraction": water["mean"],
        "readable_fraction": readable["mean"],
        "cloud_fraction": cloud["mean"],
    }


async def scene(client: httpx.AsyncClient, day: str, items: list[dict], feature: dict) -> dict | None:
    """Statistics for one acquisition date, from the tile that covers most of the area.

    Neighbouring tiles overlap, so adding them up would count the same pixels twice.
    The area is at most 0.2 degrees, which one 110 km tile almost always covers.
    Raises httpx.HTTPError when no tile gave an answer because the service failed.
    """
    results = await asyncio.gather(*(item_statistics(client, i, feature) for i in items), return_exceptions=True)
    failed = [r for r in results if isinstance(r, BaseException)]
    candidates = [(r, i) for r, i in zip(results, items, strict=True) if isinstance(r, dict)]
    if not candidates:
        if failed:
            raise failed[0]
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
        "water_area_ha": round(best["area_ha"] * best["water_fraction"], 1),
        "water_fraction": round(best["water_fraction"], 3),
        "cloud_fraction_local": round(best["cloud_fraction"], 3),
        "ndti": hist_summary(*best["ndti_hist"]),
        "ndci": hist_summary(*best["ndci_hist"]),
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


def group_by_day(items: list[dict]) -> dict[str, list[dict]]:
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


async def usable_scenes(
    client: httpx.AsyncClient,
    feature: dict,
    start: Date,
    end: Date,
    max_scenes: int,
    target: Date | None = None,
    max_checked: int = 9,
) -> tuple[list[dict], int, list[str]]:
    """Clear scenes with enough water in [start, end], nearest to `target` (or earliest) first.

    Returns the scenes, how many dates were checked, and one short error per date that could not be read.
    """
    groups = group_by_day(await search(client, feature, start, end))
    if target is not None:
        order = sorted(groups, key=lambda d: (abs((Date.fromisoformat(d) - target).days), d))
    else:
        order = sorted(groups)
    usable: list[dict] = []
    errors: list[str] = []
    checked = 0
    for i in range(0, min(len(order), max_checked), 3):
        batch = order[i : i + 3]
        scenes = await asyncio.gather(*(scene(client, d, groups[d], feature) for d in batch), return_exceptions=True)
        checked += len(batch)
        for day, result in zip(batch, scenes, strict=True):
            if isinstance(result, httpx.HTTPError):
                logger.warning("Image of %s not read: %s", day, short_error(result))
                errors.append(short_error(result))
            elif isinstance(result, BaseException):
                raise result
            elif result and result["usable"]:
                usable.append(result)
        if len(usable) >= max_scenes:
            break
    if target is not None:
        usable.sort(key=lambda s: abs((Date.fromisoformat(s["date"]) - target).days))
    else:
        usable.sort(key=lambda s: s["date"])
    return usable[:max_scenes], checked, errors


async def same_season_scenes(client: httpx.AsyncClient, feature: dict, day: Date) -> tuple[list[dict], list[str]]:
    """Clear scenes from the same weeks as `day` in the BASELINE_YEARS years before it, oldest first, and errors."""
    middles = [day - timedelta(days=round(365.25 * years)) for years in range(BASELINE_YEARS, 0, -1)]
    span = timedelta(days=SEASON_DAYS)
    found = await asyncio.gather(
        *(usable_scenes(client, feature, m - span, m + span, SCENES_PER_YEAR, target=m) for m in middles)
    )
    scenes = sorted((s for usable, _, _ in found for s in usable), key=lambda s: s["date"])
    return scenes, [error for _, _, errors in found for error in errors]


def full_view(scenes: list[dict], reference: list[dict]) -> list[dict]:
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
