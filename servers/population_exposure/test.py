"""Run offline launcher and exposure checks with a synthetic WorldPop count raster."""
import asyncio
import base64
import io
import json
import os
import sys
import tempfile
from pathlib import Path
from unittest.mock import AsyncMock, patch

import numpy as np
from fastmcp import Client
from PIL import Image
from polygon_exposure import estimate
from population_heatmap import make_answer
from rasterio.io import MemoryFile
from rasterio.transform import from_origin
from shapely.geometry import box, mapping

import server

SERVER_DIR = Path(__file__).resolve().parent
if (SERVER_DIR / "eve_mcp_runtime").is_dir():
    runtime_dir = SERVER_DIR
else:
    runtime_dir = SERVER_DIR.parent.parent / "shared"
sys.path.insert(0, str(runtime_dir))
from eve_mcp_runtime.files import OutputFilesMiddleware  # noqa: E402 (runtime path configured above)

server.mcp.add_middleware(OutputFilesMiddleware(server_dir=SERVER_DIR))

FIRE = box(.019, .019, .021, .021)


def fixture_raster(year=2026):
    counts = np.zeros((40, 40), dtype="float32")
    counts[19:21, 19:21] = 10
    counts[19, 21] = 7
    counts[4:10, 4:10] = -99999
    with MemoryFile() as mem:
        with mem.open(driver="GTiff", width=40, height=40, count=1, dtype="float32",
                      crs="EPSG:4326", transform=from_origin(0, .04, .001, .001),
                      nodata=-99999) as src:
            src.update_tags(YEAR=str(year), UNITS="people per cell")
            src.write(counts, 1)
        return mem.read()


def unpack_map(response):
    text = response.content[0]
    descriptor = json.loads(text.text)["map"]
    saved = Path(os.environ["POPULATION_EXPOSURE_SAVE_DIR"]) / descriptor["name"]
    data = saved.read_bytes()
    assert descriptor["mime_type"] == "image/png"
    assert descriptor["name"].endswith(".png")
    assert len(data) == descriptor["bytes"] and len(data) <= 25 * 1024 * 1024
    if os.name == "nt":
        # The registry launcher detects POSIX paths in its Linux container.
        assert descriptor["path"] == str(saved) and len(response.content) == 1
    else:
        assert descriptor["path"] == descriptor["name"]
        _, png = response.content
        assert png.type == "image" and png.mimeType == "image/png"
        assert base64.b64decode(png.data, validate=True) == data
    return json.loads(text.text)["summary"], data


async def test_mcp_response():
    with patch.object(server, "fetch_raster", AsyncMock(return_value=fixture_raster())):
        async with Client(server.mcp) as session:
            tools = await session.list_tools()
            assert [tool.name for tool in tools] == ["burned_area_population_exposure"]
            response = await session.call_tool_mcp(tools[0].name, {
                "perimeter": mapping(FIRE), "place": "Example",
                "fire_date": "2026-07-22", "year": 2026, "buffer_km": .5,
            })
            assert not response.isError, response.content[0]
            text, data = unpack_map(response)
            assert "inside the mapped perimeter: 40 residents" in text
            assert "0.5 km ring: 7 residents" in text
            with Image.open(io.BytesIO(data)) as image:
                assert image.format == "PNG"
                image.verify()
    print("Offline MCP test passed: 40 primary, 7 secondary, valid PNG.")


def test_buffer_distance():
    with MemoryFile(fixture_raster()) as mem:
        narrow = estimate(FIRE, mem.name, .05)
        wide = estimate(FIRE, mem.name, .5)
    assert narrow["inside_perimeter"]["estimated_residents"] == 40
    assert wide["inside_perimeter"]["estimated_residents"] == 40
    partial = narrow["outside_ring"]["estimated_residents"]
    assert 0 < partial < 7
    assert wide["outside_ring"]["estimated_residents"] == 7
    print(f"Buffer test passed: primary 40 in both cases; secondary {partial} at 50 m and 7 at 500 m.")


def test_zero_and_unassigned():
    raster = fixture_raster()
    # Both zones lie well within their respective zero-valued or masked patches.
    for geometry, expected in [(box(.029, .029, .031, .031), "0 residents"),
                               (box(.006, .032, .008, .034), "unavailable")]:
        text, _ = make_answer(geometry, "Example", "2026-07-22", 2026, .05, raster)
        assert f"inside the mapped perimeter: {expected}." in text
        assert f"0.05 km ring: {expected}." in text
    print("Coverage test passed: valid zero and unavailable are reported separately.")


async def test_population_year_policy():
    async with Client(server.mcp) as session:
        for requested, used, offset in [(2010, 2015, "5 years later"), (2031, 2030, "1 year earlier")]:
            args = {"perimeter": mapping(FIRE), "place": "Example", "fire_date": "2012-07-22",
                    "year": requested, "buffer_km": .5}
            fetch = AsyncMock(return_value=fixture_raster(used))
            with patch.object(server, "fetch_raster", fetch):
                rejected = await session.call_tool_mcp("burned_area_population_exposure", args)
                assert rejected.isError and "use_nearest_year" in rejected.content[0].text
                fetch.assert_not_awaited()
                args["use_nearest_year"] = True
                response = await session.call_tool_mcp("burned_area_population_exposure", args)
                assert not response.isError
                assert fetch.await_args.args[1] == used
                text, _ = unpack_map(response)
                assert f"WorldPop {used} ({offset} than requested {requested})" in text
                assert "2012-07-22" in text
    print("Population year tests passed for strict and opt-in modes.")


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as output, patch.dict(os.environ, {"POPULATION_EXPOSURE_SAVE_DIR": output}):
        asyncio.run(test_mcp_response())
        asyncio.run(test_population_year_policy())
    test_buffer_distance()
    test_zero_and_unassigned()
