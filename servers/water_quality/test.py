"""Tests for the water_quality server.

python test.py            # offline checks, then live calls to Planetary Computer, the EEA and USGS
python test.py --offline  # offline checks only
"""

import asyncio
import json
import os
import sys
from datetime import date as Date
from datetime import timedelta

import bathing
import common
import httpx
import indicators
import sentinel2
import usgs
from fastmcp import Client

import server


def test_offline() -> None:
    area, feature = server._area_of_interest(45.0, 12.4, 1.0, None)
    assert abs(sentinel2.box_area_ha(feature) - 400) < 1  # 2 km x 2 km
    assert abs((area[3] - area[1]) - 2 / 111.32) < 1e-9
    assert feature["geometry"]["coordinates"][0][0] == feature["geometry"]["coordinates"][0][-1]
    for bad in [(None, None, 1.0, None), (45.0, 12.4, 50.0, None), (0, 0, 1, "1,2,3")]:
        try:
            server._area_of_interest(*bad)
            raise AssertionError(f"expected ValueError for {bad}")
        except ValueError:
            pass

    assert sentinel2.has_offset({"s2:processing_baseline": "05.11"})
    assert not sentinel2.has_offset({"s2:processing_baseline": "03.01"})
    assert "-2000" in sentinel2.expression(True) and "-2000" not in sentinel2.expression(False)

    # 100 pixels at shifted value 1.85 (index -0.15) and 100 at 2.25 (index 0.25)
    edges = [1.0 + i * 0.05 for i in range(41)]
    counts = [0.0] * 40
    counts[17], counts[25] = 100, 100
    s = sentinel2.hist_summary(counts, edges)
    assert s["median"] == -0.125 and s["p90"] == 0.275 and s["mean"] == 0.075, s
    assert sentinel2.hist_summary([0.0] * 40, edges) is None

    # Reprocessed copies of a tile are dropped; other tiles on the same day are kept
    def item(item_id: str) -> dict:
        return {"id": item_id, "properties": {"datetime": "2023-08-02T16:29:01Z"}}

    groups = sentinel2.group_by_day(
        [
            item("S2A_MSIL2A_20230802T162901_R083_T17TLG_20230803T010101"),
            item("S2A_MSIL2A_20230802T162901_R083_T17TLG_20240101T000000"),
            item("S2A_MSIL2A_20230802T162901_R083_T17TMG_20230803T010101"),
        ]
    )
    assert [i["id"][-15:] for i in groups["2023-08-02"]] == ["20240101T000000", "20230803T010101"], groups

    # The curve gives 14 µg/L at NDCI 0, above the WHO 10 µg/L step: no number below NDCI 0.1
    assert indicators.chl_from_ndci(-0.05) is None and indicators.chl_from_ndci(0.0) is None
    assert indicators.chl_from_ndci(0.05) is None and indicators.chl_from_ndci(0.099) is None
    assert indicators.algae_level(-0.05) == "low" and indicators.algae_level(0.0) == "low"
    assert indicators.algae_level(0.05) == "low"  # no clear bloom signal, not a WHO "relatively low"
    assert indicators.chl_from_ndci(0.1) == 24.6 and indicators.algae_level(0.1) == "moderate"
    assert indicators.chl_delta(-0.05, 0.1) is None and indicators.chl_delta(0.3, 0.1) == 32.8
    assert indicators.who_guidance(None) is None
    assert "relatively low" in indicators.who_guidance(24.6) and "moderate probability" in indicators.who_guidance(57.4)
    assert indicators.algae_level(0.3) == "high"
    assert indicators.turbidity_level(0.05) == "high"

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
    notes = " ".join(indicators.findings(indicators.describe(scene), indicators.change(scene, baseline)))
    assert "cannot be confirmed" in notes and "algae may be growing" not in notes, notes
    summary, reason = indicators.summarise(indicators.describe(scene), indicators.change(scene, baseline))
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
    described, change = indicators.describe(clear), indicators.change(clear, clear_base)
    assert change["algae_vs_baseline"] == "similar" and change["turbidity_vs_baseline"] == "lower", change
    assert indicators.summarise(described, change)[0] == "normal"
    # Clear lake whose top 10% of pixels is above NDCI 0 (Lake Bolsena, Jul 2025): p90 alone must not
    # raise the summary, it was "take care: algae hotspots" before
    bolsena = indicators.describe(
        dict(
            clear,
            ndti={"mean": -0.5, "p10": -0.55, "median": -0.5, "p90": -0.45},
            ndci={"mean": -0.013, "p10": -0.05, "median": -0.013, "p90": 0.018},
        )
    )
    # NDCI 0.018 is below the clear-bloom level (0.1): no µg/L number, so no hotspot level either
    assert bolsena["algae"]["level"] == "low" and bolsena["algae"]["hotspot_level"] == "low", bolsena
    assert bolsena["algae"]["chl_a_ug_per_l_p90_est"] is None and bolsena["algae"]["who_guidance"] is None
    assert indicators.summarise(bolsena, None)[0] == "normal"
    # A rise inside the low range is reported, but it does not raise the summary
    assert indicators.summarise(described, dict(change, algae_vs_baseline="higher")) == (
        "normal",
        "algae and turbidity low, but algae higher than the baseline",
    )

    # "higher" needs a step above 0.05 and above 1.5 times the normal spread of the baseline
    assert indicators.versus(-0.30, -0.40, 0.03) == "higher"
    assert indicators.versus(-0.30, -0.40, 0.08) == "similar"  # inside the normal spread
    assert indicators.versus(-0.36, -0.40, 0.01) == "similar"  # steady lake, but a small step
    assert indicators.versus(-0.50, -0.40, 0.03) == "lower"
    # Po river, May 2023: one muddy image in the baseline (-0.007) must not hide the flood
    po = [-0.147, -0.007, -0.047, -0.132, -0.223, -0.167, -0.257, -0.197]
    assert indicators.versus(-0.022, -0.157, indicators.spread(po)) == "higher"
    assert indicators.versus(-0.132, -0.157, indicators.spread(po)) == "similar"

    # Dark water: the limit (raw 20, or 1020 with the offset) is a mask of its own; the index bands keep all water
    ndti_band, _, _, readable_band, _ = sentinel2.expression(True).split(";")
    assert "(B04>1020)" in readable_band and "1020" not in ndti_band
    assert "(B04>20)" in sentinel2.expression(False).split(";")[3]

    # Fewer than 3 images are no baseline, and there is nothing to compare with
    def image(day: str, ndti: float, area: float = 300.0) -> dict:
        return dict(clear, date=day, water_area_ha=area, ndti={"median": ndti, "p90": ndti})

    years = [image("2023-08-10", -0.40), image("2024-08-08", -0.48), image("2025-08-12", -0.44)]
    base = indicators.baseline(years, "same weeks")
    assert (base["ndti_median"], base["ndti_spread"], base["scenes"]) == (-0.44, 0.059, 3), base
    few = indicators.baseline(years[:2], "same weeks")
    assert "Too few" in few["note"] and indicators.change(clear, few) is None, few

    # Water hidden by cloud: the image with the usual water area is preferred; a really low level is kept
    hidden, full = image("2026-08-09", -0.4, area=90.0), image("2026-08-14", -0.4, area=290.0)
    assert sentinel2.full_view([hidden, full], years) == [full]
    assert sentinel2.full_view([hidden], years) == [hidden] and hidden["water_share_of_usual"] == 0.3
    assert "30% of the usual water area" in " ".join(indicators.findings(indicators.describe(hidden), None))

    # A tile without data in the box has null means: it is skipped, not an error
    class NoData:
        status_code = 200

        def raise_for_status(self) -> None:
            pass

        async def post(self, *args, **kwargs):
            return self

        def json(self) -> dict:
            band = {"valid_pixels": 0, "mean": None, "histogram": [[0.0], [1.0, 3.0]]}
            return {"properties": {"statistics": {str(i): band for i in range(5)}}}

    assert asyncio.run(sentinel2.item_statistics(NoData(), {"id": "x", "properties": {}}, feature)) is None

    # The sun height decides too: below 20 degrees ESA advises against using the reflectance
    async def scene_at(zenith: float | None, readable: float = 0.3) -> dict:
        async def stats(client, item, feature):
            hist = ([500.0], [1.5, 1.6])
            return {
                "ndti_hist": hist,
                "ndci_hist": hist,
                "pixels": 1000,
                "area_ha": 10.0,
                "water_fraction": 0.5,
                "readable_fraction": readable,
                "cloud_fraction": 0.0,
            }

        original, sentinel2.item_statistics = sentinel2.item_statistics, stats
        try:
            props = {} if zenith is None else {"s2:mean_solar_zenith": zenith}
            return await sentinel2.scene(None, "2026-01-01", [{"id": "x", "properties": props}], {})
        finally:
            sentinel2.item_statistics = original

    assert asyncio.run(scene_at(65.0))["usable"] and asyncio.run(scene_at(None))["usable"]
    assert not asyncio.run(scene_at(71.0))["usable"]
    assert not asyncio.run(scene_at(40.0, readable=0.2))["usable"]  # 40% of the water is readable: too dark

    # Recovery is judged on turbidity and needs two clear images in a row back at the baseline
    def row(day: int, turbidity: str | None) -> dict:
        return {"date": f"day{day}", "days_after_period": day, "turbidity_vs_baseline": turbidity}

    rec = indicators.recovery([row(3, "higher"), row(33, "higher"), row(48, "similar"), row(53, "lower")])
    assert rec["status"] == "recovered" and (rec["last_elevated_day"], rec["back_to_baseline_day"]) == (33, 48), rec
    # One image back at the baseline, then higher again: not recovered yet (Po, Jul-Aug 2023)
    rec = indicators.recovery([row(3, "higher"), row(48, "similar"), row(53, "higher"), row(60, "higher")])
    assert rec["status"] == "not_recovered" and rec["last_elevated_day"] == 60, rec
    rec = indicators.recovery([row(3, "higher"), row(8, "similar"), row(13, "similar"), row(60, "higher")])
    assert rec["status"] == "recovered" and rec["higher_again_dates"] == ["day60"], rec
    assert indicators.recovery([row(3, "higher"), row(8, "similar")])["status"] == "possibly_recovered"
    assert indicators.recovery([row(3, "higher"), row(20, "higher")])["status"] == "not_recovered"
    assert indicators.recovery([row(3, "lower")])["status"] == "no_effect_seen"
    assert indicators.recovery([row(3, None)])["status"] == "unknown"

    # A share that rounds to 0 is still a hidden lake, not a missing value
    almost_hidden = dict(image("2026-08-09", -0.4), water_share_of_usual=0.0)
    assert "0% of the usual water area" in " ".join(indicators.findings(indicators.describe(almost_hidden), None))

    # Dates: ISO or one of three words, nothing else
    today = Date.today()
    assert server._parse_date("2026-07-26", "start_date") == Date(2026, 7, 26)
    assert server._parse_date("Tomorrow", "start_date") == today + timedelta(days=1)
    for words in ("this weekend", "26 July", "2026-07-26junk"):
        try:
            server._parse_date(words, "start_date")
            raise AssertionError(f"expected ValueError for {words}")
        except ValueError as exc:
            assert "start_date: could not read the date" in str(exc)
    assert server._future_note(Date(2026, 10, 10), Date(2026, 10, 9)).startswith(
        "The requested date 2026-10-10 is 1 day after"
    )
    assert server._future_note(today, today) is None
    print("offline checks passed")


