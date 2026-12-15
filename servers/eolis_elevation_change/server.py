"""EOLIS elevation-change MCP server."""

from __future__ import annotations

import argparse
import csv
import io
import json
import re
import tempfile
from pathlib import Path
from typing import Annotated, Literal
from urllib.parse import urlsplit

import httpx
from fastmcp import FastMCP
from pydantic import BaseModel, Field

API_URL = "https://production---ew-online-processing-hnpxycbaha-ew.a.run.app/companion/elevation_change"
MAX_FILE_BYTES = 25 * 1024 * 1024
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"

mcp = FastMCP("EOLIS Elevation Change")


class Polygon(BaseModel):
    type: Literal["Polygon"]
    coordinates: list[list[list[float]]]


class MultiPolygon(BaseModel):
    type: Literal["MultiPolygon"]
    coordinates: list[list[list[list[float]]]]


class OutlierRemoval(BaseModel):
    iqr_scale_factor: Annotated[float, Field(allow_inf_nan=False, description="IQR scale factor for outlier detection.")]
    seasonal_interval_days: Annotated[float, Field(allow_inf_nan=False, description="Seasonal interval in days.")]
    moving_average_window_duration_days: Annotated[
        float, Field(allow_inf_nan=False, description="Moving average window duration in days.")
    ]
    is_coverage_used: bool = Field(description="Whether to use coverage data in outlier removal.")


async def _download_file(
    client: httpx.AsyncClient, file_url: object, method: Literal["plot", "csv"]
) -> bytearray:
    label = "image" if method == "plot" else "csv"
    extension = "png" if method == "plot" else "csv"
    if not isinstance(file_url, str):
        raise RuntimeError(f"Elevation processing returned an invalid {label} URL.")
    url = urlsplit(file_url)
    if (
        url.scheme != "https"
        or url.netloc != "storage.googleapis.com"
        or not re.fullmatch(rf"/cryosat-companion-data/[0-9a-f-]{{36}}\.{extension}", url.path)
        or url.query
        or url.fragment
    ):
        raise RuntimeError(f"Elevation processing returned an unexpected {label} URL.")

    data = bytearray()
    async with client.stream("GET", file_url) as file_response:
        file_response.raise_for_status()
        async for chunk in file_response.aiter_bytes():
            data.extend(chunk)
            if len(data) > MAX_FILE_BYTES:
                raise RuntimeError(f"The elevation {label} exceeds the 25 MiB attachment limit.")
    if method == "plot" and not data.startswith(PNG_SIGNATURE):
        raise RuntimeError("The elevation service returned an invalid PNG image.")
    if method == "csv":
        try:
            header = next(csv.reader(io.StringIO(data.decode("utf-8-sig"))))
        except (UnicodeDecodeError, csv.Error, StopIteration) as exc:
            raise RuntimeError("The elevation service returned an invalid CSV file.") from exc
        if not {"time", "time_series_data"}.issubset(header):
            raise RuntimeError("The elevation service returned an invalid CSV file.")
    return data


def _write_attachments(
    files: list[bytearray], datasets: list[Literal["EOLIS", "ATL15"]], method: Literal["plot", "csv"]
) -> str:
    label = "image" if method == "plot" else "csv"
    extension = "png" if method == "plot" else "csv"
    mime_type = "image/png" if method == "plot" else "text/csv"
    output_dir = Path(tempfile.gettempdir()) / "eolis_elevation_change"
    output_dir.mkdir(parents=True, exist_ok=True)
    attachments = []
    for index, data in enumerate(files):
        prefix = f"elevation_change_{datasets[index]}_" if method == "csv" else "elevation_change_"
        with tempfile.NamedTemporaryFile(prefix=prefix, suffix=f".{extension}", dir=output_dir, delete=False) as output:
            output.write(data)
            path = Path(output.name).resolve()
        attachment = {"name": path.name, "path": str(path), "mime_type": mime_type, "bytes": len(data)}
        if method == "csv" and len(datasets) > 1:
            attachment["dataset"] = datasets[index]
        attachments.append(attachment)
    if len(attachments) == 1:
        return json.dumps({label: attachments[0]})
    return json.dumps({"csvs": attachments})


