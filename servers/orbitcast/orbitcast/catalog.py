"""
The satellite catalogue: decides which satellites OrbitCast forecasts and describes each one's sensor (swath,
optical or SAR, repeat cycle) and download delay. Sentinel-1/2 units are taken from ESA's plan pages, Landsat 8/9
is built in. The result lives in ACTIVE (name -> mission), SENSORS and LATENCY_H, which are changed in place so
every module sees the current catalogue.

A tool call can also define satellites that are not in the catalogue (the `satellites` argument). Those exist for
that call only: they are kept in a context variable layered over ACTIVE, SENSORS and LATENCY_H, so they are never
saved and never seen by another call.

    refresh_catalog     rebuild ACTIVE: Sentinels with a plan ending less than 14 days ago (built-in list if ESA's
                        plan list is unavailable), plus Landsat, filtered by ORBITCAST_SATELLITES. The plan lists
                        are normally the copy saved in the image (plans.py), so this needs no download
    ensure_catalog      build the catalogue at the first call and again once it is 6 h old (15 min when it fell
                        back to the built-in list); every tool call goes through it
    mission_satellites  check mission codes ('S1', 'S2', ...) and return the satellite names of those missions
    source_of           where a satellite comes from (ESA plans, built-in or fallback), for list_eo_satellites
    select_satellites   (missions, satellite names) for a tool call: the given satellites, else the missions'
    call_satellites     context manager: register the satellites defined in a call, yield the satellite names
    call_tles           TLE lines of the satellites defined in the current call
    available_utc       expected download time: acquisition + the mission's latency (24 h by default)
"""

import contextlib
import datetime as dt
import os
import re
import threading
import time
from collections.abc import Iterator, MutableMapping
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any

from .geo import UTC, _ground_offset_km, _iso

# Satellites defined by the current tool call: {"ACTIVE": {...}, "SENSORS": {...}, "LATENCY_H": {...},
# "TLES": {...}, "NOTES": {...}, "ORIGINS": {...}, "CEOS": {...}}. None outside a call_satellites() block.
_CALL: ContextVar[dict[str, Any] | None] = ContextVar("orbitcast_call_satellites", default=None)


class _Layered(MutableMapping):
    """
    A shared catalogue dict with the current call's satellites layered on top (read-only layer).

    Reads see both; writes, deletes and clear() change only the shared dict.
    """

    def __init__(self, layer: str, base: dict[str, Any]) -> None:
        self._layer_name, self._base = layer, base

    def _layer(self) -> dict[str, Any]:
        return (_CALL.get() or {}).get(self._layer_name, {})

    def __getitem__(self, key: str) -> Any:
        layer = self._layer()
        return layer[key] if key in layer else self._base[key]

    def __iter__(self) -> Iterator[str]:
        layer = self._layer()
        yield from self._base
        yield from (key for key in layer if key not in self._base)

    def __len__(self) -> int:
        return len(self._base.keys() | self._layer().keys())

    def __setitem__(self, key: str, value: Any) -> None:
        self._base[key] = value

    def __delitem__(self, key: str) -> None:
        del self._base[key]

    def clear(self) -> None:
        self._base.clear()

    def replace_all(self, new: dict[str, Any]) -> None:
        """Swap the shared dict for `new` in one step, so a call running meanwhile sees the old or the new one."""
        self._base = dict(new)

    def __repr__(self) -> str:
        return repr(dict(self))


# Swath = signed cross-track offsets in km (positive = right of flight direction).
SENSORS: MutableMapping[str, dict[str, Any]] = _Layered("SENSORS", {
    # Sentinel-1 IW is right-looking: incidence 29.1-46.0 deg at ~693 km  ->  ~345-617 km right of the track
    "S1": {"sensor": "C-SAR IW", "near_km": _ground_offset_km(693, 29.1), "far_km": _ground_offset_km(693, 46.0),
           "repeat_days": 12, "optical": False, "descending_only": False},
    "S2": {"sensor": "MSI", "near_km": -145.0, "far_km": 145.0, "repeat_days": 10, "optical": True,
           "descending_only": True},
    "LANDSAT": {"sensor": "OLI/TIRS", "near_km": -92.5, "far_km": 92.5, "repeat_days": 16, "optical": True,
                "descending_only": True},
})


# Delay between acquisition and the product being available for download, in hours.
# 24 h is the value for Sentinel-1/2 and is assumed for Landsat.
# Override with ORBITCAST_LATENCY_H, e.g. "S1=12,S2=24,LANDSAT=24".
LATENCY_H: MutableMapping[str, float] = _Layered("LATENCY_H", {"S1": 24.0, "S2": 24.0, "LANDSAT": 24.0})

