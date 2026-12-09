"""
Logic behind the forecast tools: combines orbits, ESA plans and clouds into the results server.py returns.

    forecast          forecast_observations: orbit passes -> ESA plan labels (merge) -> cloud labels for optical
                      passes -> timeline sorted by time + next usable image per mission
    merge             a pass inside an ESA data take (+-3 min) is 'planned'; inside the plan horizon without one
                      it is dropped (no image will exist); beyond the horizon it stays 'geometric'
    passes / acquisition_plan / revisits / catalogue
                      backends of predict_passes, get_acquisition_plan, next_revisit_after, list_eo_satellites
    sync_plans        reads ESA's current plans ahead of time, the image copy or else a download (server start-up
                      warm-up; not a tool)
    sources           the compact data-source summary tools return instead of the full provenance
    window            start/end/days -> UTC window; past dates are rejected

Functions return plain dicts and raise ValueError with a fix-it message; server.py turns that into JSON.
"""

import datetime as dt
import json
from typing import Any

from shapely.geometry.base import BaseGeometry

from . import ceos
from .catalog import (
    ACTIVE,
    CATALOG_INFO,
    LATENCY_H,
    SENSORS,
    available_utc,
    call_ceos,
    call_tles,
    select_satellites,
    source_of,
)
from .clouds import cloud_at, cloud_series
from .config import MAX_HORIZON_DAYS
from .geo import UTC, _iso, area_km2, parse_aoi, parse_time
from .orbits import predict_geometric, satellites
from .plans import (
    PLAN_INDEX,
    _bad_plan_urls,
    download_plan,
    plan_index,
    planned_takes,
)


def window(start: str, end: str, default_days: float, days: float = 0) -> tuple[dt.datetime, dt.datetime]:
    """
    (start, end) as UTC datetimes. Past windows are rejected with today's date in the error.

    Args:
        start: ISO UTC time; empty = now.
        end: ISO UTC time; empty = start + `days`.
        default_days: window length when neither `end` nor `days` is given.
        days: window length in days.
    """
    now = dt.datetime.now(UTC).replace(microsecond=0)
    s = parse_time(start, now)
    e = parse_time(end, s + dt.timedelta(days=days if days and days > 0 else default_days))
    today = f"Today is {now:%Y-%m-%d} (UTC)."
    if s < now - dt.timedelta(days=1):
        raise ValueError(f"start {_iso(s)} is in the past. {today} OrbitCast only forecasts: it cannot tell what "
                         "was already imaged. Past images are in the archives (Sentinel: "
                         "https://browser.dataspace.copernicus.eu, Landsat: https://earthexplorer.usgs.gov). An "
                         "empty start means now; days=N gives the next N days.")
    if e <= s:
        raise ValueError(f"end {_iso(e)} is not after start {_iso(s)}. {today} days=N gives N days from start.")
    return s, e


ESA_PLANS = {"source": "ESA, Copernicus Sentinel Online", "url": "https://sentinels.copernicus.eu",
             "gave": "Sentinel-1/2 acquisition plans"}
OPEN_METEO = {"source": "Open-Meteo", "url": "https://open-meteo.com", "licence": "CC BY 4.0",
              "gave": "cloud forecast at the pass times"}


