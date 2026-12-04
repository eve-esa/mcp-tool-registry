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

    assert server._chl_from_ndci(-0.05) is None  # the fit would say ~10 µg/L: unreliable, not reported
    assert server._algae_level(-0.05) == "low"
    assert server._chl_delta(-0.05, 0.1) is None and server._chl_delta(0.1, 0.0) == 10.6
    assert server._algae_level(0.05) == "moderate"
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
    verdict, reason = server._screening(server._describe(scene), server._change(scene, baseline))
    assert verdict == "avoid" and "very muddy" in reason, reason

    # Clear lake, indicators low and below the baseline: lower than usual is not a concern
    clear = dict(
        scene,
        ndti={"mean": -0.5, "p10": -0.55, "median": -0.5, "p90": -0.48},
        ndci={"mean": -0.05, "p10": -0.06, "median": -0.05, "p90": -0.02},
    )
    clear_base = {"ndti_median": -0.40, "ndci_median": -0.01, "chl_a_ug_per_l_est": None}
    described, change = server._describe(clear), server._change(clear, clear_base)
    assert change["algae_vs_baseline"] == "similar" and change["turbidity_vs_baseline"] == "lower", change
    assert server._screening(described, change)[0] == "no concerns seen"
    assert server._screening(described, dict(change, algae_vs_baseline="higher")) == (
        "take care",
        "algae higher than in the preceding months",
    )

    # Recovery is judged on turbidity: day 33 still muddy, day 48 back to the baseline
    def row(day: int, turbidity: str | None) -> dict:
        return {"date": f"day{day}", "days_after_event": day, "turbidity_vs_baseline": turbidity}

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

    # Local news: accent- and case-insensitive stems, so Greek inflections match
    assert server._term_in_text("λύματα", server._fold("Έσπασε ο αγωγός ΛΥΜΆΤΩΝ"))
    assert server._term_in_text("απαγόρευση κολύμβησης", server._fold("Απαγορεύτηκε η κολύμβηση στην παραλία"))
    assert not server._term_in_text("Blaualgen", server._fold("Volleyball: Schwerin will wieder um Titel mitspielen"))
    assert server._country_code("Greece") == "GR" and server._country_code("gr") == "GR"
    try:
        server._country_code("Croatia")
        raise AssertionError("expected ValueError for an unsupported country")
    except ValueError:
        pass
    query = server._news_query("Heraklion", ["λύματα", "απαγόρευση κολύμβησης"], Date(2026, 7, 19), Date(2026, 7, 29))
    assert query == 'Heraklion (λύματα OR "απαγόρευση κολύμβησης") after:2026-07-18 before:2026-07-30', query
    rss = """<rss><channel>
      <item><title>Έσπασε ο αγωγός λυμάτων στην Αμμουδάρα - ΤΑ ΝΕΑ</title><source>ΤΑ ΝΕΑ</source>
        <pubDate>Wed, 22 Jul 2026 09:00:00 GMT</pubDate><link>https://news.google.com/a</link></item>
      <item><title>Έσπασε ο αγωγός λυμάτων στην Αμμουδάρα - Copy</title><source>Copy</source>
        <pubDate>Wed, 22 Jul 2026 10:00:00 GMT</pubDate><link>https://news.google.com/b</link></item>
      <item><title>Καιρός στην Κρήτη - Outlet</title><source>Outlet</source>
        <pubDate>Sat, 25 Jul 2026 09:00:00 GMT</pubDate><link>https://news.google.com/c</link></item>
      <item><title>Λύματα στο λιμάνι - Old</title><source>Old</source>
        <pubDate>Mon, 01 Jun 2026 09:00:00 GMT</pubDate><link>https://news.google.com/d</link></item>
    </channel></rss>"""
    items = server._parse_news(rss, ["λύματα"], Date(2026, 7, 26), Date(2026, 7, 19), Date(2026, 7, 29))
    assert [i["outlet"] for i in items] == ["ΤΑ ΝΕΑ", "Outlet"], items  # deduplicated, out-of-window dropped
    assert items[0]["topic_in_title"] and items[0]["days_from_visit"] == -4 and not items[1]["topic_in_title"]
    assert items[0]["title"] == "Έσπασε ο αγωγός λυμάτων στην Αμμουδάρα"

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

    out = json.loads(server.resolve_date("tomorrow", "Europe/Rome"))
    assert out["relation"] == "future" and out["days_from_today"] == 1 and "note" in out, out
    assert "Unknown time zone" in json.loads(server.resolve_date("today", "Mars/Olympus"))["error"]
    print("offline checks passed")