# Check if any custom latency is defined
for _latency_setting in filter(None, os.getenv("ORBITCAST_LATENCY_H", "").split(",")):
    _latency_mission, _latency_hours = _latency_setting.split("=")
    LATENCY_H[_latency_mission.strip().upper()] = float(_latency_hours)


def available_utc(mission: str, acquired: dt.datetime) -> dt.datetime:
    """
    Expected download time: acquisition + the mission's typical latency (24 h by default).

    Args:
        mission: mission code, e.g. 'S1'.
        acquired: acquisition time.
    """
    return acquired + dt.timedelta(hours=LATENCY_H.get(mission, 24.0))


# ---------- Satellites to be considered ----------
# Sentinel-1/2 satellites are obtained from ESA's acquisition-plan pages.
# ESA_FALLBACK is only used when ESA's pages cannot be reached.
ESA_FALLBACK: dict[str, str] = {"SENTINEL-1C": "S1", "SENTINEL-1D": "S1", "SENTINEL-2A": "S2", "SENTINEL-2B": "S2",
                                "SENTINEL-2C": "S2"}
OTHER_BUILTIN: dict[str, str] = {"LANDSAT 8": "LANDSAT", "LANDSAT 9": "LANDSAT"}
# Fields that define a satellite's orbit or swath: an object with none of them only names a satellite.
DEFINITION_FIELDS = ("norad_id", "tle_line1", "tle_line2", "swath_km", "near_km", "far_km", "instrument")
RESERVED_MISSIONS: set[str] = {"S1", "S2", "LANDSAT"}  # a satellite defined in a call cannot use these

# Satellite name -> mission. refresh_catalog() swaps in the new catalogue, so every function sees the current one.
ACTIVE: MutableMapping[str, str] = _Layered("ACTIVE", {**ESA_FALLBACK, **OTHER_BUILTIN})
CATALOG_INFO: dict[str, Any] = {"esa_source": "built-in fallback (not refreshed yet)",
                                "esa_satellites": sorted(ESA_FALLBACK)}
CATALOG_MAX_AGE_S = 6 * 3600       # the catalogue is rebuilt once it is this old
CATALOG_FALLBACK_AGE_S = 15 * 60   # ... or this old, when ESA's plan list was unavailable
_catalog_expires = 0.0             # time.time() after which ensure_catalog rebuilds it
_catalog_lock = threading.Lock()


# ---------- Rebuild catalogue with updated one ----------
def refresh_catalog(max_age_days: float = 14) -> dict[str, str]:
    """
    Rebuild ACTIVE: Sentinels with a recent ESA plan, plus Landsat.

    Falls back to ESA_FALLBACK per mission if ESA is unreachable. Returns a copy of ACTIVE.

    Args:
        max_age_days: a Sentinel counts if its newest plan is current or ended less than this many days ago.
    """
    from .plans import (
        plan_index,  # here, not at module level: plans imports the catalogue
    )

    now = dt.datetime.now(UTC)
    esa_satellites: dict[str, str] = {}  # satellite name -> mission
    esa_status: dict[str, str] = {}  # mission -> where its satellite list came from
    esa_copies: dict[str, dict[str, str]] = {}  # mission -> copy of ESA's plan list read (image or download, date)
    for mission in ("S1", "S2"):
        try:  # Get the list of plan files from ESA's webpage
            plan_files, index_info = plan_index(mission)
            recent_satellites = {plan["satellite"] for plan in plan_files
                                 if plan["stop"] >= now - dt.timedelta(days=max_age_days)}
            esa_satellites.update(dict.fromkeys(recent_satellites, mission))
            esa_status[mission] = f"ESA plans ({index_info['index_status']})"
            if "copy" in index_info:
                esa_copies[mission] = {"copy": index_info["copy"], "as_of_utc": index_info["as_of_utc"]}

        except Exception as ex:  # Fallback when the download fails
            esa_satellites.update({sat_name: fallback_mission for sat_name, fallback_mission in ESA_FALLBACK.items()
                                   if fallback_mission == mission})
            esa_status[mission] = f"built-in fallback (ESA unreachable: {type(ex).__name__})"

    new_catalogue: dict[str, str] = {**esa_satellites, **OTHER_BUILTIN}

    # Limit the satellites to the ones defined by ORBITCAST_SATELLITES
    allowed_names = [sat_name.strip().upper() for sat_name in os.getenv("ORBITCAST_SATELLITES", "").split(",")
                     if sat_name.strip()]
    if allowed_names:
        new_catalogue = {sat_name: sat_mission for sat_name, sat_mission in new_catalogue.items()
                         if sat_name in allowed_names}

    global _catalog_expires
    ACTIVE.replace_all(new_catalogue)
    CATALOG_INFO.update(esa_source=esa_status, esa_copies=esa_copies, esa_satellites=sorted(esa_satellites),
                        refreshed_utc=_iso(now))
    fell_back = any(status.startswith("built-in fallback") for status in esa_status.values())
    _catalog_expires = time.time() + (CATALOG_FALLBACK_AGE_S if fell_back else CATALOG_MAX_AGE_S)
    return dict(ACTIVE)