def sources(provenance: dict[str, Any]) -> list[dict[str, Any]]:
    """
    The data sources a result used, one entry each with its link, for the answer to name: where each
    satellite's orbit came from (CelesTrak with the date of its copy, or TLE lines the user gave), the CEOS MIM
    database for swaths it gave, ESA's plans with their horizon, Open-Meteo for clouds. File names, hashes and
    sensor models stay out.

    Args:
        provenance: provenance from predict_geometric / satellites / planned_takes / cloud_series (S1/S2 plans
            under 'S1_plan' / 'S2_plan', or 'plan_horizon_utc').
    """
    entries: dict[str, dict[str, Any]] = {}  # one entry per distinct orbit origin, listing its satellites
    for sat_name, origin in sorted(provenance.get("orbit_sources", {}).items()):
        key = json.dumps(origin, sort_keys=True)
        entries.setdefault(key, {**origin, "gave": "orbits (TLE), propagated with SGP4", "satellites": []})
        entries[key]["satellites"].append(sat_name)
    used = list(entries.values())
    from_ceos = sorted(call_ceos() & set(provenance.get("orbit_sources", {})))
    if from_ceos:
        used.append({**ceos.SOURCE, "gave": "swath and sensor type", "satellites": from_ceos})
    # ESA's plans: one entry per copy of the plan lists (saved in the image or downloaded, with its date).
    plan_parts = [(provenance[f"{mission}_plan"].get("plan_horizon_utc", {}),
                   provenance[f"{mission}_plan"].get("plan_copy", {}))
                  for mission in ("S1", "S2") if f"{mission}_plan" in provenance]
    plan_parts += [({sat: horizon}, provenance.get("plan_copies", {}).get(ACTIVE.get(sat), {}))
                   for sat, horizon in provenance.get("plan_horizon_utc", {}).items()]
    plan_entries: dict[str, dict[str, Any]] = {}
    for horizons, plan_copy in plan_parts:
        if horizons:
            entry = plan_entries.setdefault(json.dumps(plan_copy, sort_keys=True),
                                            {**ESA_PLANS, **plan_copy, "plan_until_utc": {}})
            entry["plan_until_utc"].update(horizons)
    used += list(plan_entries.values())
    if provenance.get("cloud_source"):
        used.append(OPEN_METEO)
    return used


def orbit_problems(provenance: dict[str, Any]) -> list[str]:
    """
    Orbit data problems for the model: satellites without orbit, orbits too old to use or aging, no saved copy.

    Args:
        provenance: provenance from satellites / predict_geometric.
    """
    problems = []
    if provenance.get("no_orbit_data"):
        problems.append(f"no orbit data, not forecast: {', '.join(provenance['no_orbit_data'])}")
    if provenance.get("too_old"):
        problems.append(f"orbits older than 14 days, not used: {', '.join(provenance['too_old'])}")
    if provenance.get("age_warning"):
        problems.append(provenance["age_warning"])
    if provenance.get("warning"):
        problems.append(provenance["warning"])
    return problems


def describe_sources(result: dict[str, Any], provenance: dict[str, Any]) -> dict[str, Any]:
    """
    Add `sources` (and `orbit_warnings` when the orbit data has problems) to a tool result; returns the result.

    Args:
        result: the tool result.
        provenance: the full provenance behind it.
    """
    result["sources"] = sources(provenance)
    if problems := orbit_problems(provenance):
        result["orbit_warnings"] = problems
    return result


def why_no_pass(skipped: dict[str, int], provenance: dict[str, Any], min_coverage_pct: float) -> str:
    """
    Why passes are missing, for a result without passes or with a satellite that has none: night passes, passes
    below min_coverage_pct, ascending passes not acquired, Sentinel passes without a data take in ESA's plan,
    each satellite's closest usable miss or that all its passes near the area were dark; else that no usable
    pass came near.

    Args:
        skipped: skipped counts from predict_geometric.
        provenance: its provenance ('nearest_miss', 'only_dark_passes').
        min_coverage_pct: the coverage minimum used.
    """
    parts = []
    if skipped.get("night"):
        parts.append(f"{skipped['night']} passes were at night, when an optical sensor cannot image")
    if skipped.get("below_min_coverage"):
        parts.append(f"{skipped['below_min_coverage']} passes covered less than min_coverage_pct "
                     f"({min_coverage_pct:g}%) of the area")
    if skipped.get("ascending_not_acquired"):
        parts.append(f"{skipped['ascending_not_acquired']} passes were ascending, which this sensor does not acquire")
    for key, count in sorted(skipped.items()):
        if key.endswith("_no_data_take_in_esa_plan") and count:
            parts.append(f"ESA's plan has no data take for {count} {key.split('_')[0]} passes within its horizon, "
                         "so they are not acquired")
    defined = call_tles()  # satellites defined in this call: their swath is an instrument swath, not a fixed one
    for sat_name, miss in provenance.get("nearest_miss", {}).items():
        text = (f"{sat_name}'s closest usable pass ({miss['time_utc']}) has its ground track "
                f"{miss['track_km_from_area']} km from the area, outside its swath")
        if sat_name in defined:
            text += (f"; a swath centred on the track would have to be about {miss['swath_km_to_cover']} km wide to "
                     f"cover the area; OrbitCast has no data on whether or how far {sat_name} can tilt")
        parts.append(text)
    for sat_name, dark in provenance.get("only_dark_passes", {}).items():
        parts.append(f"all {dark['passes']} passes of {sat_name} near the area are in darkness (local solar time "
                     f"{dark['local_solar_time']}), so none gives an optical image; in the same season its passes "
                     "here keep the same lighting")
    if not parts:
        parts.append("No usable pass came near the area in this window (optical sensors image in daylight only; "
                     "descending_only keeps descending passes only)")
    return "; ".join(parts) + "."


