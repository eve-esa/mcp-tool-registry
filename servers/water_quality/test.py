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
    baseline = {
        "ndti_median": -0.2,
        "ndti_spread": 0.05,
        "ndci_median": -0.08,
        "ndci_spread": 0.02,
    }
    notes = " ".join(server._findings(server._describe(scene), server._change(scene, baseline)))
    assert "cannot be confirmed" in notes and "algae may be growing" not in notes, notes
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
    clear_base = {
        "ndti_median": -0.40,
        "ndti_spread": 0.03,
        "ndci_median": -0.01,
        "ndci_spread": 0.02,
    }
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
    # A rise inside the low range is reported, but it does not raise the summary
    assert server._indicators(described, dict(change, algae_vs_baseline="higher")) == (
        "normal",
        "algae and turbidity low, but algae higher than the baseline",
    )

    # "higher" needs a step above 0.05 and above 1.5 times the normal spread of the baseline
    assert server._versus(-0.30, -0.40, 0.03) == "higher"
    assert server._versus(-0.30, -0.40, 0.08) == "similar"  # inside the normal spread
    assert server._versus(-0.36, -0.40, 0.01) == "similar"  # steady lake, but a small step
    assert server._versus(-0.50, -0.40, 0.03) == "lower"
    # Po river, May 2023: one muddy image in the baseline (-0.007) must not hide the flood
    po = [-0.147, -0.007, -0.047, -0.132, -0.223, -0.167, -0.257, -0.197]
    assert server._versus(-0.022, -0.157, server._spread(po)) == "higher"
    assert server._versus(-0.132, -0.157, server._spread(po)) == "similar"

    # Dark water: the limit (raw 20, or 1020 with the offset) is a mask of its own; the index bands keep all water
    ndti_band, _, _, readable_band, _ = server._expression(True).split(";")
    assert "(B04>1020)" in readable_band and "1020" not in ndti_band
    assert "(B04>20)" in server._expression(False).split(";")[3]

    # Fewer than 3 images are no baseline, and there is nothing to compare with
    def image(day: str, ndti: float, area: float = 300.0) -> dict:
        return dict(clear, date=day, water_area_ha=area, ndti={"median": ndti, "p90": ndti})

    years = [image("2023-08-10", -0.40), image("2024-08-08", -0.48), image("2025-08-12", -0.44)]
    base = server._baseline(years, "same weeks")
    assert (base["ndti_median"], base["ndti_spread"], base["scenes"]) == (-0.44, 0.059, 3), base
    few = server._baseline(years[:2], "same weeks")
    assert "Too few" in few["note"] and server._change(clear, few) is None, few

    # Water hidden by cloud: the image with the usual water area is preferred; a really low level is kept
    hidden, full = image("2026-08-09", -0.4, area=90.0), image("2026-08-14", -0.4, area=290.0)
    assert server._full_view([hidden, full], years) == [full]
    assert server._full_view([hidden], years) == [hidden] and hidden["water_share_of_usual"] == 0.3
    assert "30% of the usual water area" in " ".join(server._findings(server._describe(hidden), None))

    # A tile without data in the box has null means: it is skipped, not an error
    class NoData:
        status_code = 200

        async def post(self, *args, **kwargs):
            return self

        def json(self) -> dict:
            band = {"valid_pixels": 0, "mean": None, "histogram": [[0.0], [1.0, 3.0]]}
            return {"properties": {"statistics": {str(i): band for i in range(5)}}}

    assert asyncio.run(server._item_statistics(NoData(), {"id": "x", "properties": {}}, feature)) is None

    # The sun height decides too: below 20 degrees ESA advises against using the reflectance
    async def scene_at(zenith: float | None, readable: float = 0.3) -> dict:
        async def stats(client, item, feature):
            hist = ([500.0], [1.5, 1.6])
            return {
                "ndti_hist": hist,
                "ndci_hist": hist,
                "pixels": 1000,
                "water_fraction": 0.5,
                "readable_fraction": readable,
                "cloud_fraction": 0.0,
            }

        original, server._item_statistics = server._item_statistics, stats
        try:
            props = {} if zenith is None else {"s2:mean_solar_zenith": zenith}
            return await server._scene(None, "2026-01-01", [{"id": "x", "properties": props}], {})
        finally:
            server._item_statistics = original

    assert asyncio.run(scene_at(65.0))["usable"] and asyncio.run(scene_at(None))["usable"]
    assert not asyncio.run(scene_at(71.0))["usable"]
    assert not asyncio.run(scene_at(40.0, readable=0.2))["usable"]  # 40% of the water is readable: too dark

    # Recovery is judged on turbidity and needs two clear images in a row back at the baseline
    def row(day: int, turbidity: str | None) -> dict:
        return {"date": f"day{day}", "days_after_period": day, "turbidity_vs_baseline": turbidity}

    rec = server._recovery([row(3, "higher"), row(33, "higher"), row(48, "similar"), row(53, "lower")])
    assert rec["status"] == "recovered" and (rec["last_elevated_day"], rec["back_to_baseline_day"]) == (33, 48), rec
    # One image back at the baseline, then higher again: not recovered yet (Po, Jul-Aug 2023)
    rec = server._recovery([row(3, "higher"), row(48, "similar"), row(53, "higher"), row(60, "higher")])
    assert rec["status"] == "not_recovered" and rec["last_elevated_day"] == 60, rec
    rec = server._recovery([row(3, "higher"), row(8, "similar"), row(13, "similar"), row(60, "higher")])
    assert rec["status"] == "recovered" and rec["higher_again_dates"] == ["day60"], rec
    assert server._recovery([row(3, "higher"), row(8, "similar")])["status"] == "possibly_recovered"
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
    request = httpx.Request("GET", "https://example.org/a?long=address")
    refused = httpx.HTTPStatusError(
        "Client error for url", request=request, response=httpx.Response(403, request=request)
    )
    assert server._short_error(refused) == "HTTP 403" and server._short_error(TimeoutError()) == "no answer in time"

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

    # More rows than one page: the newest value is on page 2, and an incomplete read is an error, not an old value
    def usgs_paged(next_href, page_2_status=200):
        def handler(request: httpx.Request) -> httpx.Response:
            query = request.url.params
            if query.get("cursor") == "p2":
                newest = usgs_feature("USGS-A", "00010", "2026-12-20", "0.4", "degC", "00003", -81.70, 41.50)
                return httpx.Response(page_2_status, json={"features": [newest], "links": []})
            if query["parameter_code"] != "00010":
                return httpx.Response(200, json={"features": [], "links": [{"rel": "self", "href": "x"}]})
            links = [{"rel": "next", "href": next_href}]
            return httpx.Response(200, json={"features": usgs_data["00010"], "links": links})

        return handler

    page_2 = f"{server.USGS_DAILY_URL}?cursor=p2&parameter_code=00010"
    paged = asyncio.run(run_usgs(usgs_paged(page_2)))
    temp = paged["stations"][0]["measurements"]["water_temperature"]
    assert (temp["value"], temp["date"]) == (0.4, "2026-12-20"), temp
    assert "error" in asyncio.run(run_usgs(usgs_paged(page_2, page_2_status=500)))
    assert "error" in asyncio.run(run_usgs(usgs_paged("https://example.com/?cursor=p2")))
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