@mcp.tool()
async def elevation_change(
    custom_polygon: Polygon | MultiPolygon,
    percentiles: list[Annotated[float, Field(ge=0, le=100, allow_inf_nan=False)]] | None = None,
    method: Literal["plot", "csv"] = "plot",
    dataset_names: list[Literal["EOLIS", "ATL15"]] | None = None,
    outlier_removal: OutlierRemoval | None = None,
) -> str:
    """Get ice surface elevation change over time for the selected area.

    Uses Earthwave's API and defaults to CryoTEMPO-EOLIS. Data is only
    available in areas covered by the gridded product.

    Parameters
    ----------
    custom_polygon : Polygon | MultiPolygon
        GeoJSON geometry in WGS84 (EPSG:4326), with coordinates in longitude,
        latitude order. Polygon rings must be closed. This is a geometry, not
        a GeoJSON Feature or a bounding box.
    percentiles : list[float] | None
        Optional percentiles from 0 to 100 to include alongside the mean.
    method : Literal["plot", "csv"]
        Return a PNG plot (default) or CSV time-series data.
    dataset_names : list[Literal["EOLIS", "ATL15"]] | None
        Select EOLIS, ATL15, or both. Defaults to EOLIS.
    outlier_removal : OutlierRemoval | None
        Optional outlier-removal settings. All four fields are required.

    Returns
    -------
    str
        JSON describing the generated files. The EVE launcher attaches them.
    """
    if method not in ("plot", "csv"):
        raise ValueError("Method must be 'plot' or 'csv'.")
    if dataset_names and (
        any(name not in ("EOLIS", "ATL15") for name in dataset_names)
        or len(set(dataset_names)) != len(dataset_names)
    ):
        raise ValueError("Dataset names must be distinct and selected from EOLIS and ATL15.")
    datasets: list[Literal["EOLIS", "ATL15"]] = dataset_names or ["EOLIS"]
    label = "image" if method == "plot" else "csv"
    payload = {"custom_polygon": custom_polygon.model_dump()}
    if percentiles is not None:
        payload["percentiles"] = percentiles
    if dataset_names is not None:
        payload["dataset_names"] = dataset_names
    if outlier_removal is not None:
        payload["outlier_removal"] = outlier_removal.model_dump()

    async with httpx.AsyncClient(timeout=180.0, follow_redirects=False) as client:
        response = await client.post(f"{API_URL}/{method}", json=payload)
        if response.is_error:
            raise RuntimeError(
                f"Elevation processing failed (HTTP {response.status_code}): {response.text[:1000]}"
            )
        response.raise_for_status()
        try:
            result = response.json()
            urls = result["csv_urls"] if method == "csv" and len(datasets) > 1 else [result[f"{label}_url"]]
        except (ValueError, KeyError, TypeError) as exc:
            raise RuntimeError(f"Elevation processing returned no valid {label} URL.") from exc

        expected_count = len(datasets) if method == "csv" else 1
        if not isinstance(urls, list) or len(urls) != expected_count:
            raise RuntimeError(f"Elevation processing returned an unexpected number of {label} URLs.")
        files = [await _download_file(client, file_url, method) for file_url in urls]

    return _write_attachments(files, datasets, method)


def main() -> None:
    """Run the server locally; use the EVE launcher for image attachments."""
    parser = argparse.ArgumentParser(description="EOLIS elevation change MCP server")
    parser.add_argument("--transport", choices=["stdio", "streamable-http"], default="streamable-http")
    args = parser.parse_args()
    if args.transport == "stdio":
        mcp.run(transport="stdio")
    else:
        mcp.run(transport="streamable-http", host="0.0.0.0", port=8000, stateless_http=True)


if __name__ == "__main__":
    main()
