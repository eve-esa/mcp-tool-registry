"""Offline tests for the service contract and EVE image attachment."""

import asyncio
import base64
import json
import runpy
import sys
from pathlib import Path
from typing import Literal, TypedDict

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
CSV_URL = "https://storage.googleapis.com/cryosat-companion-data/1b47efe0-2c85-4870-af2a-323284f34c39.csv"
CSV_URL_2 = "https://storage.googleapis.com/cryosat-companion-data/2b47efe0-2c85-4870-af2a-323284f34c39.csv"
PNG = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+aT9sAAAAASUVORK5CYII=")
CSV = b"time_series_data,percentile_50.0,time\n1.25,1.3,2020-01-01\n"


class PolygonData(TypedDict):
    type: Literal["Polygon"]
    coordinates: list[list[list[float]]]


POLYGON: PolygonData = {
    "type": "Polygon",
    "coordinates": [[[-16.79, 64.54], [-17.23, 64.32], [-16.68, 64.19], [-16.79, 64.54]]],
}
OUTLIERS = {
    "iqr_scale_factor": 1.5,
    "seasonal_interval_days": 360,
    "moving_average_window_duration_days": 30,
    "is_coverage_used": True,
}


def mock_http(monkeypatch, handler):
    client_class = httpx.AsyncClient
    monkeypatch.setattr(
        server.httpx, "AsyncClient", lambda **kwargs: client_class(transport=httpx.MockTransport(handler), **kwargs)
    )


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
            result = await client.call_tool("elevation_change", {"custom_polygon": POLYGON, "percentiles": [25, 75]})
        return result

    result = asyncio.run(run())
    assert str(requests[0].url) == f"{server.API_URL}/plot"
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


def test_csv_attached_by_launcher(monkeypatch, tmp_path):
    requests = []

    def handler(request):
        requests.append(request)
        if request.method == "POST":
            return httpx.Response(200, json={"csv_url": CSV_URL})
        return httpx.Response(200, content=CSV)

    mock_http(monkeypatch, handler)
    monkeypatch.setattr(server.tempfile, "gettempdir", lambda: str(tmp_path))

    async def run():
        if not any(isinstance(item, OutputFilesMiddleware) for item in server.mcp.middleware):
            server.mcp.add_middleware(OutputFilesMiddleware(server_dir=SERVER_DIR))
        async with Client(server.mcp) as client:
            return await client.call_tool(
                "elevation_change", {"custom_polygon": POLYGON, "percentiles": [50], "method": "csv"}
            )

    result = asyncio.run(run())
    assert str(requests[0].url) == f"{server.API_URL}/csv"
    assert json.loads(requests[0].content) == {"custom_polygon": POLYGON, "percentiles": [50]}
    assert str(requests[1].url) == CSV_URL
    files = [item.resource for item in result.content if item.type == "resource"]
    assert len(files) == 1
    assert files[0].mime_type == "text/csv"
    assert base64.b64decode(files[0].blob) == CSV


@pytest.mark.parametrize("datasets", [["EOLIS"], ["ATL15"], ["EOLIS", "ATL15"], ["ATL15", "EOLIS"]])
@pytest.mark.parametrize("method", ["plot", "csv"])
def test_dataset_and_outlier_options_through_mcp(monkeypatch, tmp_path, datasets, method):
    requests = []
    bodies = {CSV_URL: CSV, CSV_URL_2: b"time_series_data,time\n2,2021-01-01\n"}

    def handler(request):
        requests.append(request)
        if request.method == "POST":
            if method == "plot":
                return httpx.Response(200, json={"image_url": IMAGE_URL})
            if len(datasets) == 1:
                return httpx.Response(200, json={"csv_url": CSV_URL})
            return httpx.Response(200, json={"csv_urls": [CSV_URL, CSV_URL_2]})
        return httpx.Response(200, content=PNG if method == "plot" else bodies[str(request.url)])

    mock_http(monkeypatch, handler)
    monkeypatch.setattr(server.tempfile, "gettempdir", lambda: str(tmp_path))

    async def run():
        if not any(isinstance(item, OutputFilesMiddleware) for item in server.mcp.middleware):
            server.mcp.add_middleware(OutputFilesMiddleware(server_dir=SERVER_DIR))
        async with Client(server.mcp) as client:
            return await client.call_tool(
                "elevation_change",
                {"custom_polygon": POLYGON, "dataset_names": datasets, "method": method, "outlier_removal": OUTLIERS},
            )

    result = asyncio.run(run())
    assert json.loads(requests[0].content) == {
        "custom_polygon": POLYGON,
        "dataset_names": datasets,
        "outlier_removal": OUTLIERS,
    }
    if method == "plot":
        assert [item.type for item in result.content].count("image") == 1
    else:
        files = [item.resource for item in result.content if item.type == "resource"]
        assert len(files) == len(datasets)
        assert [base64.b64decode(file.blob) for file in files] == [
            bodies[url] for url in [CSV_URL, CSV_URL_2][: len(datasets)]
        ]
        for dataset, file in zip(datasets, files, strict=True):
            assert f"elevation_change_{dataset}_" in str(file.uri)
        if len(datasets) > 1:
            summary = next(json.loads(item.text) for item in result.content if item.type == "text")
            assert [item["dataset"] for item in summary["csvs"]] == datasets


