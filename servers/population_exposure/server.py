"""MCP tools for population exposure near mapped fire perimeters."""
import argparse
import asyncio
import json
import os
import tempfile
from datetime import date
from pathlib import Path

from fastmcp import FastMCP
from polygon_exposure import buffered_perimeter
from population_heatmap import fetch_raster, make_answer
from shapely.geometry import shape

mcp = FastMCP("Population Exposure")


@mcp.tool()
async def burned_area_population_exposure(
    perimeter: dict, place: str, fire_date: date, year: int, buffer_km: float = 5.0,
    use_nearest_year: bool = False,
) -> str:
    """Estimate primary and secondary residential exposure and return text and a PNG.

    Supply a selected WGS84 GeoJSON Polygon, MultiPolygon or polygon Feature from
    EFFIS or another source. Coordinates are longitude, latitude. Provide the
    place name, ISO fire date, WorldPop year (2015–2030), and outside ring width
    in kilometres (default 5, maximum 50). Counts represent modelled residents.
    Set use_nearest_year=true to allow the nearest supported population year.
    """
    if not place.strip() or not 0 < buffer_km <= 50:
        raise ValueError("Provide a place and a positive buffer up to 50 km.")
    raster_year = min(2030, max(2015, year))
    if raster_year != year and not use_nearest_year:
        raise ValueError(f"WorldPop covers 2015 through 2030. Set use_nearest_year=true "
                         f"to use {raster_year} for the requested population year {year}.")
    geometry = perimeter.get("geometry") if perimeter.get("type") == "Feature" else perimeter
    if not geometry or geometry.get("type") not in {"Polygon", "MultiPolygon"}:
        raise ValueError("Select one Polygon or MultiPolygon fire perimeter.")
    geom = shape(geometry)
    bounds = buffered_perimeter(geom, buffer_km).bounds
    raster = await fetch_raster(bounds, raster_year)
    text, png = await asyncio.to_thread(make_answer, geom, place, fire_date, raster_year, buffer_km, raster, requested_year=year)
    directory = Path(os.getenv("POPULATION_EXPOSURE_SAVE_DIR") or
                     Path(tempfile.gettempdir()) / "population_exposure").resolve()
    directory.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=directory, prefix=f"exposure_{fire_date}_",
                                     suffix=".png", delete=False) as output:
        output.write(png)
    path = Path(output.name)
    return json.dumps({"summary": text, "map": {"name": path.name, "path": str(path),
                                              "mime_type": "image/png", "bytes": len(png)}})


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--transport", choices=["stdio", "http"], default="http")
    args = parser.parse_args()
    if args.transport == "stdio":
        mcp.run(transport="stdio")
    else:
        mcp.run(transport="streamable-http", host="0.0.0.0", port=8000, path="/mcp", stateless_http=True)