def is_optical(p: dict[str, Any]) -> bool:
    """
    True for optical passes (the only ones the cloud forecast affects).

    Args:
        p: a pass from predict_geometric.
    """
    return SENSORS.get(p.get("mission"), {}).get("optical", False)


def merge(geo: list[dict[str, Any]], takes: list[dict[str, Any]], horizon: dict[str, str],
          extra_note: str = "in ESA plan; orbit prediction puts the area at the swath edge"
          ) -> tuple[list[dict[str, Any]], int]:
    """
    Label S1/S2 passes: 'planned' if inside a data take (+-3 min), else 'geometric'.

    Passes inside the plan horizon with no data take are dropped (no image will exist). Unmatched data takes are
    added as extra 'planned' entries. Returns (passes, number dropped).

    Args:
        geo: passes from predict_geometric.
        takes: data takes from planned_takes.
        horizon: satellite -> last time its plans cover (ISO UTC).
        extra_note: note on the data takes added without a matching pass.
    """
    used, dropped = set(), set()
    for k, p in enumerate(geo):
        if p["mission"] not in ("S1", "S2"):
            continue
        t = parse_time(p["time_utc"])
        for i, q in enumerate(takes):
            if i in used or q["satellite"] != p["satellite"]:
                continue
            lo, hi = q["start"] - dt.timedelta(minutes=3), (q["end"] or q["start"]) + dt.timedelta(minutes=3)
            if lo <= t <= hi:
                used.add(i)
                p.update(confidence="planned", relative_orbit=q["relative_orbit"], datatake=q["datatake"])
                if p["mission"] == "S1":  # S2 keeps only nominal takes: its mode (NOBS) says nothing
                    p["mode"] = q["mode"]
                if q["polarisation"]:
                    p["polarisation"] = q["polarisation"]
                break
        else:
            h = horizon.get(p["satellite"])
            if h and t <= parse_time(h):
                dropped.add(k)  # ESA scheduled no data take: no image will exist
    extra = [{"time_utc": _iso(q["start"]), "satellite": q["satellite"], "mission": ACTIVE.get(q["satellite"], "?"),
              "sensor_type": "optical" if SENSORS.get(ACTIVE.get(q["satellite"]), {}).get("optical") else "SAR",
              "coverage_pct": q["plan_coverage_pct"], "relative_orbit": q["relative_orbit"],
              **({"mode": q["mode"]} if ACTIVE.get(q["satellite"]) == "S1" else {}),
              "expected_available_utc": _iso(available_utc(ACTIVE.get(q["satellite"], "?"), q["end"] or q["start"])),
              "confidence": "planned", "note": extra_note}
             for i, q in enumerate(takes) if i not in used]
    return [p for k, p in enumerate(geo) if k not in dropped] + extra, len(dropped)


