"""
Orbits: where each satellite will be and which ground it can image. Results here are 'geometric': the satellite
can image the area, but no acquisition is confirmed.

    load_tles                        orbits of all active satellites: the file saved in the image at build time
                                     (orbitcast/snapshot.py) while under 2 days old, else a download (cached 6 h in
                                     CACHE/tles.json), else the newest saved copy, with a warning
    download_orbits                  every active satellite in one request: CelesTrak (CSV, kept as TLE lines), or
                                     SatChecker (IAU CPS) when CelesTrak does not answer
    fetch_tle_by_norad               TLE of one satellite by NORAD id, for satellites defined in a call: from
                                     the load_tles() set if there, else CelesTrak, else SatChecker when CelesTrak
                                     does not answer (cached 6 h in memory)
    satellites                       TLEs -> skyfield EarthSatellite objects for the catalogue; orbits older than
                                     7 days are flagged, older than 14 days are not used

After a failed request, CelesTrak (and SatChecker) is not asked again for 15 minutes, so calls do not keep waiting.
    predict_geometric                overpasses of an AOI: SGP4 positions (60 s screening, 10 s refinement), swath
                                     polygon from the sensor model, % of the AOI covered; optical night and
                                     ascending passes are skipped
    ground_strips                    swath strips over a whole window, for the coverage (reverse) query
"""

import contextlib
import csv
import datetime as dt
import io
import json
import os
import re
import threading
import time
import zipfile
from pathlib import Path
from typing import Any

import httpx
import numpy as np
import skyfield
from sgp4 import exporter, omm
from sgp4.alpha5 import from_alpha5
from sgp4.api import Satrec
from shapely.geometry import Polygon
from shapely.geometry.base import BaseGeometry
from skyfield.api import EarthSatellite, load, wgs84

from .catalog import ACTIVE, LATENCY_H, SENSORS, available_utc, call_origins, call_tles, name_key
from .config import CACHE, MAX_HORIZON_DAYS, UA
from .geo import (
    UTC,
    _iso,
    area_km2,
    bearing_deg,
    cross_track_km,
    destination,
    haversine_km,
    normalize_lon,
    sun_elevation_deg,
    sun_elevation_np,
    view_angles,
)

TS = load.timescale(builtin=True)  # skyfield timescale; builtin leap-second table: no download


# ---------- TLEs ----------
CELESTRAK_GP = "https://celestrak.org/NORAD/elements/gp.php"  # CelesTrak query endpoint for current orbits
CELESTRAK_QUERY = {"GROUP": "active", "FORMAT": "csv"}  # every active satellite, one request
CELESTRAK_TIMEOUT = httpx.Timeout(60, connect=10)  # a server that does not answer fails in 10 s, not 60
TLE_CACHE_TTL_S = 6 * 3600  # TLEs are re-downloaded after 6 h
# Written at image build (python -m orbitcast.snapshot). The daily rebuild keeps it under a day old; older than
# SNAPSHOT_FRESH_S means the rebuilds are failing, so CelesTrak is asked first.
SNAPSHOT_FILE = Path(__file__).resolve().parent / "data" / "orbits_snapshot.json"
SNAPSHOT_FRESH_S = 2 * 86400
RETRY_AFTER_S = 15 * 60  # after a failed CelesTrak (or SatChecker) request, do not ask again for 15 min
# SatChecker (IAU CPS Satellite Checker): the backup when CelesTrak does not answer. Its orbits come from Space-Track
# and CelesTrak. tles-at-epoch without an epoch gives the newest TLE of every object it tracks, in one zipped CSV.
SATCHECKER_SITE = "https://satchecker.cps.iau.org"
SATCHECKER_ALL = f"{SATCHECKER_SITE}/tools/tles-at-epoch/"
SATCHECKER_ONE = f"{SATCHECKER_SITE}/tools/get-nearest-tle/"
SATCHECKER_IDS = f"{SATCHECKER_SITE}/tools/norad-ids-from-name/"
SATCHECKER_NAME = "SatChecker (IAU CPS)"
SATCHECKER_DATA_FROM = {"spacetrack": "Space-Track", "celestrak": "CelesTrak"}  # its data_source values
NOT_SATELLITE = re.compile(r"\bDEB\b|R/B|\bAKM\b|\bPKM\b")  # debris and rocket bodies, not in CelesTrak's set
ORBIT_WARN_AGE_DAYS = 7  # pass times start to drift
ORBIT_MAX_AGE_DAYS = 14  # catalogue orbits older than this are not used
SCREEN_STEP_S = 60  # predict_geometric: coarse time step to find when a satellite is near the AOI
REFINE_STEP_S = 10  # predict_geometric: fine time step around each approach


def _parse_gp_csv(text: str) -> dict[str, tuple[str, str]]:
    """
    Turn CelesTrak's orbit data in CSV into {NAME: (line1, line2)}.

    CelesTrak has no TLE for catalogue numbers above 99999 (objects catalogued since July 2026), only CSV. sgp4
    writes the TLE lines from each row, with such numbers in the Alpha-5 form ('A1287' = 101287), which skyfield
    reads. Rows sgp4 cannot read are skipped. A name already taken by another satellite gets its NORAD id added,
    'NAME [NORAD]', so no satellite is lost.

    Args:
        text: CSV as returned by CelesTrak with FORMAT=csv (a header row, then one row per satellite).
    """
    tles = {}
    for row in csv.DictReader(io.StringIO(text)):
        with contextlib.suppress(KeyError, ValueError):
            satrec = Satrec()
            omm.initialize(satrec, row)
            name = row["OBJECT_NAME"].strip().upper()
            tles[f"{name} [{satrec.satnum}]" if name in tles else name] = exporter.export_tle(satrec)
    return tles


