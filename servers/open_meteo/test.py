"""
Checks for the Open-Meteo MCP server: python test.py

The tools are called through the MCP protocol (in-memory client, no port). Most checks use the live Open-Meteo APIs,
so a pass means the whole chain works. The checks marked "offline" need no network.

What is checked (30 checks):
    Tools         the 17 tools are exposed, read-only, with the server instructions (offline)
    Schemas       required arguments of weather_archive, ensemble_forecast and climate_projection (offline)
    Chain         geocoding finds Rome, and weather_archive for those coordinates returns three plausible January
                  maxima (ERA5 history does not change, so the check is a range, not a number)
    Elevation     one point, and two points in one call
    Models        weather_forecast and the seven model tools each answer with a model named in their description
    Other tools   air_quality, marine_weather, flood_forecast, seasonal_forecast, climate_projection and
                  ensemble_forecast each return the series that was asked for
    Booleans      current_weather=True reaches Open-Meteo as true
    Errors        bad coordinates, no variables, an unknown variable, mismatched elevation lists and an unreachable
                  host each come back as a tool error with a readable message, not a crash
    Truncation    a year of hourly data is cut under 25,000 characters with every series the same length (offline)
    Cache         an identical second request is served from memory (offline)
    Parallel      12 calls at once all succeed

Exit code 0 = all checks passed, 1 = at least one failed.
"""

import asyncio
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))  # so "import server" works from any folder

import openmeteo_client  # noqa: E402
from fastmcp import Client  # noqa: E402
from fastmcp.exceptions import ToolError  # noqa: E402

import server  # noqa: E402

EXPECTED_TOOLS = {
    "air_quality", "climate_projection", "dwd_icon_forecast", "ecmwf_forecast", "elevation", "ensemble_forecast",
    "flood_forecast", "gem_forecast", "geocoding", "gfs_forecast", "jma_forecast", "marine_weather",
    "meteofrance_forecast", "metno_forecast", "seasonal_forecast", "weather_archive", "weather_forecast",
}  # fmt: skip

ROME = {"latitude": 41.89, "longitude": 12.51}

failures: list[str] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    print(f"{'PASS' if ok else 'FAIL'}  {name}{('  ' + detail) if detail else ''}")
    if not ok:
        failures.append(name)


def _json(result) -> dict:
    return json.loads(result.content[0].text)


async def _error(client: Client, tool: str, args: dict) -> str | None:
    """The message of the tool error, or None if the call did not fail."""
    result = await client.call_tool(tool, args, raise_on_error=False)
    return (result.content[0].text if result.content else "") if result.is_error else None


