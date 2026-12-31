"""Official bathing-water classification: Environment Agency in Great Britain, EEA elsewhere in Europe."""

from __future__ import annotations

import asyncio
import math
import re
from datetime import date as Date

import httpx
from common import haversine_km, short_error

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
BATHING_BASIS = (
    "Official classification of designated bathing sites per season (Excellent > Good > Sufficient > Poor), "
    "assessed by the national authority from measured E. coli and intestinal enterococci over four seasons. "
    "It is the site's track record, not a measurement on the visit day."
)

_SAFE_ID = re.compile(r"^[A-Za-z0-9_.-]+$")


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
                "distance_km": round(haversine_km(lat, lon, a["latitude"], a["longitude"]), 2),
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
        "distance_km": round(haversine_km(lat, lon, s_lat, s_lon), 2),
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
            "error": f"Environment Agency bathing-water sites could not be retrieved: {short_error(exc)}",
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


async def official_bathing(client: httpx.AsyncClient, lat: float, lon: float, visit_year: int) -> dict:
    """Nearest designated bathing sites and their classification: Environment Agency in Great Britain,
    EEA elsewhere in Europe. Never raises."""
    if _in_great_britain(lat, lon):
        return await _official_bathing_uk(client, lat, lon)
    try:
        sites = await asyncio.wait_for(_eea_sites(client, lat, lon), EEA_TIMEOUT_S)
    except Exception as exc:
        return {"error": f"EEA bathing-water sites could not be retrieved: {short_error(exc)}", "source": EEA_SOURCE}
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


def bathing_findings(official: dict) -> list[str]:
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