def catalogue() -> dict[str, Any]:
    """Satellites that can be forecast now, with source, sensor model and TLE age (list_eo_satellites tool)."""
    try:
        sats, prov = satellites()
    except RuntimeError as ex:  # no orbit data at all: still list the catalogue, none can be forecast
        sats, prov = {}, {"warning": str(ex)}
    now = dt.datetime.now(UTC)
    rows = []
    for n in sorted(ACTIVE):
        s = SENSORS[ACTIVE[n]]
        row = {"satellite": n, "mission": ACTIVE[n], "source": source_of(n), "sensor": s["sensor"],
               "sensor_type": "optical" if s["optical"] else "SAR",
               "swath_km_from_track": [round(s["near_km"]), round(s["far_km"])],
               "repeat_days": s["repeat_days"] or None, "typical_latency_h": LATENCY_H.get(ACTIVE[n], 24.0)}
        if n in sats:
            row["tle_age_days"] = round((now - sats[n].epoch.utc_datetime()).total_seconds() / 86400, 2)
        else:
            row["warning"] = "no orbit data (TLE) found: cannot be forecast"
        rows.append(row)
    result = describe_sources({"satellites": rows, "catalogue": CATALOG_INFO}, prov)
    if any(row["source"] == "ESA acquisition plans" for row in rows):
        copies = {json.dumps(plan_copy, sort_keys=True) for plan_copy in CATALOG_INFO.get("esa_copies", {}).values()}
        result["sources"] += [{**ESA_PLANS, "gave": "the Sentinel-1/2 units ESA plans for", **json.loads(plan_copy)}
                              for plan_copy in sorted(copies or {"{}"})]
    return result


def passes(aoi: str, start: str = "", end: str = "", satellite_names: list[str] | None = None,
           min_coverage_pct: float = 10.0, days: float = 0) -> dict[str, Any]:
    """
    Orbit-only overpasses of an area, default 7 days (predict_passes tool).

    Args:
        aoi: area of interest (bbox, point or GeoJSON).
        start, end: window in ISO UTC; empty start = now.
        satellite_names: satellites to include; default the whole catalogue.
        min_coverage_pct: minimum % of the area a pass must cover.
        days: window length, instead of `end`.
    """
    g = parse_aoi(aoi)
    s, e = window(start, end, 7, days)
    found, skipped, prov = predict_geometric(g, s, e, satellite_names, min_coverage_pct)
    result = describe_sources({"window": [_iso(s), _iso(e)], "aoi_km2": round(area_km2(g)), "passes": found,
                               "skipped": skipped}, prov)
    if (not found or prov.get("nearest_miss") or prov.get("only_dark_passes")) and (note := why_no_pass(skipped, prov, min_coverage_pct)):
        result["note"] = note
    return result


def acquisition_plan(mission: str, aoi: str, start: str = "", end: str = "", days: float = 0) -> dict[str, Any]:
    """
    ESA data takes over an area, default 10 days (get_acquisition_plan tool).

    Args:
        mission: 'S1' or 'S2' (also 'Sentinel-1' / 'Sentinel-2').
        aoi: area of interest (bbox, point or GeoJSON).
        start, end: window in ISO UTC; empty start = now.
        days: window length, instead of `end`.
    """
    m = mission.upper().replace("SENTINEL-", "S").replace("SENTINEL", "S")
    if m not in PLAN_INDEX:
        raise ValueError("mission must be 'S1' or 'S2' (ESA publishes plans only for these).")
    g = parse_aoi(aoi)
    s, e = window(start, end, 10, days)
    takes, prov = planned_takes(m, g, s, e)
    rows = [{"datatake_start_utc": _iso(q["start"]), "datatake_end_utc": _iso(q["end"]) if q["end"] else None,
             "satellite": q["satellite"], "mode": q["mode"], "polarisation": q["polarisation"],
             "relative_orbit": q["relative_orbit"], "coverage_pct": q["plan_coverage_pct"],
             "expected_available_utc": _iso(available_utc(m, q["end"] or q["start"])), "confidence": "planned"}
            for q in takes]
    return {"window": [_iso(s), _iso(e)], "planned": rows, "warnings": prov.get("warnings", []),
            "sources": sources({f"{m}_plan": prov})}