async def main() -> None:
    async with Client(server.mcp) as client:
        tools = await client.list_tools()
        names = {t.name for t in tools}
        check(
            "tools: the 17 tools (offline)",
            names == EXPECTED_TOOLS,
            f"missing={sorted(EXPECTED_TOOLS - names)} extra={sorted(names - EXPECTED_TOOLS)}",
        )
        instructions = client.instructions or ""
        check(
            "instructions name the tools to choose from (offline)",
            all(name in instructions for name in ("geocoding", "weather_archive", "gfs_forecast")),
        )
        check("tools are read-only (offline)", all(t.annotations and t.annotations.read_only_hint for t in tools))

        by_name = {t.name: t.input_schema for t in tools}
        required = {
            n: set(by_name[n].get("required", []))
            for n in ("weather_archive", "ensemble_forecast", "climate_projection")
        }
        check(
            "required arguments (offline)",
            required["weather_archive"] == {"latitude", "longitude", "start_date", "end_date"}
            and required["ensemble_forecast"] == {"latitude", "longitude", "models"}
            and required["climate_projection"] == {"latitude", "longitude", "start_date", "end_date"},
            str(required),
        )

        descriptions = {t.name: json.dumps(t.input_schema) + (t.description or "") for t in tools}
        check(
            "forecast_days says it cannot be combined with start_date (offline)",
            all(
                "Not with start_date/end_date" in descriptions[n]
                for n in ("weather_forecast", "air_quality", "ensemble_forecast")
            ),
        )
        check(
            "forecast_days says today is day 1 (offline)",
            all("counting today as day 1" in descriptions[n] for n in ("weather_forecast", "air_quality"))
            and "forecast_days=1` is today only" in instructions,
        )
        check(
            "climate_projection says its default is one model, not all (offline)",
            "all of them" not in descriptions["climate_projection"]
            and "MRI_AGCM3_2_S only" in descriptions["climate_projection"],
        )

        # --- the chain geocoding -> archive ---
        geo = _json(await client.call_tool("geocoding", {"name": "Rome", "count": 3, "countryCode": "IT"}))
        rome = (geo.get("results") or [{}])[0]
        check(
            "geocoding finds Rome",
            rome.get("country") == "Italy" and 41 < rome.get("latitude", 0) < 43,
            f"{rome.get('name')}, {rome.get('country')} {rome.get('latitude')},{rome.get('longitude')}",
        )
        archive = _json(
            await client.call_tool(
                "weather_archive",
                {
                    "latitude": rome["latitude"],
                    "longitude": rome["longitude"],
                    "start_date": "2023-01-01",
                    "end_date": "2023-01-03",
                    "daily": ["temperature_2m_max"],
                    "timezone": "auto",
                },
            )
        )
        tmax = archive.get("daily", {}).get("temperature_2m_max", [])
        check(
            "weather_archive: three plausible January maxima for Rome",
            len(tmax) == 3 and all(8 < v < 22 for v in tmax),
            f"tmax={tmax}",
        )

        # --- elevation ---
        one = _json(await client.call_tool("elevation", ROME))
        two = _json(await client.call_tool("elevation", {"latitude": [41.89, 48.85], "longitude": [12.51, 2.35]}))
        check(
            "elevation: Rome, and Rome with Paris in one call",
            0 < one["elevation"][0] < 150 and len(two["elevation"]) == 2,
            f"{one['elevation']} {two['elevation']}",
        )

        # --- forecast family: each answers with a model named in its description ---
        models = {
            "weather_forecast": None, "dwd_icon_forecast": "dwd_icon_global", "gfs_forecast": "ncep_gfs_global",
            "meteofrance_forecast": "meteofrance_arpege_europe", "ecmwf_forecast": "ecmwf_ifs025",
            "jma_forecast": "jma_gsm", "metno_forecast": "metno_seamless", "gem_forecast": "gem_global",
        }  # fmt: skip
        sizes = {}
        for tool, model in models.items():
            args = {**ROME, "hourly": ["temperature_2m"], "forecast_days": 1, **({"models": model} if model else {})}
            data = _json(await client.call_tool(tool, args))
            sizes[tool] = len(data.get("hourly", {}).get("temperature_2m", []))
        check(
            "weather_forecast and the 7 model tools each return a day of hourly values",
            all(n >= 24 for n in sizes.values()),
            str(sizes),
        )

        # --- the other tools ---
        air = _json(await client.call_tool("air_quality", {**ROME, "hourly": ["pm2_5"], "forecast_days": 1}))
        marine = _json(
            await client.call_tool(
                "marine_weather", {"latitude": 41.2, "longitude": 12.2, "hourly": ["wave_height"], "forecast_days": 1}
            )
        )
        flood = _json(
            await client.call_tool("flood_forecast", {**ROME, "forecast_days": 5})
        )  # daily defaults to river_discharge
        seasonal = _json(
            await client.call_tool("seasonal_forecast", {**ROME, "daily": ["temperature_2m_max"], "forecast_days": 10})
        )
        climate = _json(
            await client.call_tool(
                "climate_projection",
                {
                    **ROME,
                    "start_date": "2040-01-01",
                    "end_date": "2040-01-05",
                    "daily": ["temperature_2m_max"],
                    "models": ["MRI_AGCM3_2_S"],
                },
            )
        )
        ensemble = _json(
            await client.call_tool(
                "ensemble_forecast",
                {**ROME, "models": "icon_seamless_eps", "hourly": ["temperature_2m"], "forecast_days": 1},
            )
        )
        check("air_quality: 24 hourly pm2_5 values", len(air["hourly"]["pm2_5"]) == 24)
        check("marine_weather: 24 hourly wave heights", len(marine["hourly"]["wave_height"]) == 24)
        check("flood_forecast: 5 daily discharges by default", len(flood["daily"]["river_discharge"]) == 5)
        check("seasonal_forecast: 10 daily maxima", len(seasonal["daily"]["temperature_2m_max"]) == 10)
        check("climate_projection: 5 daily maxima in 2040", len(climate["daily"]["temperature_2m_max"]) == 5)
        members = [k for k in ensemble["hourly"] if k.startswith("temperature_2m")]
        check("ensemble_forecast: several members", len(members) > 5, f"{len(members)} series")

        current = _json(await client.call_tool("weather_forecast", {**ROME, "current_weather": True}))
        check("current_weather=True reaches Open-Meteo as true", "current_weather" in current)

        # --- errors ---
        for label, tool, args, expect in [
            ("bad coordinates", "elevation", {"latitude": 999, "longitude": 0}, "latitude"),
            ("no variables", "weather_forecast", ROME, "at least one of"),
            (
                "unknown variable",
                "weather_forecast",
                {**ROME, "hourly": ["not_a_variable"]},
                "Invalid request parameters",
            ),
            ("mismatched lists", "elevation", {"latitude": [1, 2], "longitude": [1]}, "one of each per point"),
        ]:
            message = await _error(client, tool, args)
            check(
                f"error: {label}",
                message is not None and expect.lower() in message.lower(),
                (message or "no error")[:90].replace("\n", " "),
            )
        os.environ["OPEN_METEO_GEOCODING_API_URL"] = "http://127.0.0.1:9"
        try:
            message = await _error(client, "geocoding", {"name": "Rome"})
        finally:
            del os.environ["OPEN_METEO_GEOCODING_API_URL"]
        check(
            "error: unreachable host",
            message is not None and "Could not reach Open-Meteo" in message,
            (message or "no error")[:90],
        )

        # --- parallel ---
        results = await asyncio.gather(
            *[client.call_tool("elevation", {"latitude": 40 + i * 0.5, "longitude": 10 + i * 0.5}) for i in range(12)],
            return_exceptions=True,
        )
        ok_count = sum(not isinstance(r, Exception) and not r.is_error for r in results)
        check("12 parallel calls all succeed", ok_count == 12, f"{ok_count}/12")

    # --- offline: truncation and cache ---
    times = [f"t{i}" for i in range(9000)]
    big = {"latitude": 1, "hourly": {"time": times, "temperature_2m": [1.5] * 9000, "precipitation": [0.1] * 9000}}
    cut = json.loads(openmeteo_client.render(big))
    sizes = {len(v) for v in cut["hourly"].values()}
    check(
        "truncation: under 25,000 characters, series stay the same length (offline)",
        cut.get("truncated") is True
        and len(openmeteo_client.render(big)) <= 25_000
        and len(sizes) == 1
        and 0 < sizes.pop() < 9000,
    )
    small = {"latitude": 1, "hourly": {"time": ["a"], "temperature_2m": [1.5]}}
    check("truncation: a small answer is untouched (offline)", json.loads(openmeteo_client.render(small)) == small)

    # 456 series (2 models x 5 variables x ~45 members) cannot get under the limit even at one value each
    names = [f"temperature_2m_max_member{i:02d}_ecmwf_ifs025_ensemble" for i in range(456)]
    wide = {"latitude": 1, "daily": {"time": ["2026-12-15"], **{n: [1.5] for n in names}}}
    try:
        openmeteo_client.render(wide)
        refused = None
    except ToolError as exc:
        refused = str(exc)
    check(
        "truncation: a response that cannot fit is refused with advice, not returned oversized (offline)",
        refused is not None and "fewer variables" in refused,
        (refused or "returned")[:90],
    )

    flat = {"hourly": {"time": ["t"] * 48, "pm2_5": [0.0] * 48, "european_aqi": [0] * 48, "birch_pollen": [0] * 48}}
    server._warn_if_all_zero(flat, "auto")
    check(
        "air quality: all-zero pollutants get a warning that points to cams_global (offline)",
        "pm2_5" in flat.get("warning", "") and "european_aqi" in flat["warning"] and "cams_global" in flat["warning"],
    )
    ok = {
        "hourly": {"time": ["t"] * 48, "pm2_5": [0.0, 4.9] * 24, "birch_pollen": [0] * 48, "alder_pollen": [None] * 48}
    }
    server._warn_if_all_zero(ok, "auto")
    check("air quality: real data, zero pollen and null pollen get no warning (offline)", "warning" not in ok)

    openmeteo_client._cache.clear()
    calls = 0
    real = openmeteo_client._download

    async def counting(*args, **kwargs):
        nonlocal calls
        calls += 1
        return await real(*args, **kwargs)

    openmeteo_client._download = counting
    try:
        for _ in range(2):
            await openmeteo_client.get_json("forecast", "/v1/elevation", {"latitude": 41.89, "longitude": 12.51}, 60)
    finally:
        openmeteo_client._download = real
    check("cache: two identical requests make one download", calls == 1, f"{calls} download(s)")


if __name__ == "__main__":
    asyncio.run(main())
    print(f"\n{'ALL CHECKS PASSED' if not failures else f'{len(failures)} FAILED: ' + ', '.join(failures)}")
    sys.exit(1 if failures else 0)
