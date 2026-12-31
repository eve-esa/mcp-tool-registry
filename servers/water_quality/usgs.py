"""Measured water data in the USA: daily values of USGS monitoring stations."""

from __future__ import annotations

import asyncio
import math
import os
from datetime import date as Date
from datetime import timedelta

import httpx
from common import haversine_km, short_error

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
# USGS parameter code -> name
USGS_PARAMETERS = {
    "00010": "water_temperature",
    "00300": "dissolved_oxygen",
    "00400": "ph",
    "63680": "turbidity",
    "32316": "chlorophyll_a",
}
# Daily statistics, the preferred one first: it decides when a station reports several for the same day.
USGS_STATISTICS = {"00003": "mean", "00008": "median", "00001": "maximum", "00002": "minimum"}
# south, north, west, east: lower 48, Alaska, Hawaii, Puerto Rico
USGS_BOXES = (
    (24.4, 49.6, -125.0, -66.9),
    (54.0, 71.5, -170.0, -130.0),
    (18.5, 22.5, -161.0, -154.5),
    (17.8, 18.6, -67.4, -65.2),
)
USGS_BASIS = (
    "Daily values measured by USGS sensors and samplers at monitoring stations (often on rivers, not at the "
    "swimming spot). Each one is the newest value up to the end of the window, with its own date and daily "
    "statistic (mean, median, maximum or minimum). Provisional values may change. These are measurements of the "
    "water, not a bathing-water classification: the USA has no equivalent official grade, and bacteria are not "
    "included."
)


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
    """Per station, the newest value of each parameter within the radius, with the preferred statistic of that day."""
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
            dist = haversine_km(lat, lon, float(coords[1]), float(coords[0]))
        except (KeyError, TypeError, ValueError):
            continue
        if dist > USGS_RADIUS_KM:
            continue
        stat = str(props.get("statistic_id"))
        order = list(USGS_STATISTICS)
        newness = (day, -order.index(stat) if stat in order else -len(order))
        entry = stations.setdefault(station, {"station": station, "distance_km": round(dist, 2), "measurements": {}})
        current = entry["measurements"].get(name)
        if current is None or newness > current["_newness"]:
            entry["measurements"][name] = {
                "value": value,
                "unit": str(props.get("unit_of_measure") or "").lstrip("_"),
                "date": day,
                "statistic": USGS_STATISTICS.get(stat, f"USGS statistic {stat}"),
                "approval_status": props.get("approval_status"),
                "_newness": newness,
            }
    return stations


async def field_measurements(client: httpx.AsyncClient, lat: float, lon: float, day: Date) -> dict | None:
    """Newest USGS daily values up to `day` near a point in the USA. None outside the USA. Never raises."""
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
        return {"error": f"USGS measurements could not be retrieved: {short_error(exc)}", "source": USGS_SOURCE}
    stations = _usgs_pick([f for feats in results for f in feats], lat, lon)
    ordered = sorted(stations.values(), key=lambda s: (-len(s["measurements"]), s["distance_km"]))
    ordered = sorted(ordered[: USGS_MAX_STATIONS * 2], key=lambda s: s["distance_km"])[:USGS_MAX_STATIONS]
    for s in ordered:
        s["profile_link"] = f"https://waterdata.usgs.gov/monitoring-location/{s['station']}/"
        for m in s["measurements"].values():
            m.pop("_newness", None)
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


def field_findings(field: dict | None) -> list[str]:
    if not field or "error" in field:
        return ["USGS field measurements could not be retrieved this time."] if field else []
    if not field.get("stations"):
        return [field["note"]]
    s = field["stations"][0]
    end = Date.fromisoformat(field["window"]["to"])

    def when(day: str) -> str:
        days = (end - Date.fromisoformat(day)).days
        return day if days == 0 else f"{day}, {days} day{'s' if days != 1 else ''} before {end}"

    parts = [
        f"{name.replace('_', ' ')} {m['value']:g} {m['unit']} (daily {m['statistic']}, {when(m['date'])}, "
        f"{str(m['approval_status']).lower()})"
        for name, m in s["measurements"].items()
    ]
    return [
        f"USGS station {s['station']} ({s['distance_km']} km away) measured: {'; '.join(parts)}. "
        "Station data describe the water at the station, not necessarily at the swimming spot."
    ]