real_sleep = asyncio.sleep


async def no_wait(_seconds):  # do not really wait 3 s for the retry
    await real_sleep(0)


def test_bathing() -> None:
    # Official EU bathing-water classification (EEA)
    assert bathing._quality_label("1 - Excellent") == "Excellent" and bathing._quality_label("Poor") == "Poor"
    assert bathing._quality_label(None) is None
    assert abs(common.haversine_km(45.4929, 10.6077, 45.4708, 10.612) - 2.48) < 0.05
    assert bathing._SAFE_ID.match("IT003017179002") and not bathing._SAFE_ID.match("x') OR 1=1 --")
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
    entry = bathing._site_entry(site, {2023: "Good", 2024: "Poor"})
    assert (entry["latest_classification"], entry["latest_season"]) == ("Poor", 2024), entry
    assert bathing._site_entry(site, {})["latest_season"] == 2022  # map-service fallback
    notes = " ".join(bathing.bathing_findings({"sites": [entry]}))
    assert "Poor in 2024" in notes and "advising against bathing" in notes, notes
    assert "no official" in bathing.bathing_findings({"sites": [], "note": "no official classification"})[0]
    assert "could not be retrieved" in bathing.bathing_findings({"error": "timeout"})[0]
    request = httpx.Request("GET", "https://example.org/a?long=address")
    refused = httpx.HTTPStatusError(
        "Client error for url", request=request, response=httpx.Response(403, request=request)
    )
    assert common.short_error(refused) == "HTTP 403" and common.short_error(TimeoutError()) == "no answer in time"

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
            return await bathing.official_bathing(client, lat, lon, 2026)

    asyncio.sleep = no_wait
    try:
        official = asyncio.run(run_uk(uk_handler))
    finally:
        asyncio.sleep = real_sleep
    assert seen["requests"] == 2, seen  # one retry after the 429
    assert "min-samplingPoint.lat" in seen["params"] and "dist" not in seen["params"], seen["params"]
    assert official["source"] == bathing.UK_SOURCE and official["basis"] == bathing.UK_BASIS
    names = [s["name"] for s in official["sites"]]
    assert names[0] == "Brighton Central" and "Far away" not in names and "broken" not in names, names
    first = official["sites"][0]
    assert (first["latest_classification"], first["latest_season"], first["water_type"]) == (
        "Excellent",
        2026,
        "Coastal",
    )
    assert first["pollution_risk_forecast"]["pollution_risk"] == "normal", first
    notes = " ".join(bathing.bathing_findings(official))
    assert "Environment Agency" in notes and "Excellent in 2026" in notes and "pollution-risk forecast" in notes, notes
    assert not bathing._in_great_britain(48.85, 2.35) and bathing._in_great_britain(51.5, -0.12)  # Paris no, London yes
    failed = asyncio.run(run_uk(lambda request: httpx.Response(500)))
    assert "error" in failed and failed["source"] == bathing.UK_SOURCE, failed
    empty = asyncio.run(run_uk(lambda request: httpx.Response(200, json={"result": {"items": []}})))
    assert empty["sites"] == [] and "no official" in empty["note"], empty
    print("bathing checks passed")