def _parse_satchecker_csv(text: str) -> tuple[dict[str, tuple[str, str]], list[str]]:
    """
    Turn SatChecker's CSV (satellite_name, satellite_id, tle_line1, tle_line2, epoch, date_collected, data_source)
    into ({NAME: (line1, line2)}, the data sources it names).

    Debris and rocket bodies are left out, like CelesTrak's active set; so are rows sgp4 cannot read. Numbers above
    99999 are already in the Alpha-5 form. A name already taken gets its NORAD id added, 'NAME [NORAD]'.

    Args:
        text: the CSV inside SatChecker's tles-at-epoch zip.
    """
    tles, data_from = {}, set()
    for row in csv.DictReader(io.StringIO(text)):
        name = (row.get("satellite_name") or "").strip().upper()
        line1, line2 = (row.get("tle_line1") or "").strip(), (row.get("tle_line2") or "").strip()
        if not name or NOT_SATELLITE.search(name):
            continue
        with contextlib.suppress(ValueError):
            Satrec.twoline2rv(line1, line2)
            tles[f"{name} [{row['satellite_id']}]" if name in tles else name] = (line1, line2)
            data_from.add(SATCHECKER_DATA_FROM.get(row.get("data_source", ""), row.get("data_source", "")))
    return tles, sorted(source for source in data_from if source)


class OrbitSourcesDown(httpx.HTTPError):
    """CelesTrak and SatChecker both failed or wait after a failure; the message says why for each."""


_LAST_FAILURE: dict[str, Any] = {"ts": 0.0, "error": ""}  # last failed CelesTrak request, for RETRY_AFTER_S


def _celestrak_down() -> str:
    """Why CelesTrak is not asked now ('' if it can be): it failed less than RETRY_AFTER_S ago."""
    if time.time() - _LAST_FAILURE["ts"] >= RETRY_AFTER_S:
        return ""
    retry = dt.datetime.fromtimestamp(_LAST_FAILURE["ts"] + RETRY_AFTER_S, UTC).strftime("%H:%M UTC")
    return f"CelesTrak unreachable ({_LAST_FAILURE['error']}); not asked again before {retry}"


def _celestrak_failed(error: Exception) -> str:
    """Record a failed CelesTrak request; returns the error's short form."""
    _LAST_FAILURE.update(ts=time.time(), error=type(error).__name__)
    return _LAST_FAILURE["error"]


_SATCHECKER_FAILURE: dict[str, Any] = {"ts": 0.0, "error": ""}  # last failed SatChecker request, for RETRY_AFTER_S


def _satchecker_down() -> str:
    """Why SatChecker is not asked now ('' if it can be): it failed less than RETRY_AFTER_S ago."""
    if time.time() - _SATCHECKER_FAILURE["ts"] >= RETRY_AFTER_S:
        return ""
    retry = dt.datetime.fromtimestamp(_SATCHECKER_FAILURE["ts"] + RETRY_AFTER_S, UTC).strftime("%H:%M UTC")
    return f"SatChecker unreachable ({_SATCHECKER_FAILURE['error']}); not asked again before {retry}"


def _satchecker_failed(error: Exception) -> str:
    """Record a failed SatChecker request; returns the error's short form."""
    _SATCHECKER_FAILURE.update(ts=time.time(), error=type(error).__name__)
    return _SATCHECKER_FAILURE["error"]


def _satchecker_tle(norad_id: int = 0, name: str = "") -> tuple[str, str, str, dict[str, Any]] | None:
    """
    Newest TLE SatChecker has for one satellite, by NORAD id or exact name (SatChecker matches names exactly,
    without case): (its name, line1, line2, origin), or None if it has none. Used only when CelesTrak does not
    answer. ValueError if SatChecker cannot be reached (then not asked again for RETRY_AFTER_S).

    Args:
        norad_id: NORAD catalogue id; used instead of the name when given.
        name: satellite name, e.g. 'SAOCOM 1-A'.
    """
    if down := _satchecker_down():
        raise ValueError(down)
    try:
        with httpx.Client(timeout=httpx.Timeout(45, connect=10), headers=UA) as http:
            if not norad_id:
                response = http.get(SATCHECKER_IDS, params={"name": name})
                response.raise_for_status()
                ids = {entry["norad_id"] for entry in response.json().get("data", [])}
                if len(ids) != 1:
                    return None
                norad_id = ids.pop()
            julian_day = 2440587.5 + time.time() / 86400
            response = http.get(SATCHECKER_ONE, params={"id": int(norad_id), "id_type": "catalog",
                                                        "epoch": julian_day})
            response.raise_for_status()
            found = [entry for result in response.json() for entry in result.get("orbital_data", [])]
    except (httpx.HTTPError, ValueError, AttributeError, TypeError) as ex:
        raise ValueError(f"SatChecker unreachable ({_satchecker_failed(ex)})") from ex
    if not found:
        return None
    entry = found[0]
    origin = {"source": SATCHECKER_NAME, "url": SATCHECKER_SITE,
              "data_from": SATCHECKER_DATA_FROM.get(entry.get("data_source", ""), entry.get("data_source", "")),
              "as_of_utc": _iso(dt.datetime.now(UTC).replace(microsecond=0)), "copy": "downloaded for this satellite"}
    return entry["satellite_name"].upper(), entry["tle_line1"], entry["tle_line2"], origin


def norad_of(line1: str) -> int:
    """
    NORAD id written in TLE line 1, also in the Alpha-5 form ('A1287' -> 101287).

    Args:
        line1: TLE line 1.
    """
    return from_alpha5(line1[2:7].strip())