def ensure_catalog() -> None:
    """
    Build the catalogue if it was never built or has expired (6 h; 15 min after falling back to the built-in
    list). While another call is rebuilding it, the current one is used.
    """
    if time.time() < _catalog_expires or not _catalog_lock.acquire(blocking=False):
        return
    try:
        if time.time() >= _catalog_expires:
            refresh_catalog()
    finally:
        _catalog_lock.release()


# ---------- Using the catalogue ----------
def mission_satellites(missions: list[str] | None = None,
                       default: tuple[str, ...] = ("S1", "S2", "LANDSAT")) -> tuple[list[str], list[str]]:
    """
    Validate mission codes and return (missions, satellite names). ValueError lists the available ones.

    Args:
        missions: mission codes such as ['S1', 'LANDSAT']; empty uses `default`.
        default: missions used when none are given.
    """
    requested_missions = [mission.upper().strip() for mission in (missions or default)]
    known_missions = sorted(set(ACTIVE.values()))
    unknown_missions = [mission for mission in requested_missions if mission not in known_missions]
    if unknown_missions:
        raise ValueError(f"Unknown missions {unknown_missions}. Available: {known_missions}.")
    return requested_missions, [sat_name for sat_name, sat_mission in ACTIVE.items()
                                if sat_mission in requested_missions]


def source_of(name: str) -> str:
    """
    Where a satellite comes from: ESA plans, built-in, or fallback.

    Args:
        name: satellite name, e.g. 'SENTINEL-2B'.
    """
    if name in OTHER_BUILTIN:
        return "built-in (no ESA plan)"
    mission = ACTIVE.get(name)
    esa_source = CATALOG_INFO.get("esa_source")  # a plain string until ESA's pages are first read
    if "fallback" in str(esa_source.get(mission, "fallback") if isinstance(esa_source, dict) else esa_source):
        return "built-in fallback (ESA unreachable)"
    return "ESA acquisition plans"


def select_satellites(missions: list[str] | None = None,
                      satellite_names: list[str] | None = None) -> tuple[list[str], list[str]]:
    """
    (missions, satellite names) for a tool call: the satellites of `missions` plus the given satellites. Given
    satellites without missions mean only those; neither means the default missions. ValueError lists the
    available ones.

    Args:
        missions: mission codes, e.g. ['S1', 'S2'].
        satellite_names: satellite names, e.g. ['SENTINEL-1C'].
    """
    if not satellite_names:
        return mission_satellites(missions)
    names = list(dict.fromkeys(sat_name.upper().strip() for sat_name in satellite_names))
    unknown = [sat_name for sat_name in names if sat_name not in ACTIVE]
    if unknown:
        raise ValueError(f"Unknown satellites {unknown}. Catalogue satellites: {sorted(ACTIVE)}; others are "
                         "defined as objects in satellites.")
    if missions:  # both given: they add up
        names = list(dict.fromkeys(mission_satellites(missions)[1] + names))
    return sorted({ACTIVE[sat_name] for sat_name in names}), names


def call_notes() -> list[dict[str, str]]:
    """Where the orbit of each satellite defined in the current call comes from, with any name mismatch."""
    return list((_CALL.get() or {}).get("NOTES", {}).values())


def name_key(name: str) -> str:
    """Satellite name without case, spaces or punctuation: 'SAOCOM-1A' and 'SAOCOM 1A' give 'SAOCOM1A'."""
    return re.sub(r"[^A-Z0-9]", "", name.upper())


def _same_satellite(name: str, celestrak_name: str) -> bool:
    """Whether a given name and CelesTrak's name look like the same satellite ('SAOCOM-1A' ~ 'SAOCOM 1A')."""
    given, official = name_key(name), name_key(celestrak_name)
    return bool(given and official) and (given in official or official in given)


def call_origins() -> dict[str, dict[str, Any]]:
    """Source entry of the orbit of each satellite defined in the current call: CelesTrak or the user's TLE lines."""
    return (_CALL.get() or {}).get("ORIGINS", {})