@pytest.mark.parametrize("urls", [[], [CSV_URL], [CSV_URL, CSV_URL_2, CSV_URL], "not a list"])
def test_multiple_csv_url_count_must_match_datasets(monkeypatch, urls):
    mock_http(monkeypatch, lambda request: httpx.Response(200, json={"csv_urls": urls}))
    with pytest.raises(RuntimeError, match="unexpected number of csv URLs"):
        asyncio.run(server.elevation_change(server.Polygon(**POLYGON), method="csv", dataset_names=["EOLIS", "ATL15"]))


@pytest.mark.parametrize("datasets", [["EOLIS", "EOLIS"], ["unknown"]])
def test_invalid_dataset_selection_is_rejected(datasets):
    with pytest.raises(ValueError, match="Dataset names"):
        asyncio.run(server.elevation_change(server.Polygon(**POLYGON), dataset_names=datasets))


@pytest.mark.parametrize(
    "outliers",
    [{**OUTLIERS, "iqr_scale_factor": float("inf")}, {"iqr_scale_factor": 1.5}],
    ids=["non-finite", "missing-fields"],
)
def test_invalid_outlier_settings_are_rejected(outliers):
    async def run():
        async with Client(server.mcp) as client:
            await client.call_tool("elevation_change", {"custom_polygon": POLYGON, "outlier_removal": outliers})

    with pytest.raises(ToolError):
        asyncio.run(run())


@pytest.mark.parametrize(
    ("body", "error"),
    [
        (b"", "invalid CSV"),
        (b"<html>not a CSV</html>", "invalid CSV"),
        (b"\xff", "invalid CSV"),
        (b"x" * 51, "attachment limit"),
    ],
)
def test_csv_rejects_invalid_or_oversized_download(monkeypatch, body, error):
    monkeypatch.setattr(server, "MAX_FILE_BYTES", 50)
    mock_http(
        monkeypatch,
        lambda request: (
            httpx.Response(200, json={"csv_url": CSV_URL})
            if request.method == "POST"
            else httpx.Response(200, content=body)
        ),
    )
    with pytest.raises(RuntimeError, match=error):
        asyncio.run(server.elevation_change(server.Polygon(**POLYGON), method="csv"))


def test_csv_rejects_unexpected_url(monkeypatch):
    mock_http(monkeypatch, lambda request: httpx.Response(200, json={"csv_url": IMAGE_URL}))
    with pytest.raises(RuntimeError, match="unexpected csv URL"):
        asyncio.run(server.elevation_change(server.Polygon(**POLYGON), method="csv"))


@pytest.mark.parametrize("method", ["plot", "csv"])
@pytest.mark.parametrize(
    "response",
    [httpx.Response(200, content=b"not json"), httpx.Response(200, json=[]), httpx.Response(200, json={})],
    ids=["malformed-json", "wrong-shape", "missing-url"],
)
def test_invalid_api_response(monkeypatch, method, response):
    mock_http(monkeypatch, lambda request: response)
    label = "image" if method == "plot" else "csv"
    with pytest.raises(RuntimeError, match=f"no valid {label} URL"):
        asyncio.run(server.elevation_change(server.Polygon(**POLYGON), method=method))


@pytest.mark.parametrize("method", ["plot", "csv"])
@pytest.mark.parametrize("url", [None, 42, ["https://example.com"]])
def test_api_url_must_be_a_string(monkeypatch, method, url):
    key = "image_url" if method == "plot" else "csv_url"
    label = "image" if method == "plot" else "csv"
    mock_http(monkeypatch, lambda request: httpx.Response(200, json={key: url}))
    with pytest.raises(RuntimeError, match=f"invalid {label} URL"):
        asyncio.run(server.elevation_change(server.Polygon(**POLYGON), method=method))


@pytest.mark.parametrize(
    "url",
    [
        IMAGE_URL.replace("https://", "http://"),
        IMAGE_URL.replace("storage.googleapis.com", "example.com"),
        IMAGE_URL.replace("storage.googleapis.com", "user@storage.googleapis.com"),
        IMAGE_URL.replace("cryosat-companion-data", "another-bucket"),
        IMAGE_URL + "?redirect=example.com",
        IMAGE_URL + "#fragment",
    ],
    ids=["http", "host", "credentials", "bucket", "query", "fragment"],
)
def test_untrusted_image_urls_are_not_downloaded(monkeypatch, url):
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(200, json={"image_url": url})

    mock_http(monkeypatch, handler)
    with pytest.raises(RuntimeError, match="unexpected image URL"):
        asyncio.run(server.elevation_change(server.Polygon(**POLYGON)))
    assert len(requests) == 1


@pytest.mark.parametrize("status", [400, 422, 500])
def test_api_http_error_is_reported(monkeypatch, status):
    mock_http(monkeypatch, lambda request: httpx.Response(status, json={"detail": "upstream failure"}))
    with pytest.raises(RuntimeError, match=f"HTTP {status}.*upstream failure"):
        asyncio.run(server.elevation_change(server.Polygon(**POLYGON)))