# NORAD id / name key -> (fetch time, (name, line1, line2, origin)), in memory
_NORAD_TLES: dict[int, tuple[float, tuple[str, str, str, dict[str, Any]]]] = {}
_NAME_TLES: dict[str, tuple[float, tuple[str, str, str, dict[str, Any]]]] = {}
CELESTRAK_SITE = "https://celestrak.org"


def saved_origin(provenance: dict[str, Any]) -> dict[str, Any]:
    """
    Where the orbits of load_tles() come from, as a source entry: CelesTrak with the download time and where the
    copy is kept (any other file is named as its provenance says).

    Args:
        provenance: load_tles() provenance.
    """
    source = str(provenance.get("tle_source", ""))
    if source.startswith(CELESTRAK_GP):
        origin: dict[str, Any] = {"source": "CelesTrak", "url": CELESTRAK_SITE}
    elif source.startswith(SATCHECKER_SITE):
        origin = {"source": SATCHECKER_NAME, "url": SATCHECKER_SITE,
                  "data_from": ", ".join(provenance.get("tle_data_from", []))}
    else:
        origin = {"source": source or "unknown"}
    origin["as_of_utc"] = provenance.get("tle_fetched_utc")
    in_image = provenance.get("tle_saved_in") == "image"
    if provenance.get("warning"):  # an older copy; the reason is in the provenance warning (orbit_warnings)
        origin["copy"] = ("saved in the image" if in_image else "saved by the server") + ", older copy used while "\
                         "the orbit sources are unreachable"
    else:
        origin["copy"] = "saved in the image" if in_image else "downloaded by the server"
    return origin


def _live_origin(fetched: float) -> dict[str, Any]:
    """Source entry of an orbit CelesTrak gave for one satellite at `fetched` (epoch seconds)."""
    return {"source": "CelesTrak", "url": CELESTRAK_SITE,
            "as_of_utc": _iso(dt.datetime.fromtimestamp(fetched, UTC).replace(microsecond=0)),
            "copy": "downloaded for this satellite"}


def _celestrak_gp(params: dict[str, Any], what: str) -> dict[str, tuple[str, str]]:
    """
    TLEs CelesTrak returns for one query, {} when it has none (HTTP 404 "No GP data found").

    Args:
        params: query, e.g. {"CATNR": 44072} or {"NAME": "PRISMA"}.
        what: what is looked up, for the error message, e.g. 'NORAD id 44072'.
    """
    advice = TLE_ADVICE
    if down := _celestrak_down():
        raise ValueError(f"No orbit data for {what}: {down}. {advice}")
    try:
        # Single lookups can take 30 s when CelesTrak is busy.
        with httpx.Client(timeout=httpx.Timeout(45, connect=10), headers=UA) as http:
            response = http.get(CELESTRAK_GP, params={**params, "FORMAT": "csv"})
        if response.status_code == 404:
            return {}
        response.raise_for_status()
    except httpx.HTTPError as ex:
        raise ValueError(f"CelesTrak is unreachable for {what} ({_celestrak_failed(ex)}). {advice}") from ex
    return _parse_gp_csv(response.text)


TLE_ADVICE = "Orbits can also be given as TLE lines (tle_line1/tle_line2)."


def _from_satchecker(celestrak_error: ValueError, what: str, norad_id: int = 0,
                     name: str = "") -> tuple[str, str, str, dict[str, Any]]:
    """
    One satellite's TLE from SatChecker after CelesTrak did not answer. ValueError naming both sources if
    SatChecker cannot be reached or has no such satellite.

    Args:
        celestrak_error: CelesTrak's error, whose message is kept.
        what: what is looked up, e.g. 'NORAD id 44072'.
        norad_id, name: the satellite, by NORAD id or exact name.
    """
    celestrak_part = str(celestrak_error).replace(f" {TLE_ADVICE}", "")
    try:
        tle = _satchecker_tle(norad_id=norad_id, name=name)
    except ValueError as satchecker_error:
        raise ValueError(f"{celestrak_part} {satchecker_error}. {TLE_ADVICE}") from satchecker_error
    if tle is None:
        raise ValueError(f"{celestrak_part} SatChecker, asked instead, has no current orbit data for {what}"
                         + (" (it matches names exactly; find_satellite gives the NORAD id)." if name else ".")
                         + f" {TLE_ADVICE}")
    return tle


def saved_tle(name: str = "", norad_id: int = 0) -> tuple[str, str, str, dict[str, Any]] | None:
    """
    (saved name, line1, line2, origin) of a satellite in the saved orbits (load_tles()), or None; never asks
    CelesTrak. origin is the source entry of those orbits (saved_origin).

    Args:
        name: compared without case, spaces or punctuation ('KOMPSAT-3A' finds 'KOMPSAT 3A').
        norad_id: NORAD id, read from TLE line 1; used instead of the name when given.
    """
    try:
        saved, provenance = load_tles()
    except Exception:  # nothing saved and no orbit source reachable
        return None
    wanted = name_key(name)
    for sat_name, (line1, line2) in saved.items():
        if (norad_of(line1) == int(norad_id)) if norad_id else (wanted and name_key(sat_name) == wanted):
            return sat_name, line1, line2, saved_origin(provenance)
    return None