def call_ceos() -> set[str]:
    """Satellites defined in the current call whose swath and sensor type came from the CEOS MIM database."""
    return (_CALL.get() or {}).get("CEOS", set())


def call_tles() -> dict[str, tuple[str, str]]:
    """TLE lines of the satellites defined in the current call: {name: (line1, line2)}."""
    return (_CALL.get() or {}).get("TLES", {})


def _define_satellite(spec: dict[str, Any]) -> tuple[str, str, dict[str, Any], float, tuple[str, str],
                                                    dict[str, str], dict[str, Any], bool]:
    """
    Check a satellite defined in a call and build its catalogue entries. ValueError on invalid input.

    Returns (name, mission, sensor model, latency in hours, TLE lines, note on the orbit's and swath's source,
    source entry of the orbit, whether the swath came from CEOS).

    Args:
        spec: name; optional norad_id or tle_line1 + tle_line2 (else the name is looked up: saved orbits, CEOS
            names, CelesTrak); optional swath_km or near_km + far_km (else from the satellite's CEOS instrument,
            `instrument` or the widest); optional optical, descending_only, latency_h, sensor, mission. No repeat
            cycle: next_revisit_after searches the orbit.
    """
    from skyfield.api import EarthSatellite, load  # local: keeps the catalogue light to import

    from . import ceos  # local: ceos imports the catalogue
    from .orbits import fetch_tle_by_name, fetch_tle_by_norad, norad_of, saved_tle  # local: orbits imports it

    name = str(spec.get("name") or "").upper().strip()
    if not name:
        raise ValueError("A satellite object needs a name, e.g. {'name': 'SENTINEL-3A', 'swath_km': 1270}.")
    if name in ACTIVE:
        raise ValueError(f"{name} is a catalogue satellite: its name alone selects it, and it cannot be "
                         "redefined.")

    # Swath edges in km from the ground track (positive = right of the flight direction), if given.
    near_km, far_km, swath_km = spec.get("near_km"), spec.get("far_km"), spec.get("swath_km") or 0
    if near_km is None and far_km is None:
        if swath_km and not 0 < swath_km <= 3000:
            raise ValueError(f"{name}: swath_km is the full swath width in km, 0-3000, centred on the ground track.")
        if swath_km:
            near_km, far_km = -swath_km / 2, swath_km / 2
    elif near_km is None or far_km is None or not near_km < far_km or max(abs(near_km), abs(far_km)) > 3000:
        raise ValueError(f"{name}: near_km must be smaller than far_km (km from the ground track, positive = right "
                         "of the flight direction), both within +-3000 km.")

    mission = str(spec.get("mission") or name).upper().strip()
    if mission in RESERVED_MISSIONS or mission in ACTIVE.values():
        raise ValueError(f"{name}: mission {mission} is a catalogue mission.")
    latency_h = float(spec.get("latency_h", 24.0))
    if latency_h < 0:
        raise ValueError(f"{name}: latency_h must be >= 0.")

    # Orbit: the TLE lines given in the call, else by NORAD id, else by name (saved orbits, CEOS names, CelesTrak).
    norad_id = int(spec.get("norad_id") or 0)
    line1, line2 = str(spec.get("tle_line1") or "").strip(), str(spec.get("tle_line2") or "").strip()
    if line1 or line2:
        if not (line1.startswith("1 ") and line2.startswith("2 ") and len(line1) >= 69 and len(line2) >= 69):
            raise ValueError(f"{name}: tle_line1/tle_line2 must be the two 69-character TLE lines starting with "
                             "'1 ' and '2 '.")
        note, origin = {"name": name}, {"source": "TLE lines given by the user"}
    elif norad_id > 0:
        by_name = None if saved_tle(norad_id=norad_id) else saved_tle(name=name)
        if by_name:  # a NORAD id not among the saved active satellites, but the name is: the id was likely wrong
            saved_name, line1, line2, origin = by_name
            note = {"name": name, "orbit": f"NORAD {norad_of(line1)}: {saved_name} (found by name)",
                    "warning": f"NORAD {norad_id} is not among the active satellites; the satellite named {name} "
                               f"is NORAD {norad_of(line1)} and was used."}
        else:
            celestrak_name, line1, line2, origin = fetch_tle_by_norad(norad_id)
            note = {"name": name, "orbit": f"NORAD {norad_id}: {celestrak_name}"}
            if not _same_satellite(name, celestrak_name):
                note["warning"] = (f"NORAD {norad_id} is {celestrak_name}, which does not look like {name}: the "
                                   f"results are for {celestrak_name}.")
    else:
        found = saved_tle(name=name)
        alias_norad = None if found else ceos.norad_for_name(name)
        if alias_norad:  # a name CEOS knows, e.g. 'RADARSAT Constellation Mission 1' for RCM 1
            with contextlib.suppress(ValueError):  # no orbit for that id: look the name up below
                found = fetch_tle_by_norad(alias_norad)
        sat_name, line1, line2, origin = found or fetch_tle_by_name(name)
        note = {"name": name, "orbit": f"NORAD {norad_of(line1)}: {sat_name} (found by name)"}
    orbit = EarthSatellite(line1, line2, name, load.timescale(builtin=True))  # raises if the TLE cannot be read
    if "orbit" not in note:
        note["orbit"] = f"TLE given in the call, epoch {orbit.epoch.utc_strftime('%Y-%m-%d')}"
        origin["as_of_utc"] = orbit.epoch.utc_strftime("%Y-%m-%dT%H:%M:%SZ")  # the user's lines: their epoch

    # Swath and sensor type: as given, else from the satellite's CEOS instrument.
    optical, from_ceos, instrument = spec.get("optical"), near_km is None, str(spec.get("instrument") or "")
    if near_km is None:
        try:
            near_km, far_km, ceos_optical, note["sensor"] = ceos.sensor_defaults(norad_of(line1), line2,
                                                                                  instrument, name)
        except ValueError as ex:
            raise ValueError(f"{name}: {ex}") from ex
        optical = ceos_optical if optical is None else optical
    elif optical is None:  # swath given, sensor type not: from CEOS when it knows the instrument
        with contextlib.suppress(ValueError):
            optical = ceos.sensor_defaults(norad_of(line1), line2, instrument, name)[2]
            from_ceos = True
            note["sensor"] = f"{'optical' if optical else 'radar'}: sensor type from CEOS, swath given in the call"
    sensor_model = {"sensor": spec.get("sensor") or spec.get("instrument") or "user-defined",
                    "near_km": float(near_km), "far_km": float(far_km), "repeat_days": 0,
                    "optical": True if optical is None else bool(optical),
                    "descending_only": bool(spec.get("descending_only", False))}
    return name, mission, sensor_model, latency_h, (line1, line2), note, origin, from_ceos


