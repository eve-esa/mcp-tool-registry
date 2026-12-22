"""Estimate residents from an EFFIS GeoJSON feature and a local WorldPop count raster."""


import numpy as np
import rasterio
import shapely
from pyproj import CRS, Transformer
from rasterio.features import geometry_window
from shapely.geometry import box
from shapely.ops import transform


def buffered_perimeter(perimeter, buffer_km):
    if perimeter.geom_type not in {"Polygon", "MultiPolygon"} or perimeter.is_empty or not perimeter.is_valid:
        raise ValueError("Provide a valid, nonempty WGS84 fire polygon.")
    if not np.isfinite(buffer_km) or buffer_km <= 0:
        raise ValueError("Buffer distance must be positive.")
    center = perimeter.centroid
    metric = CRS.from_proj4(f"+proj=aeqd +lat_0={center.y} +lon_0={center.x} +datum=WGS84 +units=m")
    project = Transformer.from_crs(4326, metric, always_xy=True).transform
    unproject = Transformer.from_crs(metric, 4326, always_xy=True).transform
    return transform(unproject, transform(project, perimeter).buffer(buffer_km * 1000))


def estimate(perimeter, raster_path, buffer_km=5):
    outer = buffered_perimeter(perimeter, buffer_km)
    with rasterio.open(raster_path) as src:
        if src.crs != CRS.from_epsg(4326) or not src.transform.is_rectilinear or src.transform.a <= 0 or src.transform.e >= 0:
            raise ValueError("Expected a north-up WGS84 raster.")
        tags = src.tags()
        if tags.get("UNITS", "people per cell").lower() != "people per cell":
            raise ValueError("Expected population counts per pixel.")
        if not box(*src.bounds).covers(outer):
            raise ValueError("Raster must cover the entire perimeter and surrounding buffer.")
        window = geometry_window(src, [outer])
        grid = src.read(1, window=window, masked=True)
        affine = src.window_transform(window)
    valid = ~np.ma.getmaskarray(grid) & np.isfinite(grid.data) & (grid.data >= 0)
    zones = {}
    for name, geometry in (("inside_perimeter", perimeter), ("outside_ring", outer.difference(perimeter))):
        total = missing = covered = 0.0
        for row in range(grid.shape[0]):
            cols = np.arange(grid.shape[1])
            west, north = affine * (cols, row)
            cells = shapely.box(west, north + affine.e, west + affine.a, north)
            strip = box(west[0], north[0] + affine.e, west[-1] + affine.a, north[0])
            row_geometry = geometry.intersection(strip)
            weights = shapely.area(shapely.intersection(cells, row_geometry)) / abs(affine.a * affine.e)
            total += np.dot(grid.data[row, valid[row]], weights[valid[row]])
            missing += weights[~valid[row]].sum()
            covered += weights[valid[row]].sum()
        zones[name] = {"estimated_residents": round(total, 2) if missing < 1e-8 else None,
                       "residents_in_valid_cells": round(total, 2) if covered > 0 else None,
                       "missing_cell_equivalents": round(missing, 6)}
    return {"population_year": tags.get("YEAR"), "buffer_km": buffer_km, **zones}
