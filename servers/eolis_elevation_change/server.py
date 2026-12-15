"""EOLIS elevation-change plot MCP server."""

from __future__ import annotations

import argparse
import json
import re
import tempfile
from pathlib import Path
from typing import Annotated, Literal
from urllib.parse import urlsplit

import httpx
from fastmcp import FastMCP
from pydantic import BaseModel, Field

PLOT_URL = "https://production---ew-online-processing-hnpxycbaha-ew.a.run.app/companion/elevation_change/plot"
MAX_IMAGE_BYTES = 25 * 1024 * 1024
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"

mcp = FastMCP("EOLIS Elevation Change")


class Polygon(BaseModel):
    type: Literal["Polygon"]
    coordinates: list[list[list[float]]]


class MultiPolygon(BaseModel):
    type: Literal["MultiPolygon"]
    coordinates: list[list[list[list[float]]]]


@mcp.tool()
async def elevation_change(
    custom_polygon: Polygon | MultiPolygon,
    percentiles: list[Annotated[float, Field(ge=0, le=100, allow_inf_nan=False)]] | None = None,
) -> str:
    """Plot CryoSat elevation change over time and the selected region.

    Uses Earthwave's API with its default EOLIS dataset and processing settings.
    Data is only available in areas covered by the CryoTEMPO-EOLIS gridded
    product.

    Parameters
    ----------
    custom_polygon : Polygon | MultiPolygon
        GeoJSON geometry in WGS84 (EPSG:4326), with coordinates in longitude,
        latitude order. Polygon rings must be closed. This is a geometry, not
        a GeoJSON Feature or a bounding box.
    percentiles : list[float] | None
        Optional percentiles from 0 to 100 to plot alongside the mean.

    Returns
    -------
    str
        JSON describing the generated PNG. The EVE launcher attaches the image.
    """
    payload = {"custom_polygon": custom_polygon.model_dump()}
    if percentiles is not None:
        payload["percentiles"] = percentiles

    async with httpx.AsyncClient(timeout=180.0, follow_redirects=False) as client:
        response = await client.post(PLOT_URL, json=payload)
        if response.is_error:
            raise RuntimeError(
                f"Elevation processing failed (HTTP {response.status_code}): {response.text[:1000]}"
            )
        response.raise_for_status()
        try:
            image_url = response.json()["image_url"]
        except (ValueError, KeyError, TypeError) as exc:
            raise RuntimeError("Elevation processing returned no valid image URL.") from exc

        if not isinstance(image_url, str):
            raise RuntimeError("Elevation processing returned an invalid image URL.")
        url = urlsplit(image_url)
        if (
            url.scheme != "https"
            or url.netloc != "storage.googleapis.com"
            or not re.fullmatch(r"/cryosat-companion-data/[0-9a-f-]{36}\.png", url.path)
            or url.query
            or url.fragment
        ):
            raise RuntimeError("Elevation processing returned an unexpected image URL.")

        image = bytearray()
        async with client.stream("GET", image_url) as image_response:
            image_response.raise_for_status()
            async for chunk in image_response.aiter_bytes():
                image.extend(chunk)
                if len(image) > MAX_IMAGE_BYTES:
                    raise RuntimeError("The elevation image exceeds the 25 MiB attachment limit.")
        if not image.startswith(PNG_SIGNATURE):
            raise RuntimeError("The elevation service returned an invalid PNG image.")

    output_dir = Path(tempfile.gettempdir()) / "eolis_elevation_change"
    output_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(prefix="elevation_change_", suffix=".png", dir=output_dir, delete=False) as output:
        output.write(image)
        path = Path(output.name).resolve()
    return json.dumps({"image": {"name": path.name, "path": str(path), "mime_type": "image/png", "bytes": len(image)}})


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