async def test_live() -> None:
    # Po river delta lagoons, a clear image exists on 2024-07-28
    out = json.loads(
        await server.get_water_quality(date="2024-07-28", latitude=44.985, longitude=12.375, radius_km=2.0)
    )
    print(json.dumps({k: out.get(k) for k in ("observation", "baseline", "change", "findings")}, indent=2))
    assert "error" not in out, out
    assert next(iter(out)) == "screening", list(out)
    assert out["observation"]["water_area_ha"] > 10

    # Lake Garda at Sirmione: EU-designated bathing sites nearby, classified Excellent
    out = json.loads(
        await server.get_water_quality(date="2024-08-10", latitude=45.4929, longitude=10.6077, radius_km=2.0)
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
        await server.get_water_quality(date="2024-08-15", latitude=48.3206, longitude=14.3314, radius_km=1.0)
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
        await server.get_water_quality(date="2026-09-29", latitude=35.18, longitude=-120.732, radius_km=2.0)
    )
    official = out["official_bathing_water"]
    if "error" in official:
        print("SKIPPED (EEA unavailable):", official["error"][:120])
    else:
        assert official["sites"] == [] and "not a sign" in official["note"]

    # Emilia-Romagna floods, 16-17 May 2023, Po river at Pontelagoscuro
    out = json.loads(
        await server.compare_water_quality(
            event_start="2023-05-16", event_end="2023-05-20", latitude=44.888, longitude=11.608, radius_km=2.0
        )
    )
    print(json.dumps({k: out.get(k) for k in ("baseline", "recovery", "after_event")}, indent=2))
    assert "error" not in out, out
    assert out["recovery"]["status"] == "recovered", out["recovery"]
    assert len(json.dumps(out)) < 8000  # compact enough for the model to read

    out = json.loads(await server.get_water_quality(date="2024-07-28", latitude=45.0, longitude=12.4, radius_km=40))
    assert "too large" in out["error"]
    # Local news: burst sewage main and swimming ban at Ammoudara, Heraklion (22 Jul), lifted on 24 Jul
    out = json.loads(await server.search_local_news(place="Heraklion", date="2026-07-26", country="Greece"))
    print(json.dumps(out, indent=2, ensure_ascii=False)[:2500])
    assert "error" not in out, out
    dates = {i["date"] for i in out["results"] if i["topic_in_title"]}
    assert {"2026-07-22", "2026-07-24"} <= dates, out["results"]
    assert "does not cover" in json.loads(await server.search_local_news("Split", "2026-07-26", "HR"))["error"]
    # "tomorrow": the latest clear image up to today, labelled as not a forecast
    out = json.loads(
        await server.get_water_quality(date="tomorrow", latitude=45.4929, longitude=10.6077, radius_km=2.0)
    )
    assert "error" not in out and "date_note" in out and "not a prediction" in out["findings"][0], out
    assert out["observation"]["date"] <= Date.today().isoformat()
    out = json.loads(await server.search_local_news(place="Sirmione", date="tomorrow", country="IT"))
    assert "error" not in out and "date_note" in out and out["window"][1] == Date.today().isoformat(), out
    out = json.loads(
        await server.compare_water_quality(event_start="tomorrow", event_end="tomorrow", latitude=45.49, longitude=10.6)
    )
    assert "nothing to compare yet" in out["error"], out
    print("live checks passed")


if __name__ == "__main__":
    test_offline()
    if "--offline" not in sys.argv:
        asyncio.run(test_live())