def fetch_tle_by_norad(norad_id: int) -> tuple[str, str, str, dict[str, Any]]:
    """
    Current TLE of one satellite: (CelesTrak name, line1, line2, origin), origin being its source entry.

    Looks first in the saved orbits of every active satellite (load_tles(); line 1 carries the NORAD id), then
    asks CelesTrak; its answers are cached 6 h in memory. ValueError if no TLE can be found for that id.

    Args:
        norad_id: NORAD catalogue id of the satellite.
    """
    if saved := saved_tle(norad_id=norad_id):
        return saved
    cached = _NORAD_TLES.get(norad_id)
    if cached and time.time() - cached[0] < TLE_CACHE_TTL_S:
        return cached[1]
    try:
        found = _celestrak_gp({"CATNR": int(norad_id)}, f"NORAD id {norad_id}")
    except ValueError as celestrak_error:  # CelesTrak does not answer: SatChecker
        tle = _from_satchecker(celestrak_error, f"NORAD id {norad_id}", norad_id=int(norad_id))
    else:
        if not found:
            raise ValueError(f"CelesTrak has no current orbit data for NORAD id {norad_id} (its catalogue: "
                             "https://celestrak.org/satcat/search.php).")
        celestrak_name, (line1, line2) = next(iter(found.items()))
        tle = (celestrak_name, line1, line2, _live_origin(time.time()))
    _NORAD_TLES[norad_id] = (time.time(), tle)
    return tle


def fetch_tle_by_name(name: str) -> tuple[str, str, str, dict[str, Any]]:
    """
    Current TLE of the satellite CelesTrak lists under `name`: (CelesTrak name, line1, line2, origin).

    Names are compared without case, spaces or punctuation ('SAOCOM-1A' finds 'SAOCOM 1-A'). Looks first in the
    saved orbits of every active satellite (load_tles()), then asks CelesTrak for the name's first word; answers are cached 6 h in
    memory. ValueError if no satellite or several match, listing the close names with their NORAD ids.

    Args:
        name: satellite name, e.g. 'PRISMA'.
    """
    wanted = name_key(name)
    if saved := saved_tle(name=name):
        return saved
    cached = _NAME_TLES.get(wanted)
    if cached and time.time() - cached[0] < TLE_CACHE_TTL_S:
        return cached[1]
    # CelesTrak matches a substring of its own spelling, so ask for the first word ('SAOCOM' for 'SAOCOM-1A').
    word = next((part for part in re.split(r"[^A-Z0-9]+", name.upper()) if len(part) >= 3), "")
    if not word:
        raise ValueError(f"{name}: the name is too short to look up on CelesTrak; a norad_id or TLE lines "
                         "identify it instead.")
    try:
        found = _celestrak_gp({"NAME": word}, f"the name {name}")
    except ValueError as celestrak_error:  # CelesTrak does not answer: SatChecker, by the exact name
        tle = _from_satchecker(celestrak_error, f"the name {name}", name=name)
        _NAME_TLES[wanted] = (time.time(), tle)
        return tle
    exact = [(sat_name, tle) for sat_name, tle in found.items() if name_key(sat_name) == wanted]
    if len(exact) == 1:
        sat_name, (line1, line2) = exact[0]
        _NAME_TLES[wanted] = (fetched := time.time(), (sat_name, line1, line2, _live_origin(fetched)))
        return _NAME_TLES[wanted][1]
    # Everything CelesTrak found for the first word, closest spellings first.
    close = [f"{sat_name} (NORAD {norad_of(line1)})" for sat_name, (line1, _) in
             sorted(found.items(), key=lambda item: not name_key(item[0]).startswith(wanted[:len(word) + 1]))][:10]
    if exact:
        raise ValueError(f"Several satellites on CelesTrak are named {name}: {close}; a norad_id tells them "
                         "apart.")
    raise ValueError(f"CelesTrak lists no satellite named {name}" + (f"; close names: {close}." if close else "."))


_SAVED: dict[Path, tuple[float, dict[str, Any] | None]] = {}  # file -> (mtime, content): each file is parsed once


def _read_saved(path: Path) -> dict[str, Any] | None:
    """
    Orbits saved in `path` ({fetched_ts, query, tles, prov}), or None if missing, unreadable or of another query.

    Args:
        path: SNAPSHOT_FILE or the runtime cache CACHE/tles.json.
    """
    try:
        mtime = path.stat().st_mtime
    except OSError:
        return None
    if path not in _SAVED or _SAVED[path][0] != mtime:
        try:
            saved = json.loads(path.read_text())
            saved = saved if saved.get("query") == CELESTRAK_QUERY and saved.get("tles") else None
        except (OSError, ValueError, AttributeError):
            saved = None
        _SAVED[path] = (mtime, saved)
    return _SAVED[path][1]