def sync_plans(missions: list[str] | None = None, days_ahead: float = 10,
               force_refresh: bool = False) -> dict[str, Any]:
    """
    Pre-download ESA plans and report each satellite's plan horizon (warm-up at server start-up).

    Args:
        missions: 'S1' and/or 'S2'; default both.
        days_ahead: download the plans covering this many days from now.
        force_refresh: re-download the plan list and files even if cached.
    """
    now = dt.datetime.now(UTC)
    end = now + dt.timedelta(days=days_ahead)
    report = {}
    for m in [x.upper() for x in (missions or ["S1", "S2"])]:
        if m not in PLAN_INDEX:
            raise ValueError(f"Unsupported mission {m}; ESA publishes plans for S1 and S2 only.")
        files, prov = plan_index(m, refresh=force_refresh)
        sats = {}
        for f in sorted(files, key=lambda x: x["start"], reverse=True):
            if f["satellite"] not in ACTIVE or f["stop"] < now or f["start"] > end:
                continue
            if sats.get(f["satellite"], {}).get("ok") and sats[f["satellite"]]["covered_from"] <= now:
                continue  # this satellite is already covered from now onward by a newer file
            if force_refresh:
                _bad_plan_urls.pop(f["url"], None)
            entry = sats.setdefault(f["satellite"], {"files": [], "horizon": None, "covered_from": f["start"],
                                                      "ok": False})
            try:
                st = download_plan(f, force=force_refresh)
                entry["files"].append({"file": f["file"], "status": st["status"], "bytes": st["bytes"]})
                entry["ok"] = True
                entry["horizon"] = max(entry["horizon"] or f["stop"], f["stop"])
                entry["covered_from"] = min(entry["covered_from"], f["start"])
            except Exception as e:
                err = "404 Not Found (broken link on ESA's page)" if "404" in str(e) else str(e).splitlines()[0]
                entry["files"].append({"file": f["file"], "status": "failed", "error": err})
        report[m] = {**prov, "satellites": {k: {"plan_horizon_utc": _iso(v["horizon"]) if v["horizon"] else None,
                                                "files": v["files"]} for k, v in sats.items()}}
    return {"missions": report, "catalogue": CATALOG_INFO}


