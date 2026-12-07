"""
Satellite facts from the CEOS MIM database (CC BY 4.0, https://database.eohandbook.com), saved in
data/ceos_missions.json: names, NORAD ids, status and each imaging instrument's swath (radar: look side and
incidence angles). Committed to the repository; rewrite it with python -m orbitcast.ceos.

    refresh            download the missions that have a NORAD id from https://ceos-capabilities.org/api
    find               search names, other names and NORAD ids in CEOS and in the saved orbits (find_satellite)
    norad_for_name     NORAD id of the mission CEOS lists under a name or other name
    sensor_defaults    swath and sensor type of a satellite's instrument, for satellites defined by name only
"""

import datetime as dt
import difflib
import functools
import json
import math
import sys
import time
from pathlib import Path
from typing import Any

import httpx

from .catalog import ACTIVE, name_key
from .config import UA

CEOS_API = "https://ceos-capabilities.org/api"
CEOS_FILE = Path(__file__).resolve().parent / "data" / "ceos_missions.json"
ATTRIBUTION = "CEOS MIM Database, https://database.eohandbook.com (CC BY 4.0)"
RADAR_TYPES = {"Imaging microwave radars"}
OPTICAL_TYPES = {"Imaging multi-spectral radiometers (vis/IR)", "High resolution optical imagers",
                 "Hyperspectral imagers", "Ocean colour instruments"}
EARTH_RADIUS_KM = 6371.0
MU_KM3_S2 = 398600.4418  # Earth's gravitational parameter
MAX_MATCHES = 10


# ---------- Download (python -m orbitcast.ceos) ----------
def _imaging_instrument(record: dict[str, Any], sar: dict[str, Any] | None) -> dict[str, Any] | None:
    """
    The fields OrbitCast uses of one CEOS instrument, or None if it does not image the ground.

    Args:
        record: the instrument from /instruments.
        sar: its /instrument/{id}/sar-parameters answer (radar only), or None.
    """
    types = set(str(record.get("instrument_types") or "").split("|"))
    if not types & (RADAR_TYPES | OPTICAL_TYPES):
        return None
    entry = {"name": record.get("name_short") or record.get("name_abbr"),
             "type": "radar" if types & RADAR_TYPES else "optical",
             "swath_km": record.get("swath_width_max"), "resolution_m": record.get("spatial_resolution_best")}
    if sar:
        parameters = sar.get("sar_parameters") or {}
        angles = [(mode.get("incidence_angle_min_deg"), mode.get("incidence_angle_max_deg"))
                  for mode in sar.get("imaging_modes") or []]
        angles = [(low, high) for low, high in angles if low is not None and high is not None]
        if angles:
            entry["incidence_deg"] = [min(low for low, _ in angles), max(high for _, high in angles)]
        nominal = str(parameters.get("look_direction_nominal") or parameters.get("look_direction") or "")
        entry["look"] = "left" if nominal.lower() == "left" else "right"
    return {key: value for key, value in entry.items() if value is not None}