def save_orbits(path: Path, tles: dict[str, tuple[str, str]], provenance: dict[str, Any]) -> None:
    """
    Write orbits atomically (temp file, then rename): the start-up warm-up and a tool call may run together.

    Args:
        path: SNAPSHOT_FILE (image build) or CACHE/tles.json.
        tles: {NAME: (line1, line2)}.
        provenance: where and when they were downloaded.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary_file = path.with_suffix(f".{os.getpid()}.{threading.get_ident()}.part")
    temporary_file.write_text(json.dumps({"fetched_ts": time.time(), "query": CELESTRAK_QUERY, "tles": tles,
                                          "prov": provenance}))
    temporary_file.replace(path)


def _download_celestrak() -> tuple[dict[str, tuple[str, str]], dict[str, Any]]:
    """Orbits of every active satellite from CelesTrak, one request. httpx.HTTPError if it cannot be reached."""
    with httpx.Client(timeout=CELESTRAK_TIMEOUT, headers=UA) as http:
        response = http.get(CELESTRAK_GP, params=CELESTRAK_QUERY)
        response.raise_for_status()
    tles = _parse_gp_csv(response.text)
    if not tles:
        raise httpx.HTTPError(f"CelesTrak answered without orbit data: {response.text[:80]!r}")
    query = "&".join(f"{key}={value}" for key, value in CELESTRAK_QUERY.items())
    return tles, {"tle_source": f"{CELESTRAK_GP}?{query}", "tle_fetched_utc": _iso(dt.datetime.now(UTC))}


def _download_satchecker() -> tuple[dict[str, tuple[str, str]], dict[str, Any]]:
    """Newest orbits of every satellite SatChecker tracks, one zipped CSV. httpx.HTTPError if it fails."""
    with httpx.Client(timeout=httpx.Timeout(120, connect=10), headers=UA, follow_redirects=True) as http:
        response = http.get(SATCHECKER_ALL, params={"format": "zip"})
        response.raise_for_status()
    try:
        with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
            text = archive.read(next(n for n in archive.namelist() if n.endswith(".csv"))).decode("utf-8")
    except (zipfile.BadZipFile, StopIteration, UnicodeDecodeError) as ex:
        raise httpx.HTTPError(f"SatChecker answered without orbit data ({type(ex).__name__})") from ex
    tles, data_from = _parse_satchecker_csv(text)
    if not tles:
        raise httpx.HTTPError("SatChecker answered without orbit data")
    return tles, {"tle_source": f"{SATCHECKER_ALL}?format=zip", "tle_data_from": data_from,
                  "tle_fetched_utc": _iso(dt.datetime.now(UTC))}


def download_orbits() -> tuple[dict[str, tuple[str, str]], dict[str, Any]]:
    """
    Orbits of every active satellite in one request: CelesTrak, or SatChecker when CelesTrak does not answer.

    A source that failed less than RETRY_AFTER_S ago is not asked. OrbitSourcesDown (an httpx.HTTPError) saying
    why for each source if neither gives the orbits.
    """
    celestrak_problem = _celestrak_down()
    if not celestrak_problem:
        try:
            return _download_celestrak()
        except httpx.HTTPError as ex:
            celestrak_problem = f"CelesTrak unreachable ({_celestrak_failed(ex)})"
    if satchecker_problem := _satchecker_down():
        raise OrbitSourcesDown(f"{celestrak_problem}; {satchecker_problem}")
    try:
        return _download_satchecker()
    except httpx.HTTPError as ex:
        raise OrbitSourcesDown(f"{celestrak_problem}; SatChecker unreachable ({_satchecker_failed(ex)})") from ex


def load_tles() -> tuple[dict[str, tuple[str, str]], dict[str, Any]]:
    """
    TLEs of every active satellite, {NAME: (line1, line2)}, and their provenance.

    In order: the file saved in the image (SNAPSHOT_FILE) while under SNAPSHOT_FRESH_S old; the runtime cache
    while under TLE_CACHE_TTL_S old; a download, CelesTrak or else SatChecker (saved to the cache); else the newest
    saved copy, with a warning. RuntimeError if neither source gives the orbits and nothing is saved.
    """
    snapshot = _read_saved(SNAPSHOT_FILE)
    if snapshot and time.time() - snapshot["fetched_ts"] < SNAPSHOT_FRESH_S:
        return snapshot["tles"], {**snapshot["prov"], "tle_saved_in": "image"}
    cache_file = CACHE / "tles.json"
    cached = _read_saved(cache_file)
    if cached and time.time() - cached["fetched_ts"] < TLE_CACHE_TTL_S:
        return cached["tles"], cached["prov"]

    try:
        tles, provenance = download_orbits()
        save_orbits(cache_file, tles, provenance)
        return tles, provenance
    except Exception as ex:  # both sources down, or the cache could not be written
        problem = str(ex) if isinstance(ex, OrbitSourcesDown) else f"orbit download failed ({type(ex).__name__})"

    saved = max((copy for copy in (snapshot, cached) if copy), key=lambda copy: copy["fetched_ts"], default=None)
    if not saved:
        raise RuntimeError(f"No orbit data: {problem}, and none saved.")
    where = {"tle_saved_in": "image"} if saved is snapshot else {}
    return saved["tles"], {**saved["prov"], **where, "warning": f"{problem}; orbits saved earlier are used"}


def satellites(names: list[str] | None = None) -> tuple[dict[str, EarthSatellite], dict[str, Any]]:
    """
    Orbit objects (skyfield EarthSatellite) for the catalogue satellites.

    Returns ({name: EarthSatellite}, provenance). Catalogue satellites without usable orbit data are left out and
    listed in the provenance: no orbit found ('no_orbit_data') or an orbit older than ORBIT_MAX_AGE_DAYS
    ('too_old'); orbits older than ORBIT_WARN_AGE_DAYS are named in 'age_warning'. Satellites defined in
    the call keep the TLE lines they were given, whatever their age.
    RuntimeError if no requested satellite has usable orbit data (forecasts then fall back to ESA's plans);
    ValueError if a requested name is unknown.

    Args:
        names: only these satellites; default the whole catalogue.
    """
    given = call_tles()  # satellites defined in the current call
    try:
        tles, provenance = load_tles()
    except RuntimeError as ex:
        if not given:
            raise
        tles, provenance = {}, {"warning": str(ex)}
    # Saved names are matched to catalogue names without case, spaces or punctuation: SatChecker writes
    # 'SENTINEL 1C' where CelesTrak and the catalogue write 'SENTINEL-1C'.
    catalogue_names = {name_key(sat_name): sat_name for sat_name in ACTIVE}
    matched = {catalogue_names[name_key(sat_name)]: tle for sat_name, tle in tles.items()
               if name_key(sat_name) in catalogue_names}
    now = dt.datetime.now(UTC)
    orbits, too_old, aging = {}, [], []
    for sat_name, (line1, line2) in {**matched, **given}.items():
        if sat_name not in ACTIVE:
            continue
        orbit = EarthSatellite(line1, line2, sat_name, TS)
        age_days = (now - orbit.epoch.utc_datetime()).total_seconds() / 86400
        if sat_name not in given and age_days > ORBIT_MAX_AGE_DAYS:
            too_old.append(sat_name)
            continue
        if age_days > ORBIT_WARN_AGE_DAYS:
            aging.append(f"{sat_name} ({age_days:.0f} days)")
        orbits[sat_name] = orbit

    requested = [sat_name.upper().strip() for sat_name in names] if names else sorted(ACTIVE)
    unknown = [sat_name for sat_name in requested if sat_name not in ACTIVE]
    if unknown:
        raise ValueError(f"Unknown satellites {unknown}. Available: {sorted(ACTIVE)}.")
    usable = {sat_name: orbits[sat_name] for sat_name in requested if sat_name in orbits}
    from_call, from_saved = call_origins(), saved_origin(provenance) if tles else {}
    provenance = {**provenance, "orbit_sources": {sat_name: from_call.get(sat_name) or from_saved
                                                  for sat_name in usable}}
    without_orbit = [sat_name for sat_name in requested if sat_name not in orbits and sat_name not in too_old]
    for key, value in (("no_orbit_data", without_orbit), ("too_old", [n for n in too_old if n in requested])):
        if value:
            provenance = {**provenance, key: value}
    aging = [entry for entry in aging if entry.split(" (")[0] in usable]
    if aging:
        provenance = {**provenance, "age_warning": f"orbits older than {ORBIT_WARN_AGE_DAYS} days, pass "
                                                         f"times are less accurate: {', '.join(aging)}"}
    if not usable:
        reason = provenance.get("warning") or (f"orbits older than {ORBIT_MAX_AGE_DAYS} days" if too_old else
                                               "no orbit found")
        raise RuntimeError(f"No usable orbit data for {requested}: {reason}.")
    return usable, provenance


def predict_geometric(aoi: BaseGeometry, start: dt.datetime, end: dt.datetime, sat_names: list[str] | None = None,
                      min_coverage_pct: float = 1.0, include_unusable: bool = False, footprints: bool = False,
                      track_offsets: bool = False) -> tuple[list[dict[str, Any]], dict[str, int], dict[str, Any]]:
    """
    Every time a satellite's swath covers enough of the AOI in [start, end].

    Each pass gets its time (closest approach), direction, % of the AOI covered, viewing angle, sun elevation and
    expected download time. Returns (passes sorted by time, skipped counts, provenance).

    Args:
        aoi: area of interest.
        start, end: time window (max MAX_HORIZON_DAYS).
        sat_names: satellites to include; default the whole catalogue.
        min_coverage_pct: minimum % of the AOI a pass must cover.
        include_unusable: keep (and flag) optical night passes and ascending passes of descending-only sensors,
            instead of only counting them in `skipped`.
        footprints: add the swath polygon to each pass (for maps; never sent to the model).
        track_offsets: add track_offset_km, the signed distance of the AOI centre right of the ground track, to
            compare viewing geometries (for next_revisit_after; not sent to the model).
    """
    if end <= start:
        raise ValueError("end must be after start.")
    if (end - start).days > MAX_HORIZON_DAYS:
        raise ValueError(f"Window is {(end - start).days} days; the maximum is {MAX_HORIZON_DAYS}. "
                         "next_revisit_after reaches further for satellites with a repeat cycle.")
    orbits, provenance = satellites(sat_names)

    # AOI centre, radius (centre to farthest vertex) and area.
    centroid = aoi.centroid
    center_lat, center_lon = centroid.y, centroid.x
    aoi_polygons = getattr(aoi, "geoms", [aoi])
    aoi_radius_km = max(float(haversine_km(center_lat, center_lon, vertex_lat, vertex_lon))
                        for polygon in aoi_polygons for vertex_lon, vertex_lat in polygon.exterior.coords)
    aoi_area = area_km2(aoi, center_lon)

    def wrap_lon(lon: np.ndarray) -> np.ndarray:
        """
        Keep longitudes within 180 deg of the AOI centre, so swaths near the antimeridian stay continuous.

        Args:
            lon: longitudes in degrees.
        """
        return (lon - center_lon + 180) % 360 - 180 + center_lon

    def swath_polygon(lat: np.ndarray, lon: np.ndarray, track_bearing: np.ndarray,
                      sensor: dict[str, Any]) -> list[tuple[float, float]]:
        """
        Ring of the swath along ground-track points: near edge forwards, far edge backwards.

        Args:
            lat, lon: ground-track points, in degrees.
            track_bearing: track direction at each point, degrees from north.
            sensor: sensor model from SENSORS (near_km, far_km).
        """
        near_lat, near_lon = destination(lat, lon, track_bearing + 90, sensor["near_km"])
        far_lat, far_lon = destination(lat, lon, track_bearing + 90, sensor["far_km"])
        return (list(zip(wrap_lon(near_lon), near_lat, strict=True))
                + list(zip(wrap_lon(far_lon)[::-1], far_lat[::-1], strict=True)))

    # Coarse time grid over the whole window (one point per SCREEN_STEP_S).
    window_start = TS.from_datetime(start)
    n_coarse = int((end - start).total_seconds() // SCREEN_STEP_S) + 1
    coarse_times = TS.tt_jd(window_start.tt + np.arange(n_coarse) * SCREEN_STEP_S / 86400)

    passes, skipped = [], {}
    nearest_miss: dict[str, dict[str, Any]] = {}  # per satellite, the usable pass whose track came closest
    dark: dict[str, list[float]] = {}  # per satellite, local solar hour of each pass near the AOI in darkness (optical)

    def note_dark(sat_name: str, when: dt.datetime) -> None:
        """Remember an optical pass near the AOI that came in darkness, by its local solar hour."""
        dark.setdefault(sat_name, []).append((when.hour + when.minute / 60 + center_lon / 15) % 24)

    def note_miss(sat_name: str, sensor: dict[str, Any], times: Any, lat: np.ndarray, lon: np.ndarray,
                  dist_km: np.ndarray) -> None:
        """Remember a pass that missed the AOI if the sensor would acquire it and it came closest so far."""
        closest = int(np.clip(np.argmin(dist_km), 1, len(dist_km) - 2))
        when = times[closest].utc_datetime().replace(microsecond=0)
        if sensor["optical"] and sun_elevation_deg(when, center_lat, center_lon) <= 0:
            note_dark(sat_name, when)
            return
        if sensor["descending_only"] and lat[closest + 1] > lat[closest - 1]:
            return
        off_km = max(float(dist_km[closest]) - aoi_radius_km, 0.0)  # track to the AOI's farthest-reaching edge
        if sat_name not in nearest_miss or off_km < nearest_miss[sat_name]["track_km_from_area"]:
            nearest_miss[sat_name] = {"time_utc": _iso(when), "track_km_from_area": round(off_km),
                                      "swath_km_to_cover": round(2 * (float(dist_km[closest]) + aoi_radius_km))}

    for sat_name, orbit in orbits.items():
        mission = ACTIVE[sat_name]
        sensor = SENSORS[mission]
        # Farthest the ground track can be from the AOI centre while the swath still touches the AOI (+50 km margin).
        reach_km = max(abs(sensor["near_km"]), abs(sensor["far_km"])) + aoi_radius_km + 50
        tle_epoch = orbit.epoch.utc_datetime()

        # 1. Screening: coarse steps where the ground track is near the AOI (+500 km so no approach is missed).
        coarse_track = wgs84.subpoint_of(orbit.at(coarse_times))
        coarse_dist_km = haversine_km(coarse_track.latitude.degrees, coarse_track.longitude.degrees,
                                      center_lat, center_lon)
        near_steps = np.flatnonzero(coarse_dist_km < reach_km + 500)
        # Consecutive near steps form one approach.
        approaches = np.split(near_steps, np.flatnonzero(np.diff(near_steps) > 1) + 1) if near_steps.size else []

        for approach in approaches:
            # 2. Refinement: REFINE_STEP_S steps from one coarse step before to one after the approach.
            first_s = max(approach[0] - 1, 0) * SCREEN_STEP_S
            last_s = min(approach[-1] + 1, n_coarse - 1) * SCREEN_STEP_S
            fine_times = TS.tt_jd(window_start.tt + np.arange(first_s, last_s + 1, REFINE_STEP_S) / 86400)
            positions = orbit.at(fine_times)
            ground_point = wgs84.subpoint_of(positions)
            lat, lon = ground_point.latitude.degrees, ground_point.longitude.degrees
            alt_km = wgs84.height_of(positions).km
            dist_km = haversine_km(lat, lon, center_lat, center_lon)
            if len(dist_km) < 3:
                continue
            if dist_km.min() >= reach_km:
                note_miss(sat_name, sensor, fine_times, lat, lon, dist_km)
                continue

            # Swath over the track points within reach (track direction from the neighbouring points).
            in_reach = np.arange(1, len(dist_km) - 1)[dist_km[1:-1] < reach_km]
            track_bearing = bearing_deg(lat[in_reach - 1], lon[in_reach - 1], lat[in_reach + 1], lon[in_reach + 1])
            ring = swath_polygon(lat[in_reach], lon[in_reach], track_bearing, sensor)
            if len(ring) < 4:
                continue
            swath = Polygon(ring).buffer(0)
            overlap = swath.intersection(aoi)
            coverage_pct = 100 * area_km2(overlap, center_lon) / aoi_area if not overlap.is_empty else 0.0
            if coverage_pct < min_coverage_pct:
                if coverage_pct > 0:
                    skipped["below_min_coverage"] = skipped.get("below_min_coverage", 0) + 1
                else:
                    note_miss(sat_name, sensor, fine_times, lat, lon, dist_km)
                continue

            # Pass time = closest approach to the AOI centre; direction and geometry at that moment.
            closest = int(np.clip(np.argmin(dist_km), 1, len(dist_km) - 2))
            pass_time = fine_times[closest].utc_datetime().replace(microsecond=0)
            bearing_at_pass = float(bearing_deg(lat[closest - 1], lon[closest - 1],
                                                lat[closest + 1], lon[closest + 1]))
            offset_km = cross_track_km(lat[closest], lon[closest], bearing_at_pass, center_lat, center_lon)
            ascending = bool(lat[closest + 1] > lat[closest - 1])
            sun_elev = sun_elevation_deg(pass_time, center_lat, center_lon)

            # Passes the sensor does not acquire: optical at night, or ascending for descending-only sensors.
            reason = ("night" if sensor["optical"] and sun_elev <= 0 else
                      "ascending_not_acquired" if sensor["descending_only"] and ascending else None)
            if reason == "night":
                note_dark(sat_name, pass_time)
            if reason and not include_unusable:
                skipped[reason] = skipped.get(reason, 0) + 1
                continue

            off_nadir, incidence = view_angles(float(alt_km[closest]), offset_km)
            tle_age_days = abs((pass_time - tle_epoch).total_seconds()) / 86400  # older TLE = less accurate time
            overpass = {
                "time_utc": _iso(pass_time), "satellite": sat_name, "mission": mission,
                "sensor_type": "optical" if sensor["optical"] else "SAR",
                "direction": "ascending" if ascending else "descending",
                "coverage_pct": round(min(coverage_pct, 100), 1),
                # optical sensors report the off-nadir angle, SAR the incidence angle
                ("off_nadir_deg" if sensor["optical"] else "incidence_deg"):
                    round(off_nadir if sensor["optical"] else incidence, 1),
                "sun_elev_deg": round(sun_elev, 1), "tle_age_days": round(tle_age_days, 1), "confidence": "geometric",
                "expected_available_utc": _iso(available_utc(mission, pass_time))}
            if reason:
                overpass["not_acquired_reason"] = reason
            if track_offsets:
                overpass["track_offset_km"] = float(offset_km)
            if footprints:  # shapely polygon for plotting/GeoJSON; never returned to the model
                # use the whole refined segment (~±700 km along track), not just the part near the AOI
                segment = np.arange(1, len(dist_km) - 1)
                segment_bearing = bearing_deg(lat[segment - 1], lon[segment - 1], lat[segment + 1], lon[segment + 1])
                overpass["footprint"] = Polygon(swath_polygon(lat[segment], lon[segment], segment_bearing,
                                                              sensor)).buffer(0)
            passes.append(overpass)

    passes.sort(key=lambda overpass: overpass["time_utc"])
    provenance = {**provenance, "propagator": f"SGP4 (skyfield {skyfield.__version__})",
                  "availability_model": {"rule": "expected_available_utc = acquisition + typical latency (hours)",
                                         "latency_h": dict(LATENCY_H)},
                  "swath_km": {mission: [round(model["near_km"]), round(model["far_km"])]
                               for mission, model in SENSORS.items()}}
    with_pass = {overpass["satellite"] for overpass in passes}
    misses = {sat_name: miss for sat_name, miss in nearest_miss.items() if sat_name not in with_pass}
    if misses:
        provenance["nearest_miss"] = misses
    # e.g. a dawn-dusk orbit: 'about 06:00, 18:00' (to the half hour)
    dark_only = {sat_name: {"passes": len(hours), "local_solar_time": "about " + ", ".join(
                     f"{int(h) % 24:02d}:{int(h % 1 * 60):02d}" for h in sorted({round(h * 2) / 2 for h in hours}))}
                 for sat_name, hours in dark.items() if sat_name not in with_pass and sat_name not in misses}
    if dark_only:
        provenance["only_dark_passes"] = dark_only
    return passes, skipped, provenance


def _runs(mask: np.ndarray) -> list[tuple[int, int]]:
    """
    (start, stop) index pairs of each run of consecutive True values (stop exclusive).

    Args:
        mask: 1-D boolean array.
    """
    edges = np.flatnonzero(np.diff(np.r_[0, mask.astype(int), 0]))  # where the mask switches on/off
    return list(zip(edges[::2], edges[1::2], strict=True))


def ground_strips(name: str, start: dt.datetime, end: dt.datetime, step_s: float = 30,
                  points_per_strip: int = 8) -> list[tuple[dt.datetime, dt.datetime, str, BaseGeometry]]:
    """
    Everything one satellite images over [start, end], as swath strips of ~4 minutes each.

    Only the parts the sensor acquires are kept (optical: daylight; descending-only: descending). Strips are split
    at the antimeridian. Returns [(strip_start, strip_end, direction, polygon)].

    Args:
        name: satellite name.
        start, end: time window.
        step_s: time step of the ground track, in seconds.
        points_per_strip: track steps per strip (8 x 30 s = 4 min).
    """
    orbit = satellites([name])[0][name]
    sensor = SENSORS[ACTIVE[name]]
    n_steps = int((end - start).total_seconds() // step_s) + 1
    if n_steps < 2:
        return []

    # Ground track every `step_s` seconds.
    window_start = TS.from_datetime(start)
    times = TS.tt_jd(window_start.tt + np.arange(n_steps) * step_s / 86400)
    ground_track = wgs84.subpoint_of(orbit.at(times))
    lat, lon = ground_track.latitude.degrees, ground_track.longitude.degrees

    # Track direction from the previous and next points (clipped at both ends).
    prev_idx = np.clip(np.arange(n_steps) - 1, 0, n_steps - 1)
    next_idx = np.clip(np.arange(n_steps) + 1, 0, n_steps - 1)
    track_bearing = bearing_deg(lat[prev_idx], lon[prev_idx], lat[next_idx], lon[next_idx])
    ascending = lat[next_idx] > lat[prev_idx]

    # Steps where the sensor acquires.
    acquiring = np.ones(n_steps, bool)
    if sensor["descending_only"]:
        acquiring &= ~ascending
    if sensor["optical"]:
        acquiring &= sun_elevation_np(start.timestamp() + np.arange(n_steps) * step_s, lat, lon) > 0

    strips = []
    for run_start, run_stop in _runs(acquiring):
        # Cut each acquiring run into strips of `points_per_strip` steps (consecutive strips share one point).
        for strip_first in range(run_start, run_stop - 1, points_per_strip):
            idx = np.arange(strip_first, min(strip_first + points_per_strip + 1, run_stop))
            if len(idx) < 2:
                continue
            near_lat, near_lon = destination(lat[idx], lon[idx], track_bearing[idx] + 90, sensor["near_km"])
            far_lat, far_lon = destination(lat[idx], lon[idx], track_bearing[idx] + 90, sensor["far_km"])
            ring = np.column_stack([np.r_[near_lon, far_lon[::-1]], np.r_[near_lat, far_lat[::-1]]])
            polygon = normalize_lon(Polygon(ring))
            if not polygon.is_empty:
                strips.append((start + dt.timedelta(seconds=float(idx[0] * step_s)),
                               start + dt.timedelta(seconds=float(idx[-1] * step_s)),
                               "ascending" if ascending[idx[len(idx) // 2]] else "descending", polygon))
    return strips