def test_usgs() -> None:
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
            usgs_feature("USGS-A", "00010", "2026-12-06", "9.9", "degC", "00001", -81.70, 41.50),  # max, not mean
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
            return await usgs.field_measurements(client, lat, lon, day)

    asyncio.sleep = no_wait
    try:
        field = asyncio.run(run_usgs(usgs_handler))
    finally:
        asyncio.sleep = real_sleep
    assert len(usgs_seen["requests"]) == 6, usgs_seen["requests"]  # 5 parameters + 1 retry after the 429
    sent = usgs_seen["requests"][1]
    assert "bbox" in sent and "/" in sent["datetime"] and "api_key" not in sent and "P30D" not in sent["datetime"], sent
    assert field["source"] == usgs.USGS_SOURCE and [s["station"] for s in field["stations"]] == ["USGS-A"], field
    temp = field["stations"][0]["measurements"]["water_temperature"]
    assert (temp["value"], temp["date"], temp["statistic"]) == (1.6, "2026-12-06", "mean"), temp
    assert field["stations"][0]["measurements"]["turbidity"]["unit"] == "FNU"
    assert "_newness" not in temp and "ph" not in field["stations"][0]["measurements"]
    said = " ".join(usgs.field_findings(field))
    assert "USGS station USGS-A" in said and "21 days before 2026-12-27" in said and "_FNU" not in said, said
    assert "(daily mean, " in said, said
    assert "FNU" in said and usgs.USGS_RADIUS_KM == 25.0 and usgs.USGS_LOOKBACK_DAYS == 60
    assert asyncio.run(run_usgs(usgs_handler, lat=48.85, lon=2.35)) is None  # Paris: not asked
    assert usgs.field_findings(None) == []
    assert "error" in asyncio.run(run_usgs(lambda request: httpx.Response(500)))
    none_found = asyncio.run(run_usgs(lambda request: httpx.Response(200, json={"features": []})))
    assert none_found["stations"] == [] and "No USGS station" in none_found["note"], none_found

    # The newest value wins over an older mean, and a value that is not an average says so
    old_mean = usgs_feature("USGS-A", "00010", "2026-11-01", "12", "degC", "00003", -81.70, 41.50)
    for stat, name in (("00008", "median"), ("00001", "maximum"), ("00021", "USGS statistic 00021")):
        rows = [usgs_feature("USGS-A", "00010", "2026-12-26", "2", "degC", stat, -81.70, 41.50), old_mean]
        newest = usgs._usgs_pick(rows, 41.50, -81.70)["USGS-A"]["measurements"]["water_temperature"]
        assert (newest["value"], newest["statistic"]) == (2.0, name), newest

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

    page_2 = f"{usgs.USGS_DAILY_URL}?cursor=p2&parameter_code=00010"
    paged = asyncio.run(run_usgs(usgs_paged(page_2)))
    temp = paged["stations"][0]["measurements"]["water_temperature"]
    assert (temp["value"], temp["date"]) == (0.4, "2026-12-20"), temp
    assert "error" in asyncio.run(run_usgs(usgs_paged(page_2, page_2_status=500)))
    assert "error" in asyncio.run(run_usgs(usgs_paged("https://example.com/?cursor=p2")))
    os.environ["USGS_API_KEY"] = "test-key"
    try:
        asyncio.run(run_usgs(lambda request: httpx.Response(200, json={"features": []})))
        keyed = {}

        def keyed_handler(request: httpx.Request) -> httpx.Response:
            keyed.update(request.headers)
            return httpx.Response(200, json={"features": []})

        asyncio.run(run_usgs(keyed_handler))
    finally:
        del os.environ["USGS_API_KEY"]
    assert keyed.get("x-api-key") == "test-key" and "test-key" not in str(none_found)
    print("USGS checks passed")


