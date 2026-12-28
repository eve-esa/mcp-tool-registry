"""Tests for the water_quality server.

python test.py            # offline checks, then live calls to Planetary Computer
python test.py --offline  # offline checks only
"""

import asyncio
import json
import sys
from datetime import date as Date
from datetime import timedelta

import httpx

import server


def test_offline() -> None:
    area, feature = server._area_of_interest(45.0, 12.4, 1.0, None)
    assert abs((area[3] - area[1]) - 2 / 111.32) < 1e-9
    assert feature["geometry"]["coordinates"][0][0] == feature["geometry"]["coordinates"][0][-1]
    for bad in [(None, None, 1.0, None), (45.0, 12.4, 50.0, None), (0, 0, 1, "1,2,3")]:
        try:
            server._area_of_interest(*bad)
            raise AssertionError(f"expected ValueError for {bad}")
        except ValueError:
            pass

    assert server._has_offset({"s2:processing_baseline": "05.11"})
    assert not server._has_offset({"s2:processing_baseline": "03.01"})
    assert "-2000" in server._expression(True) and "-2000" not in server._expression(False)

    # 100 pixels at shifted value 1.85 (index -0.15) and 100 at 2.25 (index 0.25)
    edges = [1.0 + i * 0.05 for i in range(41)]
    counts = [0.0] * 40
    counts[17], counts[25] = 100, 100
    s = server._hist_summary(counts, edges)
    assert s["median"] == -0.125 and s["p90"] == 0.275 and s["mean"] == 0.075, s
    assert server._hist_summary([0.0] * 40, edges) is None

    # Reprocessed copies of a tile are dropped; other tiles on the same day are kept
    def item(item_id: str) -> dict:
        return {"id": item_id, "properties": {"datetime": "2023-08-02T16:29:01Z"}}

    groups = server._group_by_day(
        [
            item("S2A_MSIL2A_20230802T162901_R083_T17TLG_20230803T010101"),
            item("S2A_MSIL2A_20230802T162901_R083_T17TLG_20240101T000000"),
            item("S2A_MSIL2A_20230802T162901_R083_T17TMG_20230803T010101"),
        ]
    )
    assert [i["id"][-15:] for i in groups["2023-08-02"]] == ["20240101T000000", "20230803T010101"], groups

    # The curve gives 14 µg/L at NDCI 0, above the WHO 10 µg/L step: no number below NDCI 0.1
    assert server._chl_from_ndci(-0.05) is None and server._chl_from_ndci(0.0) is None
    assert server._chl_from_ndci(0.05) is None and server._chl_from_ndci(0.099) is None
    assert server._algae_level(-0.05) == "low" and server._algae_level(0.0) == "low"
    assert server._algae_level(0.05) == "low"  # no clear bloom signal, not a WHO "relatively low"
    assert server._chl_from_ndci(0.1) == 24.6 and server._algae_level(0.1) == "moderate"
    assert server._chl_delta(-0.05, 0.1) is None and server._chl_delta(0.3, 0.1) == 32.8
    assert server._who_guidance(None) is None
    assert "relatively low" in server._who_guidance(24.6) and "moderate probability" in server._who_guidance(57.4)
    assert server._algae_level(0.3) == "high"
    assert server._turbidity_level(0.05) == "high"

    # Muddy water after a flood: a high NDCI must not be reported as an algal bloom
    scene = {
        "date": "2023-05-23",
        "items": [],
        "water_area_ha": 300.0,
        "cloud_fraction_local": 0.0,
        "ndti": {"mean": 0.03, "p10": -0.05, "median": 0.03, "p90": 0.1},
        "ndci": {"mean": 0.3, "p10": 0.2, "median": 0.3, "p90": 0.35},
    }
    baseline = {"ndti_median": -0.2, "ndci_median": -0.08, "chl_a_ug_per_l_est": 8.5}
    notes = " ".join(server._findings(server._describe(scene), server._change(scene, baseline)))
    assert "cannot be confirmed" in notes and "algae are growing" not in notes, notes
    summary, reason = server._indicators(server._describe(scene), server._change(scene, baseline))
    assert summary == "strongly elevated" and "very muddy" in reason, reason
    # No advice without a source in the findings
    assert "1-3 days" not in notes and "fish" not in notes, notes

    # Clear lake, indicators low and below the baseline: lower than usual is not a concern
    clear = dict(
        scene,
        ndti={"mean": -0.5, "p10": -0.55, "median": -0.5, "p90": -0.48},
        ndci={"mean": -0.05, "p10": -0.06, "median": -0.05, "p90": -0.02},
    )
    clear_base = {"ndti_median": -0.40, "ndci_median": -0.01, "chl_a_ug_per_l_est": None}
    described, change = server._describe(clear), server._change(clear, clear_base)
    assert change["algae_vs_baseline"] == "similar" and change["turbidity_vs_baseline"] == "lower", change
    assert server._indicators(described, change)[0] == "normal"
    # Clear lake whose top 10% of pixels is above NDCI 0 (Lake Bolsena, Jul 2025): p90 alone must not
    # raise the summary, it was "take care: algae hotspots" before
    bolsena = server._describe(
        dict(
            clear,
            ndti={"mean": -0.5, "p10": -0.55, "median": -0.5, "p90": -0.45},
            ndci={"mean": -0.013, "p10": -0.05, "median": -0.013, "p90": 0.018},
        )
    )
    # NDCI 0.018 is below the clear-bloom level (0.1): no µg/L number, so no hotspot level either
    assert bolsena["algae"]["level"] == "low" and bolsena["algae"]["hotspot_level"] == "low", bolsena
    assert bolsena["algae"]["chl_a_ug_per_l_p90_est"] is None and bolsena["algae"]["who_guidance"] is None
    assert server._indicators(bolsena, None)[0] == "normal"
    # Dark water: the index bands keep only pixels above the noise floor (raw 20, or 1020 with the offset)
    assert "(B04>1020)" in server._expression(True) and "(B04>20)" in server._expression(False)
    assert server._indicators(described, dict(change, algae_vs_baseline="higher")) == (
        "elevated",
        "algae higher than in the preceding months",
    )

    # Recovery is judged on turbidity: day 33 still muddy, day 48 back to the baseline
    def row(day: int, turbidity: str | None) -> dict:
        return {"date": f"day{day}", "days_after_period": day, "turbidity_vs_baseline": turbidity}

    rec = server._recovery([row(3, "higher"), row(33, "higher"), row(48, "similar"), row(53, "higher")])
    assert rec["status"] == "recovered" and (rec["last_elevated_day"], rec["back_to_baseline_day"]) == (33, 48), rec
    assert server._recovery([row(3, "higher"), row(20, "higher")])["status"] == "not_recovered"
    assert server._recovery([row(3, "lower")])["status"] == "no_effect_seen"
    assert server._recovery([row(3, None)])["status"] == "unknown"

    # Official EU bathing-water classification (EEA)
    assert server._quality_label("1 - Excellent") == "Excellent" and server._quality_label("Poor") == "Poor"
    assert server._quality_label(None) is None
    assert abs(server._haversine_km(45.4929, 10.6077, 45.4708, 10.612) - 2.48) < 0.05
    assert server._SAFE_ID.match("IT003017179002") and not server._SAFE_ID.match("x') OR 1=1 --")
    site = {
        "id": "IT1",
        "name": "Spiaggia",
        "country": "IT",
        "water_type": "Lake",
        "distance_km": 1.2,
        "map_quality": "Excellent",
        "map_season": 2022,
        "profile_link": None,
    }
    entry = server._site_entry(site, {2023: "Good", 2024: "Poor"})
    assert (entry["latest_classification"], entry["latest_season"]) == ("Poor", 2024), entry
    assert server._site_entry(site, {})["latest_season"] == 2022  # map-service fallback
    notes = " ".join(server._bathing_findings({"sites": [entry]}))
    assert "Poor in 2024" in notes and "advising against bathing" in notes, notes
    assert "no official" in server._bathing_findings({"sites": [], "note": "no official classification"})[0]
    assert "could not be retrieved" in server._bathing_findings({"error": "timeout"})[0]

    # Environment Agency (Great Britain): box query, distance computed here, no radius parameter
    def uk_item(ident, name, lat, lon, label, risk, kind="CoastalBathingWater"):
        return {
            "eubwidNotation": ident,
            "name": {"_value": name, "_lang": "en"},
            "country": {"name": {"_value": "England"}},
            "type": [
                "http://environment.data.gov.uk/def/bathing-water/BathingWater",
                f"http://environment.data.gov.uk/def/bathing-water/{kind}",
            ],
            "samplingPoint": {"lat": lat, "long": lon},
            "latestComplianceAssessment": {
                "_about": "http://environment.data.gov.uk/data/bathing-water-quality/compliance-rBWD/point/1/year/2026",
                "complianceClassification": {"name": {"_value": label}},
            },
            "latestRiskPrediction": {
                "expiresAt": {"_value": "2026-10-02T08:29:00"},
                "riskLevel": {"name": {"_value": risk}},
            },
            "waterQualityImpactedByHeavyRain": False,
        }

    uk_items = [
        uk_item("ukj2100-14950", "Brighton Central", 50.82026, -0.14584, "Excellent", "normal"),
        uk_item("ukj2100-14900", "Brighton Kemptown", 50.81595, -0.12212, "Good", "increased"),
        uk_item("ukj9999-1", "Far away", 50.86, -0.20, "Poor", "normal"),  # inside the box, beyond 5 km
        {"eubwidNotation": "broken"},  # no sampling point: skipped
    ]
    seen = {"requests": 0, "params": None}

    def uk_handler(request: httpx.Request) -> httpx.Response:
        seen["requests"] += 1
        seen["params"] = dict(request.url.params)
        if seen["requests"] == 1:
            return httpx.Response(429, text="You are making too many requests.")  # rate limit, then success
        return httpx.Response(200, json={"result": {"items": uk_items}})

    async def run_uk(handler, lat=50.8200, lon=-0.1450):
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await server._official_bathing(client, lat, lon, 2026)

    real_sleep = server.asyncio.sleep

    async def no_wait(_seconds):  # do not really wait 3 s for the retry
        await real_sleep(0)

    server.asyncio.sleep = no_wait
    try:
        official = asyncio.run(run_uk(uk_handler))
    finally:
        server.asyncio.sleep = real_sleep
    assert seen["requests"] == 2, seen  # one retry after the 429
    assert "min-samplingPoint.lat" in seen["params"] and "dist" not in seen["params"], seen["params"]
    assert official["source"] == server.UK_SOURCE and official["basis"] == server.UK_BASIS
    names = [s["name"] for s in official["sites"]]
    assert names[0] == "Brighton Central" and "Far away" not in names and "broken" not in names, names
    first = official["sites"][0]
    assert (first["latest_classification"], first["latest_season"], first["water_type"]) == (
        "Excellent",
        2026,
        "Coastal",
    )
    assert first["pollution_risk_forecast"]["pollution_risk"] == "normal", first
    notes = " ".join(server._bathing_findings(official))
    assert "Environment Agency" in notes and "Excellent in 2026" in notes and "pollution-risk forecast" in notes, notes
    assert not server._in_great_britain(48.85, 2.35) and server._in_great_britain(51.5, -0.12)  # Paris no, London yes
    failed = asyncio.run(run_uk(lambda request: httpx.Response(500)))
    assert "error" in failed and failed["source"] == server.UK_SOURCE, failed
    empty = asyncio.run(run_uk(lambda request: httpx.Response(200, json={"result": {"items": []}})))
    assert empty["sites"] == [] and "no official" in empty["note"], empty

    # USGS field measurements (USA): bbox + explicit dates, latest value per parameter, nearest stations
    def usgs_feature(station, code, day, value, unit, stat, lon, lat):
        return {
            "type": "Feature",
            "properties": {
                "monitoring_location_id": station,
                "parameter_code": code,
                "statistic_id": stat,
                "time": day,
                "value": value,
                "unit_of_measure": unit,
                "approval_status": "Provisional",
            },
            "geometry": {"type": "Point", "coordinates": [lon, lat]},
        }

    usgs_data = {
        "00010": [
            usgs_feature("USGS-A", "00010", "2026-12-01", "3.0", "degC", "00003", -81.70, 41.50),
            usgs_feature("USGS-A", "00010", "2026-12-06", "1.6", "degC", "00003", -81.70, 41.50),  # later wins
            usgs_feature("USGS-A", "00010", "2026-12-07", "9.9", "degC", "00001", -81.70, 41.50),  # max, not mean
            usgs_feature("USGS-FAR", "00010", "2026-12-06", "5.0", "degC", "00003", -80.00, 41.50),  # outside radius
        ],
        "63680": [usgs_feature("USGS-A", "63680", "2026-10-20", "12", "_FNU", "00003", -81.70, 41.50)],
        "00400": [{"properties": {"parameter_code": "00400"}}],  # malformed: skipped
    }
    usgs_seen = {"requests": [], "headers": None}

    def usgs_handler(request: httpx.Request) -> httpx.Response:
        usgs_seen["requests"].append(dict(request.url.params))
        usgs_seen["headers"] = dict(request.headers)
        if len(usgs_seen["requests"]) == 1:
            return httpx.Response(429, text="slow down")
        return httpx.Response(200, json={"features": usgs_data.get(request.url.params["parameter_code"], [])})

    async def run_usgs(handler, lat=41.50, lon=-81.70, day=Date(2026, 12, 27)):
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await server._field_measurements(client, lat, lon, day)

    real_sleep = server.asyncio.sleep
    server.asyncio.sleep = no_wait
    try:
        field = asyncio.run(run_usgs(usgs_handler))
    finally:
        server.asyncio.sleep = real_sleep
    assert len(usgs_seen["requests"]) == 6, usgs_seen["requests"]  # 5 parameters + 1 retry after the 429
    sent = usgs_seen["requests"][1]
    assert "bbox" in sent and "/" in sent["datetime"] and "api_key" not in sent and "P30D" not in sent["datetime"], sent
    assert field["source"] == server.USGS_SOURCE and [s["station"] for s in field["stations"]] == ["USGS-A"], field
    temp = field["stations"][0]["measurements"]["water_temperature"]
    assert (temp["value"], temp["date"], temp["statistic_code"]) == (1.6, "2026-12-06", "00003"), temp
    assert field["stations"][0]["measurements"]["turbidity"]["unit"] == "FNU"
    assert "_rank" not in temp and "ph" not in field["stations"][0]["measurements"]
    said = " ".join(server._field_findings(field))
    assert "USGS station USGS-A" in said and "21 days before" in said and "_FNU" not in said, said
    assert "FNU" in said and server.USGS_RADIUS_KM == 25.0 and server.USGS_LOOKBACK_DAYS == 60
    assert asyncio.run(run_usgs(usgs_handler, lat=48.85, lon=2.35)) is None  # Paris: not asked
    assert server._field_findings(None) == []
    assert "error" in asyncio.run(run_usgs(lambda request: httpx.Response(500)))
    none_found = asyncio.run(run_usgs(lambda request: httpx.Response(200, json={"features": []})))
    assert none_found["stations"] == [] and "No USGS station" in none_found["note"], none_found
    server.os.environ["USGS_API_KEY"] = "test-key"
    try:
        asyncio.run(run_usgs(lambda request: httpx.Response(200, json={"features": []})))
        keyed = {}

        def keyed_handler(request: httpx.Request) -> httpx.Response:
            keyed.update(request.headers)
            return httpx.Response(200, json={"features": []})

        asyncio.run(run_usgs(keyed_handler))
    finally:
        del server.os.environ["USGS_API_KEY"]
    assert keyed.get("x-api-key") == "test-key" and "test-key" not in str(none_found)

    # Relative and written dates, with "today" fixed to Friday 9 Oct 2026
    today = Date(2026, 10, 9)
    expected = {
        "today": "2026-10-09",
        "tomorrow": "2026-10-10",
        "tomorrow morning": "2026-10-10",
        "yesterday": "2026-10-08",
        "the day after tomorrow": "2026-10-11",
        "day before yesterday": "2026-10-07",
        "3 days ago": "2026-10-06",
        "a week ago": "2026-10-02",
        "two weeks ago": "2026-09-25",
        "in 2 days": "2026-10-11",
        "5 days from now": "2026-10-14",
        "last Saturday": "2026-10-03",
        "last Friday": "2026-10-02",
        "next Saturday": "2026-10-10",
        "this Monday": "2026-10-05",
        "on Saturday": "2026-10-03",
        "Friday": "2026-10-09",
        "this weekend": "2026-10-10",
        "last weekend": "2026-10-03",
        "29th Sept in 2026": "2026-09-29",
        "26 July 2026": "2026-07-26",
        "July 26, 2026": "2026-07-26",
        "26.07.2026": "2026-07-26",
        "2026-07-26": "2026-07-26",
        "26 July": "2026-07-26",
    }
    for words, iso in expected.items():
        got = server._resolve_date(words, today)["date"].isoformat()
        assert got == iso, (words, got, iso)
    assert server._resolve_date("on Saturday", today)["alternative"] == "2026-10-10"  # planning: the next one
    assert server._resolve_date("next Saturday", today)["alternative"] == "2026-10-17"
    assert server._resolve_date("this weekend", today)["end_date"] == Date(2026, 10, 11)
    assert server._resolve_date("24 December", today)["alternative"] == "2025-12-24"  # later this year
    try:
        server._resolve_date("sometime soon", today)
        raise AssertionError("expected ValueError")
    except ValueError as exc:
        assert "Could not read the date" in str(exc)
    assert server._parse_date("tomorrow", "date") == Date.today() + timedelta(days=1)
    assert server._future_note(Date(2026, 10, 10), today).startswith("The requested date 2026-10-10 is 1 day after")
    assert server._future_note(today, today) is None

    assert not hasattr(server, "resolve_date") and not hasattr(server, "compare_water_quality")
    assert not hasattr(server, "search_local_news")
    print("offline checks passed")


