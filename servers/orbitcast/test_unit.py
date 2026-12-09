"""
Offline checks for OrbitCast: python -m pytest test_unit.py

No network: no CelesTrak, SatChecker, ESA or Open-Meteo call. The live end-to-end checks are in test.py.

    Inputs       AOI parsing (bbox, point, place name) and the time window (past dates, end before start)
    Satellites   a satellite defined in a call is visible only inside that call, also across threads;
                 invalid definitions are rejected; {"name": ...} alone names a catalogue satellite; the orbit's
                 source is reported and a NORAD id whose CelesTrak name does not match is flagged; without
                 an id the name is looked up on CelesTrak
    Missions     missions and satellites add up; satellites alone mean only those
    Revisits     reference time required; repeat-cycle dates the orbit does not confirm are flagged; a satellite
                 defined in a call gets same-direction, same-track passes from its orbit
    Merge        planned / dropped / extra data takes; Sentinel-2 gets no mode
    Fallback     without orbit data, forecast lists ESA's planned Sentinel-1/2 images and warns
    Orbit data   the file saved in the image is read first; an old file makes CelesTrak be asked once, then
                 not again for 15 min; with nothing saved, TLE lines given in the call still work and the
                 catalogue is still listed; old orbits are flagged, then not used; the image build fails
                 without CelesTrak; satellites sharing a name are both kept
    SatChecker   when CelesTrak does not answer: its full set at build and at runtime (debris left out, names
                 matched to the catalogue), one satellite by NORAD id or exact name; both down are both named
    ESA plans    the plan list saved in the image is read without asking ESA while its plans reach the current
                 time; past that ESA is asked once, then not again for 15 min; the catalogue is built once and
                 swapped in one step; the image build saves the current plan files and goes on without ESA
    Output       compact sources, safe and unique file names, the PNG preview
"""

from __future__ import annotations

import datetime as dt
import json
import os
import sys
import tempfile
import threading
from pathlib import Path
from typing import Any

import pytest

HERE = Path(__file__).resolve().parent
os.environ.setdefault("ORBITCAST_OUTPUT", tempfile.mkdtemp(prefix="orbitcast_unit_"))
os.environ.setdefault("ORBITCAST_CACHE", tempfile.mkdtemp(prefix="orbitcast_unit_cache_"))
sys.path.insert(0, str(HERE))

from orbitcast import catalog, files, forecast  # noqa: E402
from orbitcast.geo import UTC, parse_aoi  # noqa: E402

# Sentinel-3A TLE (NORAD 41335), epoch 2026-12-03: only parsed, never propagated far from its epoch here.
TLE = ("1 41335U 16011A   26337.22951453  .00000064  00000+0  44627-4 0  9993",
       "2 41335  98.6276  42.1774 0000943  84.1102 276.0186 14.26739938562165")
SPEC = {"name": "SAT-TEST", "tle_line1": TLE[0], "tle_line2": TLE[1], "swath_km": 1270}


@pytest.fixture(autouse=True)
def offline(monkeypatch, tmp_path):
    """No saved orbits or plans, and CelesTrak, SatChecker and ESA marked as just failed, so no test reaches them."""
    from orbitcast import orbits, plans
    monkeypatch.setattr(orbits, "SNAPSHOT_FILE", tmp_path / "no_image_file.json")
    monkeypatch.setattr(orbits, "CACHE", tmp_path / "no_cache")
    monkeypatch.setattr(orbits, "_LAST_FAILURE", {"ts": orbits.time.time(), "error": "offline (unit tests)"})
    monkeypatch.setattr(orbits, "_SATCHECKER_FAILURE", {"ts": orbits.time.time(), "error": "offline (unit tests)"})
    monkeypatch.setattr(orbits, "_NORAD_TLES", {})
    monkeypatch.setattr(orbits, "_NAME_TLES", {})
    monkeypatch.setattr(plans, "SAVED_PLAN_DIR", tmp_path / "plans_image")
    monkeypatch.setattr(plans, "SAVED_MANIFEST", tmp_path / "plans_image" / "saved.json")
    monkeypatch.setattr(plans, "PLAN_DIR", tmp_path / "plans_cache")
    (tmp_path / "plans_cache").mkdir()
    monkeypatch.setattr(plans, "_index_failed_at", dict.fromkeys(plans.PLAN_INDEX, plans.time.time()))
    monkeypatch.setattr(catalog.ACTIVE, "_base", dict(catalog.ACTIVE._base))  # restored after each test
    monkeypatch.setattr(catalog, "_catalog_expires", 0.0)



# ---------- Inputs ----------
def test_aoi_bbox_point_and_place_name():
    assert parse_aoi("-0.55,39.25,-0.25,39.55").bounds == pytest.approx((-0.55, 39.25, -0.25, 39.55))
    west, south, east, north = parse_aoi("-0.38,39.47").bounds  # point -> 10 km box
    assert west < -0.38 < east and south < 39.47 < north
    for place in ("Valencia", "Valencia, Spain"):  # a comma does not make a place name a 'lon,lat' point
        with pytest.raises(ValueError, match="coordinates"):
            parse_aoi(place)