def forecast(aoi: str, start: str = "", end: str = "", missions: list[str] | None = None,
             max_cloud_pct: float = 30.0, min_coverage_pct: float = 20.0, days: float = 0,
             satellite_names: list[str] | None = None) -> dict[str, Any]:
    """
    Chronological timeline of upcoming images of an area (forecast_observations tool).

    Orbit prediction -> ESA plan labels -> cloud labels for optical passes -> next usable pass per mission.
    Without orbit data (CelesTrak down and nothing cached), Sentinel-1/2 come from ESA's plans alone and the
    other missions are reported as missing in `warnings`.

    Args:
        aoi: area of interest (bbox, point or GeoJSON).
        start, end: window in ISO UTC; empty start = now (default 10 days).
        missions: mission codes; default S1, S2 and LANDSAT.
        max_cloud_pct: optical passes above this forecast cloud % are labelled 'cloudy'.
        min_coverage_pct: minimum % of the area a pass must cover.
        days: window length, instead of `end`.
        satellite_names: satellites added to `missions`; alone, only these.
    """
    g = parse_aoi(aoi)
    s, e = window(start, end, 10, days)
    ms, names = select_satellites(missions, satellite_names)
    warnings = []
    try:
        found, skipped, prov = predict_geometric(g, s, e, names, min_coverage_pct)
        extra_note = "in ESA plan; orbit prediction puts the area at the swath edge"
    except RuntimeError as ex:  # no orbit data at all: ESA's plans still give the planned Sentinel-1/2 images
        if not {"S1", "S2"} & set(ms):
            raise
        found, skipped, prov = [], {}, {}
        extra_note = "in ESA plan (orbit data unavailable: time is the data-take start)"
        other = sorted(set(ms) - {"S1", "S2"})
        warnings.append(f"{ex} Only ESA's planned Sentinel-1/2 images are listed"
                        + (f"; {', '.join(other)} cannot be forecast now." if other else "."))
    for m in ("S1", "S2"):
        if m not in ms:
            continue
        try:
            takes, pprov = planned_takes(m, g, s, e)
            takes = [q for q in takes if q["plan_coverage_pct"] >= min_coverage_pct and q["satellite"] in names]
            mine = [p for p in found if p["mission"] == m]
            merged, n_dropped = merge(mine, takes, pprov["plan_horizon_utc"], extra_note)
            found = [p for p in found if p["mission"] != m] + merged
            if n_dropped:
                skipped[f"{m}_no_data_take_in_esa_plan"] = n_dropped
            prov[f"{m}_plan"] = pprov
            warnings += pprov.get("warnings", [])
        except Exception as ex:
            warnings.append(f"{m} plan unavailable ({ex}); {m} passes are geometric only")
    # Cloud cover is applied to OPTICAL passes only. Radar (SAR) sees through clouds and smoke, so its labels
    # never depend on max_cloud_pct and no cloud value is attached to it.
    if any(is_optical(p) for p in found):
        try:
            series, cprov = cloud_series(g)
            prov.update(cprov)
            for p in found:
                if is_optical(p):
                    cc = cloud_at(series, parse_time(p["time_utc"]))
                    p["cloud_pct"] = cc
                    if cc is not None:
                        p["confidence"] = "likely_usable" if cc <= max_cloud_pct else "cloudy"
        except Exception as ex:
            warnings.append(f"cloud forecast unavailable ({type(ex).__name__})")
    found.sort(key=lambda p: p["time_utc"])
    keys = ("time_utc", "expected_available_utc", "satellite", "confidence", "coverage_pct", "cloud_pct", "mode")
    nxt = {}
    for m in ms:
        mine = [p for p in found if p["mission"] == m]
        usable = ("likely_usable", "geometric") if SENSORS[m]["optical"] else ("planned", "geometric")
        p = next((p for p in mine if p["confidence"] in usable), None)
        if p:
            nxt[m] = {k: p[k] for k in keys if p.get(k) is not None}
        elif mine:
            nxt[m] = {"none_usable_in_window": True,
                      "next_pass": {k: mine[0][k] for k in keys if mine[0].get(k) is not None}}
        else:
            nxt[m] = {"none_in_window": True}
    if (not found or prov.get("nearest_miss") or prov.get("only_dark_passes")) and (note := why_no_pass(skipped, prov, min_coverage_pct)):
        warnings.append(note)
    return {"window": [_iso(s), _iso(e)], "next_by_mission": nxt, "timeline": found, "skipped": skipped,
            "warnings": warnings, "provenance": prov}


# Two passes view the area with the same geometry when they fly in the same direction and the area sits at the
# same distance from the ground track. Repeat orbits land within ~5 km; the nearest other tracks are 70+ km away.
SAME_TRACK_KM = 25.0