async def test_live() -> None:
    # Po river delta lagoons, a clear image exists on 2024-07-28
    out = json.loads(
        await server.get_water_quality(start_date="2024-07-28", latitude=44.985, longitude=12.375, radius_km=2.0)
    )
    print(json.dumps({k: out.get(k) for k in ("observation", "baseline", "change", "findings")}, indent=2))
    assert "error" not in out, out
    assert next(iter(out)) == "indicators", list(out)
    assert out["indicators"] in ("normal", "elevated", "strongly elevated"), out["indicators"]
    assert out["observation"]["water_area_ha"] > 10

    # Lake Garda at Sirmione: EU-designated bathing sites nearby, classified Excellent
    out = json.loads(
        await server.get_water_quality(start_date="2024-08-10", latitude=45.4929, longitude=10.6077, radius_km=2.0)
    )
    official = out["official_bathing_water"]
    print(json.dumps(official, indent=2, ensure_ascii=False), out["findings"], sep="\n")
    if "error" in official:
        print("SKIPPED (EEA unavailable):", official["error"][:120])
    else:
        assert official["sites"] and official["sites"][0]["latest_classification"] == "Excellent", official
        assert official["sites"][0]["latest_season"] >= 2024

    # Pleschinger See (Steyregg, Austria): classified Poor in 2024
    out = json.loads(
        await server.get_water_quality(start_date="2024-08-15", latitude=48.3206, longitude=14.3314, radius_km=1.0)
    )
    official = out["official_bathing_water"]
    if "error" in official:
        print("SKIPPED (EEA unavailable):", official["error"][:120])
    else:
        sites = official["sites"]
        print([(s["name"], s["latest_classification"], s["latest_season"]) for s in sites], out.get("findings"))
        assert sites[0]["latest_classification"] == "Poor" and any("advising against" in f for f in out["findings"])

    # Next to the EEA's placeholder point near Ljubljana: no fake 'EU' copies of other sites
    official = await server._official_bathing(httpx.AsyncClient(timeout=60), 46.26523, 14.47346, 2024)
    if "error" in official:
        print("SKIPPED (EEA unavailable):", official["error"][:120])
    else:
        assert all(s["country"] != "EU" for s in official["sites"]), official["sites"]

    # Avila Beach, California: outside EEA coverage, an empty list with an explicit note
    out = json.loads(
        await server.get_water_quality(start_date="2026-09-29", latitude=35.18, longitude=-120.732, radius_km=2.0)
    )
    official = out["official_bathing_water"]
    if "error" in official:
        print("SKIPPED (EEA unavailable):", official["error"][:120])
    else:
        assert official["sites"] == [] and "not a sign" in official["note"]

    # Emilia-Romagna floods, 16-17 May 2023, Po river at Pontelagoscuro
    out = json.loads(
        await server.get_water_quality(
            start_date="2023-05-16", end_date="2023-05-20", latitude=44.888, longitude=11.608, radius_km=2.0
        )
    )
    print(json.dumps({k: out.get(k) for k in ("baseline", "recovery", "after_period")}, indent=2))
    assert "error" not in out and out["mode"] == "period", out
    assert out["recovery"]["status"] == "recovered", out["recovery"]
    assert len(json.dumps(out)) < 8000  # compact enough for the model to read

    out = json.loads(
        await server.get_water_quality(start_date="2024-07-28", latitude=45.0, longitude=12.4, radius_km=40)
    )
    assert "too large" in out["error"]
    # "tomorrow": the latest clear image up to today, labelled as not a forecast
    out = json.loads(
        await server.get_water_quality(start_date="tomorrow", latitude=45.4929, longitude=10.6077, radius_km=2.0)
    )
    assert "error" not in out and "date_note" in out and "not a prediction" in out["findings"][0], out
    assert out["observation"]["date"] <= Date.today().isoformat()
    out = json.loads(
        await server.get_water_quality(start_date="tomorrow", end_date="2099-01-01", latitude=45.49, longitude=10.6)
    )
    assert "nothing to compare yet" in out["error"], out
    print("live checks passed")


if __name__ == "__main__":
    test_offline()
    if "--offline" not in sys.argv:
        asyncio.run(test_live())