@pytest.mark.parametrize("step", ["request", "download"])
def test_network_failure_is_not_hidden(monkeypatch, step):
    def handler(request):
        if step == "request" or request.method == "GET":
            raise httpx.ConnectError("network unavailable", request=request)
        return httpx.Response(200, json={"image_url": IMAGE_URL})

    mock_http(monkeypatch, handler)
    with pytest.raises(httpx.ConnectError, match="network unavailable"):
        asyncio.run(server.elevation_change(server.Polygon(**POLYGON)))


@pytest.mark.parametrize("step", ["request", "download"])
@pytest.mark.parametrize("status", [302, 404, 500])
def test_redirect_or_download_http_failure_is_not_hidden(monkeypatch, step, status):
    def handler(request):
        if (step == "request" and request.method == "POST") or (step == "download" and request.method == "GET"):
            return httpx.Response(status, headers={"location": "https://example.com"})
        return httpx.Response(200, json={"image_url": IMAGE_URL})

    mock_http(monkeypatch, handler)
    error = httpx.HTTPStatusError if step == "download" or status == 302 else RuntimeError
    with pytest.raises(error):
        asyncio.run(server.elevation_change(server.Polygon(**POLYGON)))


@pytest.mark.parametrize(
    ("method", "url", "content", "key", "mime"),
    [("plot", IMAGE_URL, PNG, "image", "image/png"), ("csv", CSV_URL, CSV, "csv", "text/csv")],
)
def test_size_boundary_and_output_metadata(monkeypatch, tmp_path, method, url, content, key, mime):
    monkeypatch.setattr(server, "MAX_FILE_BYTES", len(content))
    monkeypatch.setattr(server.tempfile, "gettempdir", lambda: str(tmp_path))
    mock_http(
        monkeypatch,
        lambda request: (
            httpx.Response(200, json={f"{key}_url": url})
            if request.method == "POST"
            else httpx.Response(200, content=content)
        ),
    )
    result = json.loads(asyncio.run(server.elevation_change(server.Polygon(**POLYGON), method=method)))
    path = Path(result[key]["path"])
    assert path.is_absolute()
    assert path.parent == tmp_path / "eolis_elevation_change"
    assert path.read_bytes() == content
    assert result[key] == {"name": path.name, "path": str(path), "mime_type": mime, "bytes": len(content)}


def test_invalid_method_fails_before_network_request():
    with pytest.raises(ValueError, match="Method must be"):
        asyncio.run(server.elevation_change(server.Polygon(**POLYGON), method="invalid"))  # ty: ignore[invalid-argument-type]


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
    monkeypatch.setattr(server, "MAX_FILE_BYTES", 50)
    mock_http(
        monkeypatch,
        lambda request: (
            httpx.Response(200, json={"image_url": IMAGE_URL})
            if request.method == "POST"
            else httpx.Response(200, content=body)
        ),
    )
    with pytest.raises(RuntimeError, match="invalid PNG|attachment limit"):
        asyncio.run(server.elevation_change(server.Polygon(**POLYGON)))


@pytest.mark.parametrize("percentile", [-1, 101, float("inf"), float("nan")])
def test_tool_rejects_out_of_range_percentiles(percentile):
    async def run():
        async with Client(server.mcp) as client:
            await client.call_tool("elevation_change", {"custom_polygon": POLYGON, "percentiles": [percentile]})

    with pytest.raises(ToolError):
        asyncio.run(run())


@pytest.mark.parametrize(
    "arguments",
    [
        {"custom_polygon": POLYGON, "method": "xml"},
        {"custom_polygon": {"type": "Point", "coordinates": [0, 0]}},
        {"custom_polygon": {"type": "Polygon", "coordinates": "invalid"}},
    ],
    ids=["invalid-method", "unsupported-geometry", "invalid-coordinates"],
)
def test_tool_rejects_invalid_arguments(arguments):
    async def run():
        async with Client(server.mcp) as client:
            await client.call_tool("elevation_change", arguments)

    with pytest.raises(ToolError):
        asyncio.run(run())


def test_tool_accepts_percentile_bounds(monkeypatch, tmp_path):
    payloads = []

    def handler(request):
        if request.method == "POST":
            payloads.append(json.loads(request.content))
            return httpx.Response(200, json={"image_url": IMAGE_URL})
        return httpx.Response(200, content=PNG)

    mock_http(monkeypatch, handler)
    monkeypatch.setattr(server.tempfile, "gettempdir", lambda: str(tmp_path))

    async def run():
        async with Client(server.mcp) as client:
            await client.call_tool("elevation_change", {"custom_polygon": POLYGON, "percentiles": [0, 100]})

    asyncio.run(run())
    assert payloads == [{"custom_polygon": POLYGON, "percentiles": [0, 100]}]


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


def test_cli_help(monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["server.py", "--help"])
    with pytest.raises(SystemExit) as exc:
        runpy.run_path(str(SERVER_DIR / "server.py"), run_name="__main__")
    assert exc.value.code == 0
    assert "--transport {stdio,streamable-http}" in capsys.readouterr().out
