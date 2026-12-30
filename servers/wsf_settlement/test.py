#!/usr/bin/env python3
"""
Integration test for the World Settlement Footprint MCP Server.

Starts the server locally over HTTP, connects with an MCP client and
exercises every tool through the protocol, including error handling.
No credentials required (WSF 2019 is public on DLR geoservice).

Usage:
    python test.py
    python test.py --port 9310
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

SERVER_DIR = Path(__file__).resolve().parent
SERVER_PY = SERVER_DIR / "server.py"
DEFAULT_PORT = 9320
STARTUP_TIMEOUT = 20
TOOL_TIMEOUT = 120

# Stuttgart city centre: dense built-up area.
STUTTGART = {"latitude": 48.7784, "longitude": 9.1800}
# Black Forest near Baiersbronn: mostly trees.
BLACK_FOREST = {"latitude": 48.5000, "longitude": 8.2500}
# Dubai Marina: mostly built before 2016, steady new building since.
DUBAI_MARINA = {"latitude": 25.0805, "longitude": 55.1403}
# Mid-Atlantic: no WorldCover tile.
OCEAN = {"latitude": 40.0, "longitude": -40.0}

passed = 0
failed = 0


def _section(title: str) -> None:
    print(f"\n{'=' * 60}\n  {title}\n{'=' * 60}")


def _check(condition: bool, label: str) -> None:
    global passed, failed
    if condition:
        passed += 1
        print(f"  [PASS] {label}")
    else:
        failed += 1
        print(f"  [FAIL] {label}")


async def _call(session: ClientSession, tool: str, args: dict) -> dict:
    t0 = time.time()
    result = await session.call_tool(tool, args)
    text = result.content[0].text
    print(f"  {tool}({args}) -> {time.time() - t0:.1f}s, {len(text)} chars")
    parsed = json.loads(text)
    print("  " + json.dumps(parsed, indent=2)[:1500].replace("\n", "\n  "))
    return parsed


async def run_tests(session: ClientSession) -> None:
    _section("LIST TOOLS")
    names = {t.name for t in (await session.list_tools()).tools}
    print(f"  {sorted(names)}")
    _check(
        {"get_settlement_share", "get_settlement_growth", "get_settlement_tracker", "assess_land_take"} <= names,
        "all tools registered",
    )

    _section("Stuttgart centre, 1 km")
    urban = await _call(session, "get_settlement_share", {**STUTTGART, "radius_m": 1000})
    _check(urban.get("settlement_percent", 0) >= 50, "Stuttgart centre is mostly settlement")

    _section("Black Forest, 1 km")
    forest = await _call(session, "get_settlement_share", {**BLACK_FOREST, "radius_m": 1000})
    _check(forest.get("settlement_percent", 100) < 10, "Black Forest has little settlement")

    _section("GROWTH: Stuttgart centre, 1 km")
    growth = await _call(session, "get_settlement_growth", {**STUTTGART, "radius_m": 1000})
    timeline = [p["settlement_percent"] for p in growth.get("timeline", [])]
    _check(len(timeline) == 7, "timeline has 7 milestones (1985-2015)")
    _check(timeline == sorted(timeline), "settlement never shrinks over time")
    _check(bool(timeline) and timeline[0] >= 30, "Stuttgart centre was already largely settled in 1985")

    _section("LAND TAKE: Stuttgart centre, 2 km")
    lt = await _call(session, "assess_land_take", {**STUTTGART, "radius_m": 2000})
    pattern = lt.get("growth_pattern_1986_2015_percent", {})
    _check(len(lt.get("land_take_by_period", [])) == 3, "three periods reported")
    _check(abs(sum(pattern.values()) - 100) < 0.5, "growth pattern shares sum to 100%")
    _check("disclaimer" in lt.get("policy_context", {}), "policy context includes disclaimer")

    _section("TRACKER: Dubai Marina, 2 km")
    tr = await _call(session, "get_settlement_tracker", {**DUBAI_MARINA, "radius_m": 2000})
    steps = tr.get("new_settlement_by_half_year", [])
    _check(len(steps) == 19, "19 half-years reported (2017-01 to 2026-01)")
    _check(
        bool(steps) and steps[0]["first_detected"] == "2017-01-01" and steps[-1]["first_detected"] == "2026-01-01",
        "first and last half-year dates are right",
    )
    _check(abs(tr.get("total_area_ha", 0) - 1256.6) < 2, "circle area is pi * r^2 (1256.6 ha)")
    _check(250 <= tr.get("settlement_already_present_at_start_ha", 0) <= 340, "most of the marina was already built in 2016")
    _check(30 <= tr.get("new_settlement_total_ha_2017_2026", 0) <= 70, "new settlement is a small share (about 49 ha)")
    _check(
        abs(sum(s["new_ha"] for s in steps) - tr.get("new_settlement_total_ha_2017_2026", -99)) < 1.0,
        "half-years add up to the total",
    )
    _check(
        "already settled" in tr.get("summary", "") and "NOT new construction" in tr.get("summary", ""),
        "summary states the existing settlement before the new settlement",
    )
    _check("10 m" in tr.get("note", "") or tr.get("resolution_m") == 10, "10 m resolution is stated")

    _section("TRACKER: Black Forest, 1 km")
    tf = await _call(session, "get_settlement_tracker", {**BLACK_FOREST, "radius_m": 1000})
    _check(tf.get("settlement_now_percent", 100) < 10, "Black Forest has little settlement in the Tracker too")

    _section("ERRORS")
    r = await _call(session, "get_settlement_share", {**OCEAN, "radius_m": 500})
    _check("error" in r, "open ocean gives a clear error")
    r = await _call(session, "get_settlement_share", {**STUTTGART, "radius_m": 50000})
    _check("error" in r and "radius_m" in r["error"], "oversized radius is rejected")
    r = await _call(session, "get_settlement_share", {"latitude": 95, "longitude": 0})
    _check("error" in r and "latitude" in r["error"], "invalid latitude is rejected")
    r = await _call(session, "get_settlement_tracker", {**STUTTGART, "radius_m": 50000})
    _check("error" in r and "radius_m" in r["error"], "tracker rejects an oversized radius")


async def main_async(port: int) -> None:
    url = f"http://localhost:{port}/mcp"
    proc = subprocess.Popen(
        [sys.executable, str(SERVER_PY), "--transport", "streamable-http", "--port", str(port)],
        env=os.environ.copy(),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        deadline = time.monotonic() + STARTUP_TIMEOUT
        async with httpx.AsyncClient() as client:
            while True:
                try:
                    await client.get(url)
                    break
                except httpx.ConnectError:
                    if time.monotonic() > deadline:
                        raise TimeoutError("server did not start") from None
                    await asyncio.sleep(0.3)

        async with httpx.AsyncClient(timeout=httpx.Timeout(TOOL_TIMEOUT)) as http:
            async with streamable_http_client(url, http_client=http) as (read, write, _):
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    await run_tests(session)
    finally:
        proc.send_signal(signal.SIGTERM)
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()


def main() -> None:
    parser = argparse.ArgumentParser(description="Integration test for the World Settlement Footprint MCP Server")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    args = parser.parse_args()
    asyncio.run(main_async(args.port))
    _section(f"RESULT: {passed} passed, {failed} failed")
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
