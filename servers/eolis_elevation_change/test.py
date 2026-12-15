"""Offline tests for the service contract and EVE image attachment."""

import asyncio
import base64
import json
import sys
from pathlib import Path

import httpx
import pytest
from fastmcp import Client
from fastmcp.exceptions import ToolError

SERVER_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(SERVER_DIR))
sys.path.insert(0, str(SERVER_DIR.parents[1] / "shared"))

from eve_mcp_runtime.files import OutputFilesMiddleware  # noqa: E402

import server  # noqa: E402

IMAGE_URL = "https://storage.googleapis.com/cryosat-companion-data/1b47efe0-2c85-4870-af2a-323284f34c39.png"
PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+aT9sAAAAASUVORK5CYII="
)
POLYGON = {
    "type": "Polygon",
    "coordinates": [[[-16.79, 64.54], [-17.23, 64.32], [-16.68, 64.19], [-16.79, 64.54]]],
}


def mock_http(monkeypatch, handler):
    client_class = httpx.AsyncClient
    monkeypatch.setattr(server.httpx, "AsyncClient", lambda **kwargs: client_class(transport=httpx.MockTransport(handler), **kwargs))


def test_plot_attached_by_launcher(monkeypatch, tmp_path):
    requests = []

    def handler(request):
        requests.append(request)
        if request.method == "POST":
            return httpx.Response(200, json={"image_url": IMAGE_URL})
        return httpx.Response(200, content=PNG, headers={"content-type": "application/octet-stream"})

    mock_http(monkeypatch, handler)
    monkeypatch.setattr(server.tempfile, "gettempdir", lambda: str(tmp_path))

    async def run():
        server.mcp.add_middleware(OutputFilesMiddleware(server_dir=SERVER_DIR))
        async with Client(server.mcp) as client:
            result = await client.call_tool(
                "elevation_change", {"custom_polygon": POLYGON, "percentiles": [25, 75]}
            )
        return result

    result = asyncio.run(run())
    assert str(requests[0].url) == server.PLOT_URL
    assert json.loads(requests[0].content) == {"custom_polygon": POLYGON, "percentiles": [25, 75]}
    assert str(requests[1].url) == IMAGE_URL
    images = [item for item in result.content if item.type == "image"]
    assert len(images) == 1
    assert images[0].mime_type == "image/png"
    assert base64.b64decode(images[0].data) == PNG


def test_multipolygon_uses_service_defaults(monkeypatch, tmp_path):
    payloads = []
    geometry = {"type": "MultiPolygon", "coordinates": [POLYGON["coordinates"]]}

    def handler(request):
        if request.method == "POST":
            payloads.append(json.loads(request.content))
            return httpx.Response(200, json={"image_url": IMAGE_URL})
        return httpx.Response(200, content=PNG)

    mock_http(monkeypatch, handler)
    monkeypatch.setattr(server.tempfile, "gettempdir", lambda: str(tmp_path))
    result = json.loads(asyncio.run(server.elevation_change(server.MultiPolygon(**geometry))))
    assert payloads == [{"custom_polygon": geometry}]
    assert Path(result["image"]["path"]).read_bytes() == PNG


@pytest.mark.parametrize(
    ("response", "error"),
    [
        (httpx.Response(422, json={"detail": "invalid polygon"}), "invalid polygon"),
        (httpx.Response(200, json={}), "no valid image URL"),
        (httpx.Response(200, json={"image_url": "https://example.com/image.png"}), "unexpected image URL"),
    ],
)
def test_service_errors_are_reported(monkeypatch, response, error):
    mock_http(monkeypatch, lambda request: response)
    with pytest.raises(RuntimeError, match=error):
        asyncio.run(server.elevation_change(server.Polygon(**POLYGON)))


@pytest.mark.parametrize("body", [b"not a PNG", server.PNG_SIGNATURE + b"x" * 100])
def test_invalid_or_oversized_image_is_rejected(monkeypatch, body):
    monkeypatch.setattr(server, "MAX_IMAGE_BYTES", 50)
    mock_http(
        monkeypatch,
        lambda request: httpx.Response(200, json={"image_url": IMAGE_URL})
        if request.method == "POST"
        else httpx.Response(200, content=body),
    )
    with pytest.raises(RuntimeError, match="invalid PNG|attachment limit"):
        asyncio.run(server.elevation_change(server.Polygon(**POLYGON)))


def test_tool_rejects_out_of_range_percentiles():
    async def run():
        async with Client(server.mcp) as client:
            await client.call_tool("elevation_change", {"custom_polygon": POLYGON, "percentiles": [101]})

    with pytest.raises(ToolError, match="100"):
        asyncio.run(run())


@pytest.mark.parametrize(
    ("arguments", "expected"),
    [
        ([], {"transport": "streamable-http", "host": "0.0.0.0", "port": 8000, "stateless_http": True}),
        (["--transport", "stdio"], {"transport": "stdio"}),
    ],
)
def test_cli_transport(monkeypatch, arguments, expected):
    calls = []
    monkeypatch.setattr(sys, "argv", ["server.py", *arguments])
    monkeypatch.setattr(server.mcp, "run", lambda **kwargs: calls.append(kwargs))
    server.main()
    assert calls == [expected]