def revisits(satellite: str, reference_time_utc: str, aoi: str, count: int = 3) -> dict[str, Any]:
    """
    Next acquisitions with the reference scene's geometry. Catalogue satellites: reference time + whole repeat
    cycles, each checked by orbit within 30 days. Satellites defined in a call (no known cycle): the next passes
    of the next 30 days in the same direction over the same ground track.

    Args:
        satellite: satellite name, e.g. 'SENTINEL-1C'.
        reference_time_utc: time of the reference acquisition (ISO UTC).
        aoi: area of interest (bbox, point or GeoJSON).
        count: number of revisits to return (max 10).
    """
    name = satellite.upper().strip()
    if name not in ACTIVE:
        raise ValueError(f"Unknown satellite '{satellite}'. Catalogue satellites: {sorted(ACTIVE)}.")
    if not reference_time_utc:
        raise ValueError("reference_time_utc is required: the sensing time of the reference scene, e.g. a time_utc "
                         "from forecast_observations or predict_passes.")
    g, ref = parse_aoi(aoi), parse_time(reference_time_utc)
    count = max(1, min(count, 10))
    repeat = SENSORS[ACTIVE[name]]["repeat_days"]
    if not repeat:
        return _orbit_revisits(name, g, ref, count)

    rep = dt.timedelta(days=repeat)
    now = dt.datetime.now(UTC)
    k = max(1, int((now - ref) / rep) + 1)
    out, missed, prov = [], 0, {}
    for i in range(k, k + count):
        t = ref + i * rep
        item = {"time_utc": _iso(t), "cycles_after_reference": i, "confidence": "repeat_cycle"}
        if (t - now).days <= MAX_HORIZON_DAYS:
            ps, _, prov = predict_geometric(g, t - dt.timedelta(minutes=20), t + dt.timedelta(minutes=20),
                                            [name], 1.0, include_unusable=True)
            if ps:
                item.update(time_utc=ps[0]["time_utc"], coverage_pct=ps[0]["coverage_pct"], confidence="geometric",
                            expected_available_utc=ps[0]["expected_available_utc"])
            else:  # the orbit does not pass here then: the reference time is not a pass of this satellite
                item["confidence"], missed = "no_pass_found", missed + 1
        out.append(item)
    result = describe_sources({"satellite": name, "reference_time_utc": _iso(ref), "repeat_days": repeat,
                               "revisits": out}, prov)
    if missed:
        result["warnings"] = [f"Orbit prediction finds no pass of {name} over the area within 20 min of {missed} of "
                              "these dates: the reference time is probably not a pass of this satellite (predict_passes "
                              "lists its pass times)."]
    return result


def _orbit_revisits(name: str, aoi: BaseGeometry, ref: dt.datetime, count: int) -> dict[str, Any]:
    """
    Revisits of a satellite without a known repeat cycle: its passes over the AOI in the next MAX_HORIZON_DAYS
    with the reference pass's direction and a ground track within SAME_TRACK_KM.

    Args:
        name: satellite name (in ACTIVE).
        aoi: area of interest.
        ref: reference acquisition time; a pass of `name` must lie within 20 minutes of it.
        count: number of revisits to return.
    """
    near_ref, _, prov = predict_geometric(aoi, ref - dt.timedelta(minutes=20), ref + dt.timedelta(minutes=20),
                                          [name], 1.0, include_unusable=True, track_offsets=True)
    if not near_ref:
        raise ValueError(f"No pass of {name} over the area within 20 min of {_iso(ref)}, so it is not the time "
                         "of one of its passes (predict_passes lists them).")
    reference = min(near_ref, key=lambda p: abs(parse_time(p["time_utc"]) - ref))
    now = dt.datetime.now(UTC).replace(microsecond=0)
    start = max(parse_time(reference["time_utc"]) + dt.timedelta(hours=1), now)
    end = now + dt.timedelta(days=MAX_HORIZON_DAYS)
    candidates, _, _ = predict_geometric(aoi, start, end, [name], 1.0, include_unusable=True, track_offsets=True) \
        if start < end else ([], {}, {})
    out = []
    for p in candidates:
        shift_km = abs(p["track_offset_km"] - reference["track_offset_km"])
        if p["direction"] == reference["direction"] and shift_km <= SAME_TRACK_KM:
            item = {key: value for key, value in p.items() if key not in ("track_offset_km", "satellite", "mission")}
            out.append({**item, "track_shift_km": round(shift_km, 1)})
        if len(out) == count:
            break
    result = {"satellite": name, "reference_time_utc": reference["time_utc"],
              "method": f"orbit search: same direction, ground track within {SAME_TRACK_KM:g} km, next "
                        f"{MAX_HORIZON_DAYS} days", "revisits": out}
    describe_sources(result, prov)
    if len(out) < count:
        result["warnings"] = [f"{len(out)} of {count} revisits found between {_iso(start)} and {_iso(end)}, the "
                              f"{MAX_HORIZON_DAYS}-day orbit horizon: {name} may repeat its ground track less often. "
                              "predict_passes lists its other passes, with a different viewing geometry."]
    return result
