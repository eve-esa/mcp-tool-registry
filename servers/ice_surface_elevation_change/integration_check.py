"""Exercise the Dockerized MCP server against Earthwave's live API.

Run from the repository root with::

    python -m servers.ice_surface_elevation_change.integration_check

Requires Docker with Buildx, the server's Python dependencies, and internet
access. The check builds a temporary image, starts a container on a local
port, calls the real service, and removes the container and image afterward.
It checks response structure and attachments, not scientific correctness.
"""

import asyncio
import base64
import csv
import io
import json
import subprocess
import time
from pathlib import Path
from uuid import uuid4

import httpx
from fastmcp import Client
from fastmcp.exceptions import ToolError

ROOT = Path(__file__).resolve().parents[2]
SERVER_DIR = Path(__file__).resolve().parent
# Jakobshavn Glacier
POLYGON = {
    "type": "Polygon",
    "coordinates": [
        [
            [-50.4053021571917, 69.66887516185577],
            [-50.4053021571917, 68.68223982638585],
            [-46.60935342100282, 68.68223982638585],
            [-46.60935342100282, 69.66887516185577],
            [-50.4053021571917, 69.66887516185577],
        ]
    ],
}
OUTLIERS = {
    "iqr_scale_factor": 1.5,
    "seasonal_interval_days": 360,
    "moving_average_window_duration_days": 30,
    "is_coverage_used": True,
}


def _wait_for_server(url: str) -> None:
    """Wait up to 60 seconds for the container's MCP endpoint.

    Parameters
    ----------
    url : str
        Local URL of the streamable HTTP MCP endpoint.

    Raises
    ------
    RuntimeError
        If the endpoint responds with an unexpected status.
    TimeoutError
        If the endpoint does not respond in time.
    """
    for _ in range(60):
        try:
            response = httpx.get(url, timeout=1)
        except httpx.TransportError:
            time.sleep(1)
            continue
        # A plain GET is not an MCP request; 405 indicates the endpoint is ready.
        if response.status_code != 405:
            raise RuntimeError(f"MCP endpoint returned unexpected HTTP {response.status_code}")
        return
    raise TimeoutError("Docker MCP server did not become ready within 60 seconds")


async def _check_server(url: str) -> None:
    """Check tool discovery, live outputs and invalid inputs over MCP.

    Exercises EOLIS and ATL15 separately and together, including plots,
    CSVs, percentile and outlier options, and polygon geometry variants.
    PNG signatures and CSV headers, rows, dataset labels and order are
    checked; returned data values are not scientifically validated.

    Parameters
    ----------
    url : str
        Local URL of the streamable HTTP MCP endpoint.
    """
    multipolygon = {"type": "MultiPolygon", "coordinates": [POLYGON["coordinates"]]}
    cases = [
        ("default EOLIS plot", {"custom_polygon": POLYGON}, []),
        (
            "ATL15 plot",
            {"custom_polygon": multipolygon, "dataset_names": ["ATL15"], "percentiles": [0, 100]},
            [],
        ),
        (
            "combined plot",
            {
                "custom_polygon": POLYGON,
                "dataset_names": ["EOLIS", "ATL15"],
                "percentiles": [25, 50, 75],
                "outlier_removal": OUTLIERS,
            },
            [],
        ),
        ("EOLIS CSV", {"custom_polygon": POLYGON, "method": "csv"}, ["EOLIS"]),
        (
            "ATL15 CSV",
            {"custom_polygon": POLYGON, "method": "csv", "dataset_names": ["ATL15"]},
            ["ATL15"],
        ),
        (
            "combined CSV",
            {
                "custom_polygon": POLYGON,
                "method": "csv",
                "dataset_names": ["ATL15", "EOLIS"],
                "percentiles": [25, 50, 75],
                "outlier_removal": OUTLIERS,
            },
            ["ATL15", "EOLIS"],
        ),
    ]
    invalid_cases = [
        ("percentile", {"custom_polygon": POLYGON, "percentiles": [101]}, "percentiles"),
        ("method", {"custom_polygon": POLYGON, "method": "xml"}, "method"),
        ("dataset", {"custom_polygon": POLYGON, "dataset_names": ["OTHER"]}, "dataset_names"),
        ("duplicate datasets", {"custom_polygon": POLYGON, "dataset_names": ["EOLIS", "EOLIS"]}, "distinct"),
        ("geometry", {"custom_polygon": {"type": "Point", "coordinates": [0, 0]}}, "custom_polygon"),
        (
            "outlier settings",
            {"custom_polygon": POLYGON, "outlier_removal": {"iqr_scale_factor": 1.5}},
            "outlier_removal",
        ),
    ]

    async with Client(url, timeout=300) as client:
        assert any(tool.name == "ice_surface_elevation_change" for tool in await client.list_tools())
        for name, arguments, datasets in cases:
            result = await client.call_tool("ice_surface_elevation_change", arguments)
            if not datasets:
                images = [item for item in result.content if item.type == "image"]
                assert len(images) == 1 and images[0].mime_type == "image/png", name
                assert base64.b64decode(images[0].data).startswith(b"\x89PNG\r\n\x1a\n"), name
            else:
                files = [item.resource for item in result.content if item.type == "resource"]
                assert len(files) == len(datasets), name
                for dataset, resource in zip(datasets, files, strict=True):
                    assert resource.mime_type == "text/csv" and f"elevation_change_{dataset}_" in str(resource.uri)
                    rows = list(csv.reader(io.StringIO(base64.b64decode(resource.blob).decode("utf-8-sig"))))
                    assert len(rows) > 1 and {"time", "time_series_data"} <= set(rows[0]), name
                    for percentile in arguments.get("percentiles", []):
                        assert f"percentile_{float(percentile)}" in rows[0], name
                if len(datasets) > 1:
                    summary = next(json.loads(item.text) for item in result.content if item.type == "text")
                    assert [item["dataset"] for item in summary["csvs"]] == datasets, name
            print(f"PASS: {name}", flush=True)

        for name, arguments, expected_error in invalid_cases:
            try:
                await client.call_tool("ice_surface_elevation_change", arguments)
            except ToolError as exc:
                assert expected_error in str(exc), f"Invalid {name} returned an unexpected error: {exc}"
                print(f"PASS: invalid {name} rejected", flush=True)
            else:
                raise AssertionError(f"Invalid {name} was accepted")


def main() -> None:
    """Build and run the server, perform the checks, and clean up Docker resources."""
    image = f"ice-surface-elevation-mcp-integration-{uuid4().hex}"
    subprocess.run(
        [
            "docker",
            "buildx",
            "build",
            "--load",
            "-t",
            image,
            "-f",
            str(SERVER_DIR / "Dockerfile"),
            "--build-context",
            "runtime=shared",
            str(SERVER_DIR),
        ],
        cwd=ROOT,
        check=True,
    )
    try:
        container = subprocess.run(
            ["docker", "run", "--detach", "--rm", "--publish", "127.0.0.1::8000", image],
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()
        try:
            port = (
                subprocess.run(["docker", "port", container, "8000/tcp"], check=True, capture_output=True, text=True)
                .stdout.strip()
                .rsplit(":", 1)[1]
            )
            url = f"http://127.0.0.1:{port}/mcp"
            _wait_for_server(url)
            asyncio.run(_check_server(url))
        finally:
            subprocess.run(["docker", "stop", "--time", "3", container], check=True, stdout=subprocess.DEVNULL)
    finally:
        subprocess.run(["docker", "image", "rm", image], check=True, stdout=subprocess.DEVNULL)


if __name__ == "__main__":
    main()