@contextmanager
def call_satellites(entries: list[str | dict[str, Any]] | None) -> Iterator[list[str] | None]:
    """
    Make the satellites defined in one tool call available for that call only; yield the satellite names.

    Yields None when `entries` is empty (the tool then uses its missions). Raises ValueError on an unknown name
    or an invalid definition.

    Args:
        entries: catalogue names ('SENTINEL-1C') and/or satellite definitions (dicts, see _define_satellite).
    """
    if not entries:
        yield None
        return
    layer: dict[str, Any] = {"ACTIVE": {}, "SENSORS": {}, "LATENCY_H": {}, "TLES": {}, "NOTES": {}, "ORIGINS": {},
                             "CEOS": set()}
    names = []
    catalogue_keys = {name_key(sat_name): sat_name for sat_name in ACTIVE}
    for entry in entries:
        if isinstance(entry, dict) and not any(entry.get(field) for field in DEFINITION_FIELDS) and (
                name_key(str(entry.get("name") or "")) in catalogue_keys  # a catalogue satellite's settings are fixed
                or (entry.get("optical") is None and not entry.get("descending_only")
                    and entry.get("latency_h") in (None, 24, 24.0))):
            entry = str(entry.get("name") or "")  # {"name": ...} alone: a name, like a plain string
        if isinstance(entry, str):
            if name_key(entry) in catalogue_keys:  # 'Sentinel 1C' is the catalogue's SENTINEL-1C
                names.append(catalogue_keys[name_key(entry)])
                continue
            entry = {"name": entry}  # any other satellite: its orbit and swath are looked up
        name, mission, sensor_model, latency_h, tle, note, origin, from_ceos = _define_satellite(entry)
        if name in layer["ACTIVE"]:
            raise ValueError(f"{name} is defined twice.")
        if layer["SENSORS"].get(mission, sensor_model) != sensor_model:
            raise ValueError(f"Satellites of mission {mission} must share the same sensor model.")
        layer["ACTIVE"][name], layer["SENSORS"][mission] = mission, sensor_model
        layer["LATENCY_H"][mission], layer["TLES"][name], layer["NOTES"][name] = latency_h, tle, note
        layer["ORIGINS"][name] = origin
        if from_ceos:
            layer["CEOS"].add(name)
        names.append(name)
    token = _CALL.set(layer)
    try:
        yield select_satellites(None, names)[1]
    finally:
        _CALL.reset(token)