def test_window_rejects_past_and_inverted():
    with pytest.raises(ValueError, match="Today is"):
        forecast.window("2024-06-01T00:00:00Z", "", 10)
    start = (dt.datetime.now(UTC) + dt.timedelta(days=2)).strftime("%Y-%m-%dT%H:%M:%SZ")
    end = (dt.datetime.now(UTC) + dt.timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    with pytest.raises(ValueError, match="not after"):
        forecast.window(start, end, 10)


# ---------- Satellites defined in a call ----------
def test_call_satellite_exists_only_inside_the_call():
    with catalog.call_satellites([SPEC, "LANDSAT 9"]) as names:
        assert names == ["SAT-TEST", "LANDSAT 9"]
        assert catalog.ACTIVE["SAT-TEST"] == "SAT-TEST"
        assert catalog.SENSORS["SAT-TEST"]["repeat_days"] == 0  # no cycle: revisits come from the orbit
        assert catalog.call_tles()["SAT-TEST"] == TLE
    assert "SAT-TEST" not in catalog.ACTIVE
    assert "SAT-TEST" not in catalog.SENSORS
    assert catalog.call_tles() == {}


def test_call_satellites_are_isolated_across_threads():
    seen, barrier = {}, threading.Barrier(2)

    def worker(tag):
        with catalog.call_satellites([{**SPEC, "name": f"SAT-{tag}"}]):
            barrier.wait()  # both calls are open at the same time
            seen[tag] = sorted(name for name in catalog.ACTIVE if name.startswith("SAT-"))

    threads = [threading.Thread(target=worker, args=(tag,)) for tag in "AB"]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert seen == {"A": ["SAT-A"], "B": ["SAT-B"]}


@pytest.mark.parametrize("spec, message", [
    ({"name": "X", "tle_line1": TLE[0], "tle_line2": TLE[1], "swath_km": 5000}, "swath_km is the full swath"),
    ({"name": "X", "swath_km": 100}, "norad_id"),
    ({"name": "X", "swath_km": 100, "tle_line1": "1 bad", "tle_line2": "2 bad"}, "69-character"),
    ({**SPEC, "name": "LANDSAT 9"}, "is a catalogue satellite"),
    ({**SPEC, "mission": "S2"}, "is a catalogue mission"),
    ({**SPEC, "near_km": 500, "far_km": 100}, "near_km must be smaller"),
])
def test_invalid_definitions_are_rejected(spec, message):
    with pytest.raises(ValueError, match=message), catalog.call_satellites([spec]):
        pass


def test_name_only_object_is_the_catalogue_satellite():
    with catalog.call_satellites([{"name": "landsat 9", "norad_id": 0, "tle_line1": "", "swath_km": 0.0,
                                   "near_km": None, "optical": True}]) as names:
        assert names == ["LANDSAT 9"]


def test_missions_and_satellites_add_up():
    missions, names = catalog.select_satellites(["LANDSAT"], ["SENTINEL-1C"])
    assert set(names) == {"LANDSAT 8", "LANDSAT 9", "SENTINEL-1C"} and set(missions) == {"LANDSAT", "S1"}
    assert catalog.select_satellites(None, ["SENTINEL-1C"])[1] == ["SENTINEL-1C"]


def test_orbit_source_is_reported_and_a_wrong_id_flagged(monkeypatch):
    from orbitcast import orbits
    monkeypatch.setattr(orbits, "fetch_tle_by_norad", lambda norad_id: ("ISS (ZARYA)", *TLE, {"source": "x"}))
    with catalog.call_satellites([{**SPEC, "tle_line1": "", "tle_line2": "", "norad_id": 25544}]):
        note = catalog.call_notes()[0]
    assert note["orbit"] == "NORAD 25544: ISS (ZARYA)" and "does not look like SAT-TEST" in note["warning"]
    with catalog.call_satellites([SPEC]):
        # NORAD 41335 is Sentinel-3A in the CEOS file: the sensor type comes from it, the swath from the call
        assert catalog.call_notes() == [{"name": "SAT-TEST", "orbit": "TLE given in the call, epoch 2026-12-03",
                                         "sensor": "optical: sensor type from CEOS, swath given in the call"}]
    assert catalog._same_satellite("SAOCOM-1A", "SAOCOM 1A") and not catalog._same_satellite("PRISMA", "ISS (ZARYA)")


def test_orbit_is_looked_up_by_name(monkeypatch):
    from orbitcast import orbits
    tle_b = (TLE[0].replace("41335", "46265"), TLE[1].replace("41335", "46265"))
    queries = []

    def celestrak(params, what):
        queries.append(params)
        return {"SAOCOM 1A": TLE, "SAOCOM 1B": tle_b} if params == {"NAME": "SAOCOM"} else {}

    monkeypatch.setattr(orbits, "load_tles", lambda: ({}, {}))
    monkeypatch.setattr(orbits, "_celestrak_gp", celestrak)
    monkeypatch.setattr(orbits, "_NAME_TLES", {})
    with catalog.call_satellites([{"name": "SAOCOM-1A", "near_km": 200, "far_km": 520, "optical": False}]):
        assert catalog.call_notes()[0]["orbit"] == "NORAD 41335: SAOCOM 1A (found by name)"
    with pytest.raises(ValueError, match=r"no satellite named SAOCOM-1C; close names: \['SAOCOM 1A \(NORAD 41335"):
        orbits.fetch_tle_by_name("SAOCOM-1C")
    with pytest.raises(ValueError, match=r"lists no satellite named PRISMA\.$"):
        orbits.fetch_tle_by_name("PRISMA")
    # CEOS knows the name: its NORAD id (43641) is asked first; CelesTrak has none here, so the name is searched
    assert queries[:2] == [{"CATNR": 43641}, {"NAME": "SAOCOM"}]


def test_unknown_name_says_why():
    with pytest.raises(ValueError, match="No orbit data for the name SAT-NOPE: CelesTrak unreachable"), \
            catalog.call_satellites(["SAT-NOPE"]):
        pass


# ---------- Revisits ----------
def test_revisit_needs_a_reference_time():
    with pytest.raises(ValueError, match="reference_time_utc is required"):
        forecast.revisits("LANDSAT 9", "", "-0.55,39.25,-0.25,39.55")


def test_revisit_flags_dates_the_orbit_does_not_confirm(monkeypatch):
    monkeypatch.setattr(forecast, "predict_geometric", lambda *args, **kwargs: ([], {}, {}))
    ref = forecast._iso(dt.datetime.now(UTC) - dt.timedelta(days=1))
    result = forecast.revisits("LANDSAT 9", ref, "-0.55,39.25,-0.25,39.55", count=2)
    assert [r["confidence"] for r in result["revisits"]] == ["no_pass_found", "no_pass_found"]
    assert "not a pass of this satellite" in result["warnings"][0]


def test_call_satellite_revisits_come_from_its_orbit(monkeypatch):
    t0 = dt.datetime.now(UTC) + dt.timedelta(days=1)

    def pass_(days, direction, offset_km):
        return {"time_utc": forecast._iso(t0 + dt.timedelta(days=days)), "satellite": "SAT-TEST",
                "mission": "SAT-TEST", "direction": direction, "coverage_pct": 100.0, "confidence": "geometric",
                "track_offset_km": offset_km}

    def orbit(aoi, start, end, names, *args, **kwargs):
        passes = [pass_(0, "descending", 200.0), pass_(3, "descending", 290.0),  # other track
                  pass_(5, "ascending", 201.0),                                  # other direction
                  pass_(27, "descending", 203.5)]                                # same track: the revisit
        return [p for p in passes if start <= forecast.parse_time(p["time_utc"]) <= end], {}, {}

    monkeypatch.setattr(forecast, "predict_geometric", orbit)
    with catalog.call_satellites([SPEC]):
        result = forecast.revisits("SAT-TEST", forecast._iso(t0), "-0.55,39.25,-0.25,39.55", count=2)
    assert [r["time_utc"] for r in result["revisits"]] == [forecast._iso(t0 + dt.timedelta(days=27))]
    assert result["revisits"][0]["track_shift_km"] == 3.5 and "track_offset_km" not in result["revisits"][0]
    assert "1 of 2 revisits" in result["warnings"][0]


# ---------- Merge of orbit passes and ESA data takes ----------
def _take(satellite, start, mode):
    return {"satellite": satellite, "start": start, "end": start + dt.timedelta(minutes=2), "mode": mode,
            "relative_orbit": "8", "datatake": "D1", "polarisation": "DV" if mode == "IW" else None,
            "plan_coverage_pct": 100.0}


def test_merge_labels_drops_and_adds():
    t0 = dt.datetime(2030, 1, 1, 10, tzinfo=UTC)
    iso = forecast._iso
    geo = [
        {"time_utc": iso(t0), "satellite": "SENTINEL-1C", "mission": "S1", "confidence": "geometric"},
        {"time_utc": iso(t0 + dt.timedelta(hours=5)), "satellite": "SENTINEL-1C", "mission": "S1",
         "confidence": "geometric"},  # inside the plan horizon, no data take: dropped
        {"time_utc": iso(t0), "satellite": "SENTINEL-2B", "mission": "S2", "confidence": "geometric"},
    ]
    takes = [_take("SENTINEL-1C", t0, "IW"), _take("SENTINEL-2B", t0, "NOBS"),
             _take("SENTINEL-1C", t0 + dt.timedelta(days=1), "EW")]  # no matching pass: added
    horizon = {"SENTINEL-1C": iso(t0 + dt.timedelta(days=5)), "SENTINEL-2B": iso(t0 + dt.timedelta(days=5))}
    merged, dropped = forecast.merge(geo, takes, horizon)
    assert dropped == 1
    by_key = {(p["satellite"], p["time_utc"]): p for p in merged}
    s1 = by_key[("SENTINEL-1C", iso(t0))]
    assert s1["confidence"] == "planned" and s1["mode"] == "IW" and s1["polarisation"] == "DV"
    s2 = by_key[("SENTINEL-2B", iso(t0))]
    assert s2["confidence"] == "planned" and "mode" not in s2
    extra = by_key[("SENTINEL-1C", iso(t0 + dt.timedelta(days=1)))]
    assert extra["confidence"] == "planned" and extra["mode"] == "EW" and "note" in extra


# ---------- Without orbit data ----------
def test_forecast_falls_back_to_esa_plans(monkeypatch):
    start = dt.datetime.now(UTC) + dt.timedelta(hours=6)

    def no_orbits(*args, **kwargs):
        raise RuntimeError("No TLEs: CelesTrak unreachable (ConnectTimeout) and nothing cached.")

    def plans(mission, aoi, window_start, window_end):
        takes = [_take("SENTINEL-1C", start, "IW")] if mission == "S1" else []
        return takes, {"plan_horizon_utc": {"SENTINEL-1C": forecast._iso(start + dt.timedelta(days=9))}}

    def no_clouds(aoi):
        raise RuntimeError("offline")

    monkeypatch.setattr(forecast, "predict_geometric", no_orbits)
    monkeypatch.setattr(forecast, "planned_takes", plans)
    monkeypatch.setattr(forecast, "cloud_series", no_clouds)
    result = forecast.forecast("-0.55,39.25,-0.25,39.55", days=3)
    assert [p["satellite"] for p in result["timeline"]] == ["SENTINEL-1C"]
    assert result["timeline"][0]["confidence"] == "planned"
    assert "orbit data unavailable" in result["timeline"][0]["note"]
    assert any("LANDSAT cannot be forecast" in warning for warning in result["warnings"])

    # Landsat alone has no plan to fall back on: the error stays
    with pytest.raises(RuntimeError, match="No TLEs"):
        forecast.forecast("-0.55,39.25,-0.25,39.55", days=3, missions=["LANDSAT"])


# ---------- Orbit sources: image file, CelesTrak, saved copies ----------
@pytest.fixture
def orbit_files(monkeypatch, tmp_path):
    """No image file, an empty cache and no CelesTrak or SatChecker failure yet; returns the orbits module."""
    from orbitcast import orbits
    monkeypatch.setattr(orbits, "SNAPSHOT_FILE", tmp_path / "image" / "orbits_snapshot.json")
    monkeypatch.setattr(orbits, "CACHE", tmp_path / "cache")
    monkeypatch.setattr(orbits, "_LAST_FAILURE", {"ts": 0.0, "error": ""})
    monkeypatch.setattr(orbits, "_SATCHECKER_FAILURE", {"ts": 0.0, "error": ""})
    return orbits


def _celestrak_down(orbits, monkeypatch):
    """CelesTrak and SatChecker time out; returns the list of download attempts, by source."""
    import httpx
    attempts = []

    def down(source):
        def download():
            attempts.append(source)
            raise httpx.ConnectTimeout("timed out")
        return download

    monkeypatch.setattr(orbits, "_download_celestrak", down("celestrak"))
    monkeypatch.setattr(orbits, "_download_satchecker", down("satchecker"))
    return attempts


def test_image_file_is_read_before_celestrak(orbit_files, monkeypatch):
    orbits = orbit_files
    attempts = _celestrak_down(orbits, monkeypatch)
    orbits.save_orbits(orbits.SNAPSHOT_FILE, {"SENTINEL-2A": TLE}, {"tle_fetched_utc": "2026-12-07T04:20:00Z"})
    tles, provenance = orbits.load_tles()
    assert tles == {"SENTINEL-2A": list(TLE)} and provenance["tle_saved_in"] == "image" and not attempts
    assert orbits.saved_origin(provenance)["copy"] == "saved in the image"


def test_old_image_file_asks_celestrak_once_then_waits(orbit_files, monkeypatch):
    orbits = orbit_files
    attempts = _celestrak_down(orbits, monkeypatch)
    orbits.save_orbits(orbits.SNAPSHOT_FILE, {"SENTINEL-2A": TLE}, {"tle_fetched_utc": "2026-12-04T04:20:00Z"})
    old = orbits.time.time() - 3 * 86400  # the daily rebuilds have been failing for 3 days
    saved = json.loads(orbits.SNAPSHOT_FILE.read_text())
    orbits.SNAPSHOT_FILE.write_text(json.dumps({**saved, "fetched_ts": old}))

    tles, provenance = orbits.load_tles()
    assert "SENTINEL-2A" in tles and provenance["warning"].startswith(
        "CelesTrak unreachable (ConnectTimeout); SatChecker unreachable (ConnectTimeout)")
    orbits.load_tles()
    assert attempts == ["celestrak", "satchecker"]  # neither asked again within RETRY_AFTER_S
    with pytest.raises(ValueError, match="not asked again before.*SatChecker"):  # single lookups wait too
        orbits.fetch_tle_by_norad(44072)


def test_nothing_saved_and_celestrak_down_keeps_the_users_tle_lines(orbit_files, monkeypatch):
    orbits = orbit_files
    _celestrak_down(orbits, monkeypatch)
    with pytest.raises(RuntimeError, match="none saved"):
        orbits.load_tles()
    with catalog.call_satellites([SPEC]) as names:
        sats, provenance = orbits.satellites(names)
    assert list(sats) == ["SAT-TEST"] and "none saved" in provenance["warning"]
    listing = forecast.catalogue()  # the catalogue is still listed, none of it can be forecast
    assert listing["satellites"] and all("warning" in row for row in listing["satellites"])


def test_old_orbits_are_flagged_then_not_used(orbit_files, monkeypatch):
    orbits = orbit_files
    age = (dt.datetime.now(UTC) - orbits.EarthSatellite(*TLE, "x", orbits.TS).epoch.utc_datetime()).days
    monkeypatch.setattr(orbits, "load_tles", lambda: ({"SENTINEL-2A": TLE, "SENTINEL-2B": TLE}, {}))
    monkeypatch.setattr(orbits, "ORBIT_WARN_AGE_DAYS", age - 1)
    sats, provenance = orbits.satellites(["SENTINEL-2A"])
    assert list(sats) == ["SENTINEL-2A"] and "SENTINEL-2A" in provenance["age_warning"]

    monkeypatch.setattr(orbits, "ORBIT_MAX_AGE_DAYS", age - 1)
    with pytest.raises(RuntimeError, match="older than"):
        orbits.satellites(["SENTINEL-2A", "SENTINEL-2B"])
    with catalog.call_satellites([SPEC]) as names:  # TLE lines given in the call are used whatever their age
        sats, provenance = orbits.satellites(["SENTINEL-2A", *names])
    assert list(sats) == ["SAT-TEST"] and provenance["too_old"] == ["SENTINEL-2A"]


def test_image_build_fails_without_celestrak_and_saves_a_full_download(orbit_files, monkeypatch):
    from orbitcast import snapshot
    orbits = orbit_files
    monkeypatch.setattr(snapshot, "SNAPSHOT_FILE", orbits.SNAPSHOT_FILE)

    def down():
        raise orbits.httpx.ConnectTimeout("timed out")

    monkeypatch.setattr(snapshot, "download_orbits", down)
    assert snapshot.main() == 1 and not orbits.SNAPSHOT_FILE.exists()
    monkeypatch.setattr(snapshot, "download_orbits", lambda: ({"SENTINEL-2A": TLE}, {"tle_fetched_utc": "t"}))
    assert snapshot.main() == 1 and not orbits.SNAPSHOT_FILE.exists()  # too few satellites: a broken answer
    full = {f"SAT {number}": TLE for number in range(snapshot.MIN_SATELLITES)} | {"SENTINEL-2A": TLE}
    monkeypatch.setattr(snapshot, "download_orbits", lambda: (full, {"tle_fetched_utc": "t"}))
    # ESA's S1 list cannot be downloaded: reported, and the build goes on
    monkeypatch.setattr(snapshot, "save_plans", lambda: {"S1": {"error": "ConnectTimeout: timed out"},
                                                         "S2": {"saved_utc": "t", "files": ["f"], "failed": []}})
    assert snapshot.main() == 0 and len(orbits.load_tles()[0]) == len(full)


def test_duplicate_names_keep_both_satellites():
    from orbitcast import orbits
    header = ("OBJECT_NAME,OBJECT_ID,EPOCH,MEAN_MOTION,ECCENTRICITY,INCLINATION,RA_OF_ASC_NODE,ARG_OF_PERICENTER,"
              "MEAN_ANOMALY,EPHEMERIS_TYPE,CLASSIFICATION_TYPE,NORAD_CAT_ID,ELEMENT_SET_NO,REV_AT_EPOCH,BSTAR,"
              "MEAN_MOTION_DOT,MEAN_MOTION_DDOT\n")
    row = ("OBJECT X,2026-001A,2026-12-04T06:12:35.040096,14.62034481,.00020147,97.9238,20.8648,146.4909,"
           "277.9939,0,U,{},999,43444,.72861458E-4,.321E-5,0\n")
    tles = orbits._parse_gp_csv(header + row.format(70001) + row.format(70002))
    assert sorted(tles) == ["OBJECT X", "OBJECT X [70002]"]


# ---------- Output ----------
def test_sources_name_where_each_satellite_orbit_came_from(monkeypatch):
    """One call mixing the image's CelesTrak copy, a live CelesTrak download and the user's TLE lines."""
    from orbitcast import orbits
    saved = {"tle_source": orbits.CELESTRAK_GP + "?GROUP=active&FORMAT=csv", "tle_fetched_utc": "2026-12-07T04:20:00Z",
             "tle_saved_in": "image"}
    monkeypatch.setattr(orbits, "load_tles", lambda: ({"SENTINEL-2A": TLE}, saved))
    live = (TLE[0].replace("41335", "46265"), TLE[1].replace("41335", "46265"))
    monkeypatch.setattr(orbits, "fetch_tle_by_name",
                        lambda name: ("SAOCOM 1-B", *live, orbits._live_origin(1796600000)))
    with catalog.call_satellites(["SENTINEL-2A", {"name": "SAOCOM 1-B", "swath_km": 300}, SPEC]) as names:
        provenance = orbits.satellites(names)[1]
        used = forecast.sources({**provenance, "cloud_source": "Open-Meteo",
                                 "S2_plan": {"plan_horizon_utc": {"SENTINEL-2A": "2026-12-14T18:00:00Z"}}})
    orbit_entries = [entry for entry in used if entry.get("gave", "").startswith("orbits")]
    assert [(e["source"], e.get("copy"), e["satellites"]) for e in orbit_entries] == [
        ("CelesTrak", "downloaded for this satellite", ["SAOCOM 1-B"]),
        ("TLE lines given by the user", None, ["SAT-TEST"]),
        ("CelesTrak", "saved in the image", ["SENTINEL-2A"])]
    assert orbit_entries[2]["as_of_utc"] == "2026-12-07T04:20:00Z" and orbit_entries[1]["as_of_utc"].startswith(
        "2026-12-03T05:30")  # the user's lines: their epoch
    # NORAD 46265 (SAOCOM-1B) and 41335 (Sentinel-3A) are in the CEOS file, which gives their sensor type
    assert [(entry["source"], entry.get("satellites")) for entry in used[3:]] == [
        ("CEOS MIM Database", ["SAOCOM 1-B", "SAT-TEST"]), ("ESA, Copernicus Sentinel Online", None), ("Open-Meteo", None)]
    assert used[4]["plan_until_utc"] == {"SENTINEL-2A": "2026-12-14T18:00:00Z"}
    assert "sha256" not in json.dumps(used) and "propagator" not in json.dumps(used)


def test_ceos_is_named_for_the_swaths_it_gave(ceos_and_saved):
    from orbitcast import orbits
    with catalog.call_satellites(["RCM 1"]) as names:
        used = forecast.sources(orbits.satellites(names)[1])
    assert {"source": "CEOS MIM Database", "url": "https://database.eohandbook.com", "licence": "CC BY 4.0",
            "gave": "swath and sensor type", "satellites": ["RCM 1"]} in used


def test_file_names_are_safe_and_unique():
    first, second = files._stem("../../etc/passwd.geojson", "x"), files._stem("../../etc/passwd.geojson", "x")
    assert "/" not in first and first.startswith("passwd_") and first != second
    assert files._stem("", "orbitcast_forecast").startswith("orbitcast_forecast_")


def test_save_outputs_writes_geojson_and_png():
    collection = {"type": "FeatureCollection", "features": [
        {"type": "Feature", "properties": {"role": "aoi"},
         "geometry": {"type": "Polygon", "coordinates": [[[-0.5, 39.3], [-0.3, 39.3], [-0.3, 39.5], [-0.5, 39.5],
                                                          [-0.5, 39.3]]]}},
        {"type": "Feature", "properties": {"role": "tasked_image", "confidence": "planned", "fill": "#0072B2",
                                           "stroke": "#0072B2", "fill-opacity": 0.25},
         "geometry": {"type": "Polygon", "coordinates": [[[-2, 37], [1, 37], [2, 42], [-1, 42], [-2, 37]]]}}]}
    saved = files.save_outputs(collection, "", "unit", "unit test")
    assert [entry["mime_type"] for entry in saved] == ["application/geo+json", "image/png"]
    png = Path(saved[1]["path"])
    assert png.read_bytes()[:8] == b"\x89PNG\r\n\x1a\n" and png.parent == files.OUTPUT_DIR


def test_celestrak_csv_becomes_tle_lines_also_for_six_digit_ids():
    from orbitcast import orbits
    csv_text = (
        "OBJECT_NAME,OBJECT_ID,EPOCH,MEAN_MOTION,ECCENTRICITY,INCLINATION,RA_OF_ASC_NODE,ARG_OF_PERICENTER,"
        "MEAN_ANOMALY,EPHEMERIS_TYPE,CLASSIFICATION_TYPE,NORAD_CAT_ID,ELEMENT_SET_NO,REV_AT_EPOCH,BSTAR,"
        "MEAN_MOTION_DOT,MEAN_MOTION_DDOT\n"
        "TERRA,1999-068A,2026-12-04T06:12:35.040096,14.62034481,.00020147,97.9238,20.8648,146.4909,277.9939,"
        "0,U,25994,999,43444,.72861458E-4,.321E-5,0\n"
        "FLOCK 4J-12,2026-227DA,2026-12-03T11:04:16.586112,15.17367341,.00027869,97.4371,45.8628,346.3432,"
        "13.7726,0,U,101287,999,950,.20026388E-3,.3932E-4,0\n")
    tles = orbits._parse_gp_csv(csv_text)
    # The same lines CelesTrak's TLE format gives for Terra; the 6-digit id in the Alpha-5 form.
    assert tles["TERRA"][0] == "1 25994U 99068A   26338.25873889  .00000321  00000-0  72861-4 0  9997"
    assert tles["FLOCK 4J-12"][0].startswith("1 A1287U 26227DA")
    assert [orbits.norad_of(line1) for line1, _ in tles.values()] == [25994, 101287]
    assert orbits._parse_gp_csv("No GP data found") == {}


# ---------- find_satellite, CEOS instruments, explanations when there is no pass ----------
RCM_TLE = (TLE[0].replace("41335", "44322"), TLE[1].replace("41335", "44322"))
CEOS_MISSIONS = (
    {"mission": "RCM-1", "full_name": "RADARSAT CONSTELLATION MISSION-1", "norad_id": 44322,
     "status": "Operational (nominal)",
     "instruments": [{"name": "SAR (RCM)", "type": "radar", "swath_km": 500, "incidence_deg": [17.3, 60.35],
                      "look": "right"}]},
    {"mission": "CBERS-4A", "full_name": "China Brazil Earth Resources Satellite - 4A", "aka": ["ZY-01-4A"],
     "norad_id": 44883, "status": "Operational (extended)",
     "instruments": [{"name": "MUX (CBERS-4A)", "type": "optical", "swath_km": 90},
                     {"name": "WFI (CBERS-4A)", "type": "optical", "swath_km": 690}]},
    {"mission": "EnMAP", "norad_id": 52159, "status": "Operational (extended)",
     "instruments": [{"name": "HSI", "type": "optical"}]},
    {"mission": "STELLA", "norad_id": 22824, "status": "Operational (extended)", "instruments": []},
    {"mission": "NISAR", "norad_id": 65053, "status": "Operational (nominal)",
     "instruments": [{"name": "L-band SAR (NISAR)", "type": "radar", "swath_km": 240, "incidence_deg": [34, 47],
                      "look": "left"},
                     {"name": "S-band SAR (NISAR)", "type": "radar", "swath_km": 400, "look": "left"}]},
    # Payloads hosted on the ISS share its NORAD id; the first has no imaging instrument.
    {"mission": "CATS-on-ISS", "norad_id": 25544, "status": "Mission complete", "instruments": []},
    {"mission": "DESIS-on-ISS", "norad_id": 25544, "status": "Operational (nominal)",
     "instruments": [{"name": "DESIS", "type": "optical", "swath_km": 30}]},
    {"mission": "SMAP", "norad_id": 40376, "status": "Operational (extended)",
     "instruments": [{"name": "SMAP Radar", "type": "radar", "incidence_deg": [40, 40], "look": "right"}]},
)


@pytest.fixture
def ceos_and_saved(monkeypatch):
    """Three CEOS missions; saved orbits holding RCM 1 only. Returns the ceos module."""
    from orbitcast import ceos, orbits
    monkeypatch.setattr(ceos, "_missions", lambda: CEOS_MISSIONS)
    monkeypatch.setattr(orbits, "load_tles", lambda: ({"RCM 1": RCM_TLE}, {}))
    return ceos


def test_find_satellite_by_other_name_part_or_id(ceos_and_saved):
    ceos = ceos_and_saved
    for query in ("RADARSAT Constellation Mission 1", "radarsat", "44322", "rcm-1",
                  "RADARSAT Constellation Mission RCM-1"):  # the last one: a known name inside the query
        assert len(ceos.find(query)["matches"]) == 1  # not STELLA, a word inside CONSTELLATION
        match = ceos.find(query)["matches"][0]
        assert match["name"] == "RCM 1" and match["norad_id"] == 44322 and match["orbit"] == "saved"
    assert "reaches" in match["instruments"][0]["swath"]  # radar: the band it can reach, from the saved orbit
    cbers = ceos.find("ZY-01-4A")["matches"][0]
    assert cbers["orbit"].startswith("not saved") and [i["name"] for i in cbers["instruments"]][1] == "WFI (CBERS-4A)"
    assert ceos.find("NOTASATELLITE")["note"] == "No satellite matches 'NOTASATELLITE'."


def test_name_only_satellite_gets_its_ceos_instrument(ceos_and_saved):
    with catalog.call_satellites(["RADARSAT Constellation Mission 1"]) as names:
        sensor = catalog.SENSORS[catalog.ACTIVE[names[0]]]
        note = catalog.call_notes()[0]
    assert note["orbit"] == "NORAD 44322: RCM 1 (found by name)" and "SAR (RCM): radar, reaches" in note["sensor"]
    assert 0 < sensor["near_km"] < sensor["far_km"] and sensor["optical"] is False  # right-looking radar band


def test_ceos_swath_choice_and_gaps(ceos_and_saved):
    ceos = ceos_and_saved
    near, far, optical, text = ceos.sensor_defaults(44883, TLE[1])
    assert (near, far, optical) == (-345, 345, True) and "other instruments: MUX (CBERS-4A) 90 km" in text
    assert ceos.sensor_defaults(44883, TLE[1], "mux")[:2] == (-45, 45)
    with pytest.raises(ValueError, match="no instrument 'LISS'"):
        ceos.sensor_defaults(44883, TLE[1], "LISS")
    with pytest.raises(ValueError, match="CEOS gives no swath for EnMAP"):
        ceos.sensor_defaults(52159, TLE[1])
    with pytest.raises(ValueError, match="no instrument data"):
        ceos.sensor_defaults(99999, TLE[1])
    # A radar with known incidence angles (a 254 km band at this altitude) wins over a wider one without them
    # (400 km, which would be centred).
    near, far, optical, text = ceos.sensor_defaults(65053, TLE[1])
    assert far < 0 and optical is False and text.startswith("L-band SAR (NISAR): radar, reaches 4")
    assert "taken as centred" in ceos.sensor_defaults(65053, TLE[1], "S-band")[3]


def test_a_wrong_norad_id_gives_way_to_the_saved_name(ceos_and_saved):
    with catalog.call_satellites([{"name": "RCM 1", "norad_id": 44401, "swath_km": 100}]):
        note = catalog.call_notes()[0]
    assert note["orbit"].startswith("NORAD 44322: RCM 1") and "NORAD 44401 is not among" in note["warning"]


def test_committed_ceos_file_has_radar_angles():
    from orbitcast import ceos
    ceos._missions.cache_clear()
    alos = ceos.mission_by_norad(39766)
    assert alos and alos["mission"] == "ALOS-2"
    assert any(i["type"] == "radar" and i.get("incidence_deg") for i in alos["instruments"])


def test_no_pass_is_explained():
    miss = {"time_utc": "t", "track_km_from_area": 120, "swath_km_to_cover": 260}
    # A catalogue satellite has a fixed swath: only the miss is stated.
    fixed = forecast.why_no_pass({"night": 3, "below_min_coverage": 1}, {"nearest_miss": {"SENTINEL-2A": miss}}, 10)
    assert "3 passes were at night" in fixed and "less than min_coverage_pct (10%)" in fixed
    assert "120 km from the area, outside its swath." in fixed and "260" not in fixed
    # A satellite defined in the call: the width that would cover the area, and that its tilt is unknown.
    with catalog.call_satellites([SPEC]):
        defined = forecast.why_no_pass({}, {"nearest_miss": {"SAT-TEST": miss}}, 10)
    assert "about 260 km wide" in defined and "no data on whether or how far SAT-TEST can tilt" in defined
    assert "No usable pass came near" in forecast.why_no_pass({}, {}, 10)
    dark = forecast.why_no_pass({}, {"only_dark_passes": {"SAT-TEST": {"passes": 2, "local_solar_time": "18:10"}}}, 10)
    assert "all 2 passes of SAT-TEST near the area are in darkness (local solar time 18:10)" in dark
    for text in (fixed, defined, dark, forecast.why_no_pass({}, {}, 10)):  # facts only, no instructions
        assert not any(word in text.lower() for word in ("do not", "tell the user", "say so", "try ", "lower "))
    with catalog.call_satellites([{**SPEC, "swath_km": 1}]) as names:  # a 1 km swath misses the area
        result = forecast.passes("-0.38,39.47", days=3, satellite_names=names)
    assert result["passes"] or result["note"]  # a result without passes says why


def test_find_lists_saved_satellites_ceos_does_not_know(ceos_and_saved, monkeypatch):
    from orbitcast import orbits
    starlink = (TLE[0].replace("41335", "45000"), TLE[1].replace("41335", "45000"))
    monkeypatch.setattr(orbits, "load_tles", lambda: ({"STARLINK-1234": starlink, "RCM 1": RCM_TLE}, {}))
    match = ceos_and_saved.find("STARLINK")["matches"][0]
    assert match == {"name": "STARLINK-1234", "norad_id": 45000, "orbit": "saved", "instruments": "none known"}
    assert ceos_and_saved.find("45000")["matches"][0]["name"] == "STARLINK-1234"

    # a six-digit NORAD id (Alpha-5 'A1287' in the TLE lines), by id and by name
    flock = (TLE[0].replace("41335", "A1287"), TLE[1].replace("41335", "A1287"))
    monkeypatch.setattr(orbits, "load_tles", lambda: ({"FLOCK 4Y-1": flock, "RCM 1": RCM_TLE}, {}))
    for query in ("101287", "FLOCK"):
        assert ceos_and_saved.find(query)["matches"] == [
            {"name": "FLOCK 4Y-1", "norad_id": 101287, "orbit": "saved", "instruments": "none known"}]


def test_payloads_sharing_a_norad_id_are_told_apart_by_name(ceos_and_saved):
    ceos = ceos_and_saved
    assert ceos.norad_for_name("DESIS-on-ISS") == 25544
    assert ceos.sensor_defaults(25544, TLE[1], name="DESIS-on-ISS")[3].startswith("DESIS: optical, 30 km")
    assert ceos.sensor_defaults(25544, TLE[1])[3].startswith("DESIS")  # no name: the mission with instruments
    match = ceos.find("DESIS")["matches"][0]
    assert match["name"] == "DESIS-on-ISS" and match["norad_id"] == 25544 and match["instruments"][0]["name"] == "DESIS"


def test_ceos_swaths_outside_plausible_bounds_are_unknown(ceos_and_saved):
    ceos = ceos_and_saved
    with pytest.raises(ValueError, match="CEOS gives no swath for SMAP"):  # radar band of zero width
        ceos.sensor_defaults(40376, TLE[1])
    assert ceos._geometry({"name": "AMI", "type": "optical", "swath_km": 22000}, 35786) is None  # geostationary


def test_find_describes_a_radar_without_saved_orbit_by_its_angles(ceos_and_saved):
    nisar = ceos_and_saved.find("NISAR")["matches"][0]
    assert nisar["orbit"].startswith("not saved")
    assert nisar["instruments"][0]["swath"] == ("radar, incidence 34-47 deg, left of the track; one image covers up "
                                                "to 240 km")


def test_settings_of_a_name_only_satellite_are_kept(ceos_and_saved):
    with catalog.call_satellites([{"name": "RCM 1", "descending_only": True, "latency_h": 3}]) as names:
        sensor, mission = catalog.SENSORS[catalog.ACTIVE[names[0]]], catalog.ACTIVE[names[0]]
        latency = catalog.LATENCY_H[mission]
    assert sensor["descending_only"] is True and latency == 3 and sensor["optical"] is False


def test_sensor_type_comes_from_ceos_when_only_the_swath_is_given(ceos_and_saved):
    with catalog.call_satellites([{"name": "RCM 1", "swath_km": 350}]) as names:
        sensor = catalog.SENSORS[catalog.ACTIVE[names[0]]]
        note = catalog.call_notes()[0]
    assert sensor["optical"] is False and (sensor["near_km"], sensor["far_km"]) == (-175, 175)
    assert note["sensor"] == "radar: sensor type from CEOS, swath given in the call"


def test_passes_esa_did_not_plan_are_explained():
    note = forecast.why_no_pass({"S1_no_data_take_in_esa_plan": 2}, {}, 10)
    assert note == "ESA's plan has no data take for 2 S1 passes within its horizon, so they are not acquired."


def test_an_older_saved_copy_is_one_source_whatever_the_warning_says():
    from orbitcast import orbits
    base = {"tle_source": orbits.CELESTRAK_GP + "?GROUP=active", "tle_fetched_utc": "2026-12-03T10:00:00Z",
            "tle_saved_in": "image"}
    first = orbits.saved_origin({**base, "warning": "CelesTrak unreachable (ConnectTimeout)"})
    later = orbits.saved_origin({**base, "warning": "CelesTrak unreachable; not asked again before 17:04 UTC"})
    assert first == later and first["copy"] == ("saved in the image, older copy used while the orbit sources are "
                                                "unreachable")


# ---------- ESA plans: the copy saved in the image, ESA, the built-in list ----------
def _plan_page(*windows: tuple[str, dt.datetime, dt.datetime]) -> str:
    """ESA plan list page linking one Sentinel-1 plan file per (unit, start, stop)."""
    stamp = "%Y%m%dt%H%M%S"
    return "".join(f'<a href="/documents/d/sentinel/s1{unit}_mp_user_{start:{stamp}}_{stop:{stamp}}">plan</a>'
                   for unit, start, stop in windows)


def _save_plan_list(page: str, saved_utc: str) -> None:
    """Put an S1 plan list in the image folder, as save_plans does."""
    from orbitcast import plans
    plans.SAVED_PLAN_DIR.mkdir(parents=True, exist_ok=True)
    (plans.SAVED_PLAN_DIR / "index_S1.html").write_text(page)
    plans.SAVED_MANIFEST.write_text(json.dumps({"S1": {"saved_utc": saved_utc}}))


def _esa(monkeypatch, page: str | None) -> list[int]:
    """ESA answers with `page`, or times out when it is None; returns the list of requests."""
    from orbitcast import plans
    requests = []

    class Response:
        text = page

        def raise_for_status(self) -> None:
            pass

    def get(*args, **kwargs):
        requests.append(1)
        if page is None:
            raise plans.httpx.ConnectTimeout("timed out")
        return Response()

    monkeypatch.setattr(plans.httpx, "get", get)
    monkeypatch.setattr(plans, "_index_failed_at", {})
    return requests


def test_saved_plan_list_is_read_without_asking_esa(monkeypatch):
    from orbitcast import plans
    now = dt.datetime.now(UTC).replace(microsecond=0)
    requests = _esa(monkeypatch, None)
    _save_plan_list(_plan_page(("c", now - dt.timedelta(days=2), now + dt.timedelta(days=18))), "2026-12-09T04:20:00Z")
    files, info = plans.plan_index("S1")
    assert [plan_file["satellite"] for plan_file in files] == ["SENTINEL-1C"] and not requests
    assert (info["copy"], info["as_of_utc"]) == ("saved in the image", "2026-12-09T04:20:00Z")


def test_saved_plan_list_past_its_plans_asks_esa_once_then_waits(monkeypatch):
    from orbitcast import plans
    now = dt.datetime.now(UTC).replace(microsecond=0)
    old_page = _plan_page(("c", now - dt.timedelta(days=20), now - dt.timedelta(hours=1)))
    _save_plan_list(old_page, forecast._iso(now - dt.timedelta(days=19)))  # the builds failed for 19 days
    requests = _esa(monkeypatch, None)
    files, info = plans.plan_index("S1")
    assert len(files) == 1 and info["copy"] == "saved in the image, older copy used while ESA is unreachable"
    plans.plan_index("S1")
    assert len(requests) == 1  # not asked again within INDEX_RETRY_S

    new_page = _plan_page(("c", now - dt.timedelta(days=1), now + dt.timedelta(days=20)))
    requests = _esa(monkeypatch, new_page)  # ESA is back, 15 min later
    files, info = plans.plan_index("S1")
    assert len(requests) == 1 and info["copy"] == "downloaded by the server"
    assert files[0]["stop"] == now + dt.timedelta(days=20)


def test_catalogue_is_built_once_and_swapped_in_one_step(monkeypatch):
    from orbitcast import plans
    now = dt.datetime.now(UTC)
    reads = []

    def plan_index(mission):
        reads.append(mission)
        return ([{"satellite": f"SENTINEL-{mission[1]}X", "stop": now + dt.timedelta(days=5)}],
                {"index_status": "saved in the image"})

    monkeypatch.setattr(plans, "plan_index", plan_index)
    before = catalog.ACTIVE._base
    catalog.ensure_catalog()
    catalog.ensure_catalog()
    assert reads == ["S1", "S2"]  # built once
    assert {"SENTINEL-1X", "SENTINEL-2X", "LANDSAT 9"} <= set(catalog.ACTIVE) and before  # old dict left whole

    def unreachable(mission):
        raise RuntimeError("ESA S1 plan index unreachable")

    monkeypatch.setattr(plans, "plan_index", unreachable)
    catalog.refresh_catalog()
    assert set(catalog.ESA_FALLBACK) <= set(catalog.ACTIVE)
    assert catalog._catalog_expires - plans.time.time() <= catalog.CATALOG_FALLBACK_AGE_S  # tried again soon


def test_esa_sources_name_the_copy_of_the_plans():
    image = {"copy": "saved in the image", "as_of_utc": "2026-12-09T04:20:00Z"}
    downloaded = {"copy": "downloaded by the server", "as_of_utc": "2026-12-09T10:00:00Z"}
    used = forecast.sources({"S1_plan": {"plan_horizon_utc": {"SENTINEL-1C": "2026-12-26T20:13:00Z"},
                                         "plan_copy": image},
                             "S2_plan": {"plan_horizon_utc": {"SENTINEL-2A": "2026-12-14T18:00:00Z"},
                                         "plan_copy": downloaded}})
    assert [(entry["copy"], entry["as_of_utc"], list(entry["plan_until_utc"])) for entry in used] == [
        ("saved in the image", "2026-12-09T04:20:00Z", ["SENTINEL-1C"]),
        ("downloaded by the server", "2026-12-09T10:00:00Z", ["SENTINEL-2A"])]
    # observed_areas gives all horizons together and the copy per mission
    used = forecast.sources({"plan_horizon_utc": {"SENTINEL-1C": "2026-12-26T20:13:00Z",
                                                  "SENTINEL-2A": "2026-12-14T18:00:00Z"},
                             "plan_copies": {"S1": image, "S2": image}})
    assert len(used) == 1 and used[0]["copy"] == "saved in the image" and len(used[0]["plan_until_utc"]) == 2


def test_image_build_saves_the_plans_that_reach_now(monkeypatch):
    from orbitcast import plans
    now = dt.datetime.now(UTC).replace(microsecond=0)
    day = dt.timedelta(days=1)
    windows = {"older": ("c", now - 10 * day, now + 10 * day), "current": ("c", now - 2 * day, now + 18 * day),
               "next": ("c", now + day, now + 21 * day), "ended": ("d", now - 21 * day, now - day)}
    _esa(monkeypatch, _plan_page(*windows.values()))
    names = {f"s1{unit}_mp_user_{start:%Y%m%dt%H%M%S}_{stop:%Y%m%dt%H%M%S}": key
             for key, (unit, start, stop) in windows.items()}
    failing: set[str] = set()

    def download(plan_file, directory):
        if names[plan_file["file"]] in failing:
            raise RuntimeError("404 Not Found")
        (directory / f"{plan_file['file'].lower()}.kml").write_text("<kml/>")

    monkeypatch.setattr(plans, "download_plan", download)
    monkeypatch.setattr(plans, "plan_placemarks", lambda plan_file, kml_path: [])
    report = plans.save_plans(now)
    assert [names[name] for name in report["S1"]["files"]] == ["next", "current"]  # newest back to now

    failing.add("current")  # its download fails: the older one covers now instead
    report = plans.save_plans(now)
    assert [names[name] for name in report["S1"]["files"]] == ["next", "older"] and report["S1"]["failed"]
    assert json.loads(plans.SAVED_MANIFEST.read_text())["S1"]["saved_utc"] == forecast._iso(now)


# ---------- SatChecker: the orbit source when CelesTrak does not answer ----------
class _FakeHttp:
    """httpx.Client stand-in: answers by URL from `routes` ({url: content or exception}), recording each URL."""

    def __init__(self, routes: dict[str, Any], asked: list[str]) -> None:
        self.routes, self.asked = routes, asked

    def __call__(self, *args, **kwargs) -> _FakeHttp:
        return self

    def __enter__(self) -> _FakeHttp:
        return self

    def __exit__(self, *exc) -> None:
        pass

    def get(self, url: str, params: dict[str, Any] | None = None):
        import httpx
        self.asked.append(url)
        answer = self.routes.get(url, httpx.ConnectTimeout("timed out"))
        if isinstance(answer, Exception):
            raise answer
        content = answer if isinstance(answer, bytes) else json.dumps(answer).encode()
        return httpx.Response(200, content=content, request=httpx.Request("GET", url))


def _satchecker_zip(rows: list[tuple[str, str, str, str, str]]) -> bytes:
    """SatChecker's tles-at-epoch zip: one CSV of (name, NORAD id, line1, line2, data_source)."""
    import io
    import zipfile
    text = "satellite_name,satellite_id,tle_line1,tle_line2,epoch,date_collected,data_source\n" + "".join(
        f"{name},{norad},{line1},{line2},2026-12-09 04:18:34 UTC,2026-12-09 08:32:02 UTC,{source}\n"
        for name, norad, line1, line2, source in rows)
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("tle_data.csv", text)
    return buffer.getvalue()


def test_satchecker_gives_all_orbits_when_celestrak_does_not_answer(orbit_files, monkeypatch):
    orbits = orbit_files
    kuiper = (TLE[0].replace("41335", "A1459"), TLE[1].replace("41335", "A1459"))
    archive = _satchecker_zip([("SENTINEL 2A", "40697", *TLE, "spacetrack"),
                               ("KUIPER-00535", "101459", *kuiper, "celestrak"),
                               ("FENGYUN 1C DEB", "29000", *TLE, "spacetrack"),   # debris: left out
                               ("SENTINEL 2A", "40698", *TLE, "spacetrack")])    # same name: id added
    asked: list[str] = []
    monkeypatch.setattr(orbits.httpx, "Client", _FakeHttp({orbits.SATCHECKER_ALL: archive}, asked))
    tles, provenance = orbits.load_tles()
    assert asked == [orbits.CELESTRAK_GP, orbits.SATCHECKER_ALL]
    assert sorted(tles) == ["KUIPER-00535", "SENTINEL 2A", "SENTINEL 2A [40698]"]
    assert orbits.norad_of(tles["KUIPER-00535"][0]) == 101459
    assert orbits.saved_origin(provenance) == {
        "source": "SatChecker (IAU CPS)", "url": "https://satchecker.cps.iau.org", "data_from": "CelesTrak, Space-Track",
        "as_of_utc": provenance["tle_fetched_utc"], "copy": "downloaded by the server"}
    assert list(orbits.load_tles()[0]) == list(tles) and len(asked) == 2  # kept in the runtime cache


def test_satchecker_names_match_the_catalogue(orbit_files, monkeypatch):
    orbits = orbit_files
    monkeypatch.setattr(orbits, "load_tles", lambda: ({"SENTINEL 2A": TLE, "SENTINEL 2B": TLE}, {}))
    sats, _ = orbits.satellites(["SENTINEL-2A", "SENTINEL-2B"])  # SatChecker's spelling, the catalogue's names
    assert sorted(sats) == ["SENTINEL-2A", "SENTINEL-2B"]


def test_image_build_takes_satchecker_orbits_when_celestrak_is_down(orbit_files, monkeypatch):
    from orbitcast import snapshot
    orbits = orbit_files
    monkeypatch.setattr(snapshot, "SNAPSHOT_FILE", orbits.SNAPSHOT_FILE)
    monkeypatch.setattr(snapshot, "save_plans", lambda: {})
    rows = [(f"SAT {number}", str(10000 + number), *TLE, "spacetrack") for number in range(snapshot.MIN_SATELLITES)]
    monkeypatch.setattr(orbits.httpx, "Client", _FakeHttp({orbits.SATCHECKER_ALL: _satchecker_zip(rows)}, []))
    assert snapshot.main() == 0
    tles, provenance = orbits.load_tles()
    assert len(tles) == snapshot.MIN_SATELLITES and orbits.saved_origin(provenance)["source"] == "SatChecker (IAU CPS)"


def test_one_satellite_from_satchecker_when_celestrak_is_down(orbit_files, monkeypatch):
    orbits = orbit_files
    orbits.save_orbits(orbits.SNAPSHOT_FILE, {"SENTINEL-3A": TLE}, {"tle_fetched_utc": "2026-12-09T04:20:00Z"})
    orbits._LAST_FAILURE.update(ts=orbits.time.time(), error="ConnectTimeout")  # CelesTrak failed a minute ago
    nearest = [{"orbital_data": [{"satellite_name": "SENTINEL 2A", "satellite_id": 40697, "data_source": "spacetrack",
                                  "tle_line1": TLE[0], "tle_line2": TLE[1]}]}]
    asked: list[str] = []
    monkeypatch.setattr(orbits.httpx, "Client", _FakeHttp({
        orbits.SATCHECKER_ONE: nearest,
        orbits.SATCHECKER_IDS: {"count": 1, "data": [{"name": "SENTINEL-2A", "norad_id": 40697}]}}, asked))
    name, line1, _, origin = orbits.fetch_tle_by_norad(40697)
    assert (name, line1) == ("SENTINEL 2A", TLE[0]) and asked == [orbits.SATCHECKER_ONE]
    assert (origin["source"], origin["data_from"], origin["copy"]) == (
        "SatChecker (IAU CPS)", "Space-Track", "downloaded for this satellite")
    assert orbits.fetch_tle_by_name("Sentinel-2A")[0] == "SENTINEL 2A"  # its exact name gives the NORAD id

    monkeypatch.setattr(orbits.httpx, "Client", _FakeHttp({}, asked))  # SatChecker down too: both named
    with pytest.raises(ValueError, match=r"CelesTrak unreachable.*SatChecker unreachable \(ConnectTimeout\)"):
        orbits.fetch_tle_by_norad(43641)