# ---------------------------------------------------------------------------
# The tool through an MCP client, against a stub of the data services
# ---------------------------------------------------------------------------

LAKE = {"latitude": 45.6, "longitude": 10.68}
real_client = httpx.AsyncClient


def _items(request: httpx.Request) -> list[dict]:
    """One image every 5 days in the requested range."""
    first, last = (Date.fromisoformat(v[:10]) for v in json.loads(request.content)["datetime"].split("/"))
    days = [first + timedelta(days=n) for n in range(0, (last - first).days + 1, 5)]
    return [
        {
            "id": f"S2A_MSIL2A_{d:%Y%m%d}T100000_R022_T32TPR_{d:%Y%m%d}T120000",
            "properties": {"datetime": f"{d}T10:00:00Z", "s2:processing_baseline": "05.11"},
        }
        for d in days
    ]


def _statistics(pixels: float = 1048576, water: float = 0.5, valid_percent: float = 100.0) -> dict:
    index = {"histogram": [[pixels * water], [1.6, 1.62]], "valid_pixels": pixels, "mean": 0.8}
    masks = [{"valid_pixels": pixels, "valid_percent": valid_percent, "mean": m} for m in (water, water, 0.0)]
    return {"properties": {"statistics": {str(i): band for i, band in enumerate([index, index, *masks])}}}