def refresh(path: Path = CEOS_FILE) -> int:
    """
    Download the CEOS missions that have a NORAD id, with their imaging instruments, and write `path`.

    Four bulk requests, then one per radar instrument (look side, incidence angles). Returns the mission count.

    Args:
        path: the file to write.
    """
    with httpx.Client(timeout=httpx.Timeout(120, connect=20), headers=UA, base_url=CEOS_API) as http:
        def get(route: str, **params: Any) -> Any:
            response = http.get(route, params=params)
            response.raise_for_status()
            return response.json()

        meta = get("/meta")
        listing = get("/missions")  # no limit: the whole list
        if listing.get("pagination", {}).get("has_more"):
            raise RuntimeError("CEOS returned the missions in pages; refresh() reads only one.")
        missions = [m for m in listing["missions"] if m.get("norad_id")]
        instruments = {i["instrument_id"]: i for i in get("/instruments")["instruments"]}
        pairs: dict[int, list[int]] = {}
        for pair in get("/combinations")["combinations"]:
            pairs.setdefault(pair["mission_id"], []).append(pair["instrument_id"])
        kept_ids = {i for m in missions for i in pairs.get(m["mission_id"], [])}
        sar = {}
        for instrument_id in sorted(kept_ids):
            types = str(instruments.get(instrument_id, {}).get("instrument_types") or "")
            if any(radar in types for radar in RADAR_TYPES):
                sar[instrument_id] = get(f"/instrument/{instrument_id}/sar-parameters")
                time.sleep(0.2)  # a beta API: no bursts

    rows = []
    for mission in sorted(missions, key=lambda m: m["mission_acronym"]):
        imaging = [_imaging_instrument(instruments[i], sar.get(i)) for i in pairs.get(mission["mission_id"], [])
                   if i in instruments]
        rows.append({key: value for key, value in {
            "mission": mission["mission_acronym"], "full_name": mission.get("full_name"),
            "aka": mission.get("aka") or [], "norad_id": int(mission["norad_id"]), "status": mission.get("status"),
            "agency": mission.get("lead_agency"), "orbit_sense": mission.get("orbit_sense") or None,
            "instruments": [entry for entry in imaging if entry]}.items() if value not in (None, "", [])})
    path.write_text(json.dumps({
        "attribution": ATTRIBUTION, "source": CEOS_API, "registry_as_of": meta.get("as_of"),
        "downloaded_utc": dt.datetime.now(dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ"), "missions": rows},
        indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
    return len(rows)


# ---------- Reading ----------
@functools.cache
def _missions() -> tuple[dict[str, Any], ...]:
    """The saved CEOS missions; empty if the file is missing (OrbitCast then works without CEOS facts)."""
    try:
        return tuple(json.loads(CEOS_FILE.read_text(encoding="utf-8"))["missions"])
    except (OSError, ValueError, KeyError):
        return ()


def _names(mission: dict[str, Any]) -> list[str]:
    """Every name CEOS gives a mission: acronym, full name and other names."""
    return [mission["mission"], mission.get("full_name") or "", *mission.get("aka", [])]


def mission_by_norad(norad_id: int) -> dict[str, Any] | None:
    """The CEOS mission with this NORAD id, or None."""
    return next((m for m in _missions() if m["norad_id"] == norad_id), None)


def norad_for_name(name: str) -> int | None:
    """
    NORAD id of the mission CEOS lists under `name` (acronym, full name or other name), or None.

    Names are compared without case, spaces or punctuation ('RADARSAT Constellation Mission 1' = 'RADARSAT
    CONSTELLATION MISSION-1'). None when no mission or several missions match.

    Args:
        name: satellite name.
    """
    wanted = name_key(name)
    found = {m["norad_id"] for m in _missions() if wanted and wanted in map(name_key, _names(m))}
    return found.pop() if len(found) == 1 else None


def altitude_km(line2: str) -> float:
    """Mean altitude of an orbit from the mean motion in TLE line 2 (revolutions per day)."""
    radians_per_s = float(line2[52:63]) * 2 * math.pi / 86400
    return (MU_KM3_S2 / radians_per_s**2) ** (1 / 3) - EARTH_RADIUS_KM


def ground_range_km(incidence_deg: float, altitude: float) -> float:
    """
    Ground distance from the track to where a side-looking radar sees the surface at this incidence angle.

    Args:
        incidence_deg: incidence angle at the ground, degrees.
        altitude: satellite altitude, km.
    """
    incidence = math.radians(incidence_deg)
    look = math.asin(EARTH_RADIUS_KM / (EARTH_RADIUS_KM + altitude) * math.sin(incidence))
    return EARTH_RADIUS_KM * (incidence - look)


def _geometry(instrument: dict[str, Any], altitude: float | None) -> tuple[float, float, str] | None:
    """
    (near_km, far_km, description) of an instrument, or None without a swath.

    Radar with incidence angles: the band it can reach on its nominal side. Otherwise the swath, centred.

    Args:
        instrument: an instrument of the CEOS file.
        altitude: satellite altitude in km, needed for the radar band.
    """
    swath = instrument.get("swath_km")
    if instrument["type"] == "radar" and instrument.get("incidence_deg") and altitude:
        low, high = instrument["incidence_deg"]
        near, far = ground_range_km(low, altitude), ground_range_km(high, altitude)
        if instrument.get("look") == "left":
            near, far = -far, -near
        side = "left" if near < 0 else "right"
        closest, farthest = sorted((abs(near), abs(far)))
        text = (f"{instrument['name']}: radar, reaches {closest:.0f}-{farthest:.0f} km {side} of the track "
                f"(incidence {low:g}-{high:g} deg)" + (f"; one image covers up to {swath:g} km" if swath else ""))
        return near, far, text
    if swath and instrument["type"] == "radar":
        return -swath / 2, swath / 2, (f"{instrument['name']}: radar, {swath:g} km swath taken as centred on the "
                                       "track, as CEOS gives no incidence angles; a side-looking radar is not "
                                       "centred, so give near_km/far_km if you know them")
    if swath:
        return -swath / 2, swath / 2, f"{instrument['name']}: optical, {swath:g} km swath centred on the track"
    return None


def sensor_defaults(norad_id: int, line2: str, instrument: str = "") -> tuple[float, float, bool, str]:
    """
    (near_km, far_km, optical, description) for a satellite defined without a swath, from its CEOS instrument.

    The named instrument, else the one reaching widest, preferring a radar whose incidence angles are known. ValueError, saying what to give, when CEOS has no
    instrument with a swath for this satellite.

    Args:
        norad_id: the satellite's NORAD id (from its orbit).
        line2: TLE line 2, for the altitude.
        instrument: instrument name to use, e.g. 'LISS-IV'; empty = the widest.
    """
    mission = mission_by_norad(norad_id)
    if not mission:
        raise ValueError("OrbitCast has no instrument data for it: give swath_km (and optical: false for radar).")
    candidates = mission.get("instruments", [])
    if instrument:
        candidates = [i for i in candidates if name_key(instrument) in name_key(i["name"])]
        if not candidates:
            raise ValueError(f"{mission['mission']} has no instrument {instrument!r}; its imaging instruments: "
                             f"{[i['name'] for i in mission.get('instruments', [])]}.")
    shapes = [(shape, i) for i in candidates if (shape := _geometry(i, altitude_km(line2)))]
    if not shapes:
        names = [i["name"] for i in mission.get("instruments", [])] or "none listed"
        raise ValueError(f"CEOS gives no swath for {mission['mission']}'s imaging instruments ({names}): give "
                         "swath_km; for a satellite that tilts to its target, the width it can reach.")
    def rank(item: tuple[tuple[float, float, str], dict[str, Any]]) -> tuple[bool, float]:
        (near_km, far_km, _), inst = item
        return inst["type"] != "radar" or bool(inst.get("incidence_deg")), far_km - near_km

    (near, far, text), chosen = max(shapes, key=rank)
    others = [i["name"] + (f" {i['swath_km']:g} km" if i.get("swath_km") else "")
              for i in mission.get("instruments", []) if i is not chosen]
    if others:
        text += f"; other instruments: {', '.join(others)} (pass instrument to use one)"
    return near, far, chosen["type"] == "optical", text + " [CEOS]"


# ---------- Search (find_satellite tool) ----------
def _score(query_key: str, names: list[str]) -> int | None:
    """
    0 exact, 1 starts with the query, 2 contains it, 3 the query contains the name (4+ characters with a digit:
    'RADARSAT Constellation Mission RCM-1' finds 'RCM 1', not 'STELLA'); None when no name matches.
    """
    keys = [name_key(n) for n in names if n]
    for score, test in enumerate((str.__eq__, str.startswith, str.__contains__)):
        if any(test(key, query_key) for key in keys):
            return score
    return 3 if any(len(key) >= 4 and any(c.isdigit() for c in key) and key in query_key for key in keys) else None


def find(query: str) -> dict[str, Any]:
    """
    Satellites matching a name, other name or NORAD id, in CEOS and in the saved orbits (find_satellite tool).

    Each match gives the name to pass in `satellites`, the NORAD id, whether the orbit is saved, and the imaging
    instruments with their swath.

    Args:
        query: a name or part of one ('RADARSAT', 'KOMPSAT-3A') or a NORAD id ('44322').
    """
    from .orbits import load_tles, norad_of  # local: orbits imports the catalogue

    query = query.strip()
    query_key = name_key(query)
    if not query_key:
        raise ValueError("Give a satellite name or NORAD id.")
    try:
        saved = {norad_of(line1): (sat_name, line2) for sat_name, (line1, line2) in load_tles()[0].items()}
    except Exception:  # no orbit data at all: CEOS facts only
        saved = {}

    scored: dict[int, int] = {}
    for mission in _missions():
        score = 0 if query.isdigit() and int(query) == mission["norad_id"] else (
            None if query.isdigit() else _score(query_key, _names(mission)))
        if score is not None:
            scored[mission["norad_id"]] = score
    for norad_id, (sat_name, _) in saved.items():
        score = 0 if query.isdigit() and int(query) == norad_id else (
            None if query.isdigit() or len(query_key) < 3 else _score(query_key, [sat_name]))
        if score is not None:
            scored[norad_id] = min(score, scored.get(norad_id, score))

    def operational(norad_id: int) -> bool:
        mission = mission_by_norad(norad_id)
        return norad_id in saved and (not mission or str(mission.get("status", "")).startswith(("Operational",
                                                                                                "Commissioning")))

    if any(score < 3 for score in scored.values()):  # a name found in the query only when nothing else matched
        scored = {norad_id: score for norad_id, score in scored.items() if score < 3}
    ranked = sorted(scored, key=lambda n: (scored[n], not operational(n), n))[:MAX_MATCHES]
    matches = [_describe(norad_id, saved.get(norad_id)) for norad_id in ranked]
    result: dict[str, Any] = {"matches": matches, "sources": {"names_and_instruments": ATTRIBUTION,
                                                             "orbits": "CelesTrak, saved daily"}}
    if matches:
        result["how_to_use"] = ("Pass the match's name in satellites, e.g. [\"" + matches[0]["name"] + "\"]: the "
                                "swath and sensor type of its widest instrument are filled in. Add an object "
                                "{\"name\": ..., \"instrument\": ...} to use another instrument, or swath_km when "
                                "no swath is listed.")
    else:
        pool = sorted({n for m in _missions() for n in _names(m) if n} | {s for s, _ in saved.values()})
        close = difflib.get_close_matches(query.upper(), [n.upper() for n in pool], n=8, cutoff=0.6)
        result["note"] = (f"No satellite matches {query!r}." + (f" Close names: {close}." if close else "")
                          + " Ask the user for the NORAD id or the TLE lines; do not guess them.")
    return result


def _describe(norad_id: int, saved: tuple[str, str] | None) -> dict[str, Any]:
    """
    One find() match: name to use, NORAD id, orbit, status and imaging instruments.

    Args:
        norad_id: the satellite's NORAD id.
        saved: (name, TLE line 2) in the saved orbits, or None.
    """
    mission = mission_by_norad(norad_id) or {}
    name = saved[0] if saved else mission.get("mission", str(norad_id))
    entry: dict[str, Any] = {"name": name, "norad_id": norad_id}
    if name in ACTIVE:
        entry["catalogue"] = "default satellite: pass its name only; ESA plans apply"
    other_names = [n for n in dict.fromkeys(_names(mission)) if n and name_key(n) != name_key(name)]
    if other_names:
        entry["also_known_as"] = other_names
    if mission.get("status"):
        entry["status"] = mission["status"]
    entry["orbit"] = "saved" if saved else "not saved: looked up on CelesTrak when used"
    altitude = altitude_km(saved[1]) if saved else None
    instruments = []
    for instrument in mission.get("instruments", []):
        shape = _geometry(instrument, altitude)
        instruments.append({"name": instrument["name"], "type": instrument["type"],
                            **({"swath": shape[2].split(": ", 1)[1]} if shape else {"swath": "unknown"}),
                            **({"resolution_m": instrument["resolution_m"]} if instrument.get("resolution_m") else {})})
    entry["instruments"] = instruments or "none known: give swath_km and optical"
    return entry


if __name__ == "__main__":
    print(f"Saved {refresh()} CEOS missions to {CEOS_FILE}.")
    sys.exit(0)