async def _call(statistics, search=None, ground=None, **arguments):
    """The tool result with `statistics(request)` and `search(request)` answering for the Planetary Computer.

    `ground(request)` answers for the EEA, the Environment Agency and USGS; without it they are down.
    """

    def answer(request: httpx.Request) -> httpx.Response:
        if request.url.host != "planetarycomputer.microsoft.com":
            return ground(request) if ground else httpx.Response(503)
        if request.url.path.endswith("/search"):
            return search(request) if search else httpx.Response(200, json={"features": _items(request)})
        return statistics(request)

    delays, sentinel2.RETRY_DELAYS = sentinel2.RETRY_DELAYS, (0, 0)
    server.httpx.AsyncClient = lambda **kwargs: real_client(transport=httpx.MockTransport(answer))
    try:
        async with Client(server.mcp) as client:
            result = await client.call_tool("get_water_quality", {**LAKE, **arguments})
            return json.loads(result.content[0].text)
    finally:
        server.httpx.AsyncClient = real_client
        sentinel2.RETRY_DELAYS = delays


async def test_tool() -> None:
    async with Client(server.mcp) as client:
        tools = await client.list_tools()
    assert [tool.name for tool in tools] == ["get_water_quality"]
    # FastMCP cuts the description at the first section, so the rules must stand above "Args:"
    assert "swimming advice" in tools[0].description and '"error"' in tools[0].description, tools[0].description

    def ok(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=_statistics())

    day = {"start_date": "2025-08-10"}
    out = await _call(ok, **day)
    assert next(iter(out)) == "indicators" and out["mode"] == "single_day" and "images_not_read" not in out, out
    assert out["baseline"]["scenes"] == 6 and out["change"]["turbidity_vs_baseline"] == "similar", out

    # The area comes from the size of the box. The API returns at most 1024 x 1024 pixels for a box of any size,
    # and 10 m pixels made a 344 km2 box look like 105 km2.
    big = await _call(ok, bbox="10.55,45.45,10.749,45.649", **day)
    assert 17000 < big["observation"]["water_area_ha"] < 17400, big["observation"]
    half = await _call(lambda r: httpx.Response(200, json=_statistics(valid_percent=50.0)), **day)
    assert abs(half["observation"]["water_area_ha"] - out["observation"]["water_area_ha"] / 2) < 0.2, half

    # A service that fails is not a cloudy sky
    for status in (403, 429, 503):
        out = await _call(lambda r, status=status: httpx.Response(status), **day)
        assert f"HTTP {status}" in out["error"] and "No clear" not in out["error"], out
        assert out["images_not_read"]["count"] > 0, out
    out = await _call(lambda r: httpx.Response(200, json=_statistics(water=0.0)), **day)
    assert "No clear Sentinel-2 image" in out["error"] and "images_not_read" not in out, out

    # Some images fail: the result stands, and says so
    def only_2025(request: httpx.Request) -> httpx.Response:
        return ok(request) if "_2025" in request.url.params["item"] else httpx.Response(403)

    out = await _call(only_2025, **day)
    assert out["change"] is None and out["images_not_read"]["reasons"] == ["HTTP 403"], out
    assert "could not be read (HTTP 403)" in " ".join(out["findings"]), out["findings"]

    # A busy service is asked again
    calls = {"n": 0}

    def busy_once(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        return httpx.Response(429) if calls["n"] == 1 else ok(request)

    assert "images_not_read" not in await _call(busy_once, **day)

    # The search fails: a short error without the request address
    out = await _call(ok, search=lambda r: httpx.Response(503), **day)
    assert out["error"] == "Planetary Computer request failed: HTTP 503. Try again later.", out
    out = await _call(ok, search=lambda r: httpx.Response(200, text="not json"), **day)
    assert "analysis failed" in out["error"], out

    # One source fails: the others are still in the result
    def eea(request: httpx.Request) -> httpx.Response:
        if request.url.host == "discodata.eea.europa.eu":
            rows = [{"bathingWaterIdentifier": "IT1", "season": 2025, "quality": "1 - Excellent"}]
            return httpx.Response(200, json={"results": rows})
        site = {"bathingWaterIdentifier": "IT1", "bathingWaterName": "Spiaggia", "countryCode": "IT"}
        site |= {"bwWaterCategory": "Lake", "latitude": 45.6, "longitude": 10.68}
        return httpx.Response(200, json={"features": [{"attributes": site}]})

    for dates in (day, {"start_date": "2025-05-10", "end_date": "2025-05-14"}):
        out = await _call(ok, search=lambda r: httpx.Response(503), ground=eea, **dates)
        assert "HTTP 503" in out["error"], out
        assert out["official_bathing_water"]["sites"][0]["latest_classification"] == "Excellent", out
        out = await _call(ok, **dates)
        assert "error" not in out and "HTTP 503" in out["official_bathing_water"]["error"], out
        assert "field_measurements" not in out, out  # not in the USA

    # USA: the stations are asked about the day or the event itself, not about the weeks after it
    asked_dates = []

    def stations(request: httpx.Request) -> httpx.Response:
        if request.url.host == "api.waterdata.usgs.gov":
            asked_dates.append(request.url.params["datetime"])
            return httpx.Response(200, json={"features": []})
        return httpx.Response(200, json={"features": []})

    potomac = {"latitude": 38.80, "longitude": -77.035}
    out = await _call(ok, ground=stations, **potomac, start_date="2025-05-12", end_date="2025-05-16")
    assert out["field_measurements"]["window"] == {"from": "2025-03-17", "to": "2025-05-16"}, out["field_measurements"]
    assert set(asked_dates) == {"2025-03-17/2025-05-16"} and usgs.USGS_SOURCE in out["sources"], asked_dates

    # The search asks for the earliest images first and for a full year on one page
    asked = {}

    def search(request: httpx.Request) -> httpx.Response:
        asked.update(json.loads(request.content))
        return httpx.Response(200, json={"features": _items(request)})

    out = await _call(ok, search=search, start_date="2025-05-10", end_date="2025-05-14")
    assert asked["sortby"][0]["direction"] == "asc" and asked["limit"] == 1000, asked
    assert out["mode"] == "period" and out["recovery"]["status"] == "no_effect_seen", out["recovery"]
    assert "nearest before the event" in out["baseline"]["period"] and server.PERIOD_CAVEAT in out["caveats"], out

    # Arguments out of range name the argument instead of blaming the clouds
    for wrong, expected in [
        ({"window_days": -5}, "window_days must be between 0 and 60"),
        ({"after_days": 4000}, "after_days must be between 1 and 365"),
        ({"baseline_days": 0}, "baseline_days must be between 10 and 365"),
        ({"latitude": 95.0}, "latitude must be -90 to 90"),
        ({"end_date": "2025-08-01"}, "end_date must not be before start_date"),
        ({"start_date": "this weekend"}, "could not read the date"),
        ({"radius_km": 40}, "too large"),
        ({"start_date": "2099-01-01", "end_date": "2099-01-05"}, "nothing to compare yet"),
    ]:
        out = await _call(ok, **{**day, **wrong})
        assert expected in out["error"], (wrong, out)
    print("tool checks passed")


# ---------------------------------------------------------------------------
# Live calls
# ---------------------------------------------------------------------------


async def _live(**arguments) -> dict:
    async with Client(server.mcp) as client:
        result = await client.call_tool("get_water_quality", arguments)
    return json.loads(result.content[0].text)


async def live_single_day() -> None:
    # Po river delta lagoons, a clear image exists on 2024-07-28
    out = await _live(start_date="2024-07-28", latitude=44.985, longitude=12.375)
    print(json.dumps({k: out.get(k) for k in ("observation", "baseline", "change", "findings")}, indent=2))
    assert "error" not in out, out
    assert next(iter(out)) == "indicators", list(out)
    assert out["indicators"] in ("normal", "elevated", "strongly elevated"), out["indicators"]
    assert out["observation"]["water_area_ha"] > 10


async def live_area() -> None:
    # Lake Garda: a large box holds as much water as its four quarters. The API returns the large box with larger
    # pixels, so counting them as 10 m pixels lost a quarter of the lake.
    west, south, east, north = 10.62, 45.505, 10.74, 45.595
    middle_lon, middle_lat = (west + east) / 2, (south + north) / 2
    boxes = [
        (west, south, east, north),
        (west, south, middle_lon, middle_lat),
        (middle_lon, south, east, middle_lat),
        (west, middle_lat, middle_lon, north),
        (middle_lon, middle_lat, east, north),
    ]
    day = Date(2025, 8, 3)

    async def water_ha(client: httpx.AsyncClient, box: tuple) -> float:
        _, feature = server._area_of_interest(None, None, 1.0, ",".join(map(str, box)))
        items = sentinel2.group_by_day(await sentinel2.search(client, feature, day, day))[day.isoformat()]
        return (await sentinel2.scene(client, day.isoformat(), items, feature))["water_area_ha"]

    async with httpx.AsyncClient(timeout=90) as client:
        whole, *quarters = await asyncio.gather(*(water_ha(client, box) for box in boxes))
    print("Garda water area, ha:", whole, "sum of quarters:", round(sum(quarters), 1))
    assert abs(whole - sum(quarters)) / whole < 0.01, (whole, quarters)


async def live_period() -> None:
    # Emilia-Romagna floods, 16-17 May 2023, Po river at Pontelagoscuro
    out = await _live(start_date="2023-05-16", end_date="2023-05-20", latitude=44.888, longitude=11.608)
    print(json.dumps({k: out.get(k) for k in ("baseline", "recovery", "after_period")}, indent=2))
    assert "error" not in out and out["mode"] == "period", out
    assert out["recovery"]["status"] == "recovered", out["recovery"]
    assert len(json.dumps(out)) < 8000  # compact enough for the model to read


async def live_tomorrow() -> None:
    # "tomorrow": the latest clear image up to today, labelled as not a forecast. In winter there may be none.
    out = await _live(start_date="tomorrow", latitude=37.35, longitude=-5.98, window_days=30)
    assert "date_note" in out["location"], out
    if "error" not in out:
        assert "not a prediction" in out["findings"][0], out
        assert out["observation"]["date"] <= Date.today().isoformat()


async def live_bathing() -> None:
    async def official(lat: float, lon: float, year: int) -> dict | None:
        async with httpx.AsyncClient(timeout=60) as client:
            found = await bathing.official_bathing(client, lat, lon, year)
        if "error" in found:
            print("SKIPPED (EEA unavailable):", found["error"][:120])
            return None
        return found

    # Lake Garda at Sirmione: EU-designated bathing sites nearby, classified Excellent
    if garda := await official(45.4929, 10.6077, 2024):
        assert garda["sites"] and garda["sites"][0]["latest_classification"] == "Excellent", garda
        assert garda["sites"][0]["latest_season"] >= 2024
    # Pleschinger See (Steyregg, Austria): classified Poor in 2024
    if pleschinger := await official(48.3206, 14.3314, 2024):
        assert pleschinger["sites"][0]["latest_classification"] == "Poor", pleschinger
        assert any("advising against" in f for f in bathing.bathing_findings(pleschinger))
    # Next to the EEA's placeholder point near Ljubljana: no fake 'EU' copies of other sites
    if ljubljana := await official(46.26523, 14.47346, 2024):
        assert all(s["country"] != "EU" for s in ljubljana["sites"]), ljubljana["sites"]
    # Avila Beach, California: outside EEA coverage, an empty list with an explicit note
    if avila := await official(35.18, -120.732, 2026):
        assert avila["sites"] == [] and "not a sign" in avila["note"]


async def live_usgs() -> None:
    # Potomac at Washington: more than 1,000 temperature rows, and stations that report every day
    async with httpx.AsyncClient(timeout=60) as client:
        field = await usgs.field_measurements(client, 38.80, -77.035, Date(2025, 8, 14))
    print(usgs.field_findings(field))
    temperature = field["stations"][0]["measurements"]["water_temperature"]
    assert (temperature["value"], temperature["date"], temperature["statistic"]) == (27.9, "2025-08-14", "mean"), field


async def test_live() -> None:
    await asyncio.gather(live_single_day(), live_area(), live_period(), live_tomorrow(), live_bathing(), live_usgs())
    print("live checks passed")


if __name__ == "__main__":
    test_offline()
    test_bathing()
    test_usgs()
    asyncio.run(test_tool())
    if "--offline" not in sys.argv:
        asyncio.run(test_live())
