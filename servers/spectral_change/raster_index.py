"""Compute a spectral index from a Sentinel-2 GeoTIFF that was fetched elsewhere.

No network, no Copernicus. The raster comes from the CDSE server
(``fetch_sentinel2`` with ``output_format="geotiff"``): one FLOAT32 band per
requested Sentinel-2 band, optionally followed by the L2A SCL cloud layer.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import numpy as np
import spyndex
import tifffile
from asi_formula import S2_BAD_SCL, S2_L2A_BANDS, S2_LAMBDA

# Sentinel Hub band name -> ASI band code, e.g. "B08" -> "N", "B8A" -> "N2".
S2_TO_ASI = {name: code for code, (name, _wl, _res) in S2_L2A_BANDS.items()}

_CONSTANTS = {name: c.default for name, c in spyndex.constants.items()}
_CONSTANTS.update(S2_LAMBDA)

# GeoTIFF georeferencing tags, copied so the output stays on the same grid.
_GEO_TAGS = (33550, 33922, 34264, 34735, 34736, 34737)


class RasterIndexError(ValueError):
    """A problem with the inputs that the user can fix; the message says how."""


def read_raster(path: str | Path) -> tuple[np.ndarray, list[tuple]]:
    """Return (array shaped (height, width, bands), geo extratags)."""
    path = Path(path).expanduser()
    if not path.is_file():
        raise RasterIndexError(f"File not found: {path}")
    try:
        with tifffile.TiffFile(path) as tif:
            arr = tif.pages[0].asarray()
            extratags = [
                (t.code, t.dtype, t.count, t.value, True)
                for t in tif.pages[0].tags.values()
                if t.code in _GEO_TAGS
            ]
    except Exception as exc:  # unreadable or not a TIFF
        raise RasterIndexError(f"Could not read {path} as a GeoTIFF: {exc}") from exc
    arr = np.asarray(arr, dtype=np.float32)
    if arr.ndim == 2:
        arr = arr[..., None]
    elif arr.ndim == 3 and arr.shape[0] < arr.shape[-1] and arr.shape[0] <= 20:
        arr = np.moveaxis(arr, 0, -1)  # (bands, h, w) -> (h, w, bands)
    return arr, extratags


def compute_index(
    arr: np.ndarray,
    index: str,
    bands: list[str],
    has_scl: bool,
) -> tuple[np.ndarray, dict[str, Any]]:
    """Index values (NaN where invalid) and the index definition used."""
    expected = len(bands) + (1 if has_scl else 0)
    if arr.shape[-1] != expected:
        raise RasterIndexError(
            f"The raster has {arr.shape[-1]} band(s) but bands={bands} "
            f"{'plus SCL ' if has_scl else ''}means {expected}. "
            "List the bands in the same order they were fetched, and set "
            "has_scl=true only if the last band is the SCL layer."
        )
    unknown = [b for b in bands if b not in S2_TO_ASI]
    if unknown:
        raise RasterIndexError(
            f"Unknown Sentinel-2 band(s) {unknown}. Use names like B02, B04, B08, B8A, B11, B12."
        )

    key = {n.lower(): n for n in spyndex.indices}.get(index.strip().lower())
    if key is None:
        raise RasterIndexError(
            f"'{index}' is not an Awesome Spectral Indices name. "
            "Use search_spectral_indices to find one."
        )
    idx = spyndex.indices[key]

    params: dict[str, Any] = {}
    missing = []
    for code in idx.bands:
        if code in _CONSTANTS and code not in S2_L2A_BANDS:
            params[code] = _CONSTANTS[code]
        elif code in S2_L2A_BANDS:
            sh_name = S2_L2A_BANDS[code][0]
            if sh_name in bands:
                params[code] = arr[..., bands.index(sh_name)]
            else:
                missing.append(sh_name)
        else:
            missing.append(code)
    if missing:
        raise RasterIndexError(
            f"{idx.short_name} needs band(s) {sorted(set(missing))} that are not in this raster. "
            "Fetch those bands too, or choose another index."
        )

    with np.errstate(divide="ignore", invalid="ignore"):
        values = np.asarray(spyndex.computeIndex(idx.short_name, params), dtype=np.float32)

    valid = np.isfinite(values)
    if has_scl:
        scl = arr[..., -1]
        valid &= ~np.isin(np.rint(scl), S2_BAD_SCL)
    # Reflectance is 0 where there is no data.
    for code in idx.bands:
        if code in S2_L2A_BANDS and S2_L2A_BANDS[code][0] in bands:
            valid &= arr[..., bands.index(S2_L2A_BANDS[code][0])] > 0
    values = np.where(valid, values, np.nan).astype(np.float32)
    return values, {
        "short_name": idx.short_name,
        "long_name": idx.long_name,
        "formula": idx.formula,
        "domain": idx.application_domain,
        "reference": idx.reference,
    }


def raster_bbox(extratags: list[tuple], shape: tuple[int, int]) -> tuple[float, float, float, float]:
    """(west, south, east, north) in degrees from the GeoTIFF tags (CRS84, as CDSE writes it)."""
    tags = {t[0]: t[3] for t in extratags}
    if 33550 not in tags or 33922 not in tags:
        raise RasterIndexError("The raster has no georeferencing, so areas in hectares cannot be computed.")
    dx, dy = float(tags[33550][0]), float(tags[33550][1])
    x0, y0 = float(tags[33922][3]), float(tags[33922][4])
    height, width = shape
    west, north = x0, y0
    east, south = x0 + dx * width, y0 - dy * height
    if not (-180 <= west <= 180 and -180 <= east <= 180 and -90 <= south <= 90 and -90 <= north <= 90):
        raise RasterIndexError("The raster is not in lon/lat degrees (CRS84); fetch it with the CDSE server.")
    return west, south, east, north


def _same_grid(tags_a: list[tuple], tags_b: list[tuple], shape_a: tuple, shape_b: tuple) -> bool:
    if shape_a != shape_b:
        return False
    a = {t[0]: t[3] for t in tags_a}
    b = {t[0]: t[3] for t in tags_b}
    for code in (33550, 33922):
        if code not in a or code not in b:
            return False
        if not np.allclose(np.asarray(a[code], float), np.asarray(b[code], float), rtol=0, atol=1e-7):
            return False
    return True


def largest_blobs(
    mask: np.ndarray,
    bbox: tuple[float, float, float, float],
    pixel_ha: float,
    top: int = 3,
    min_ha: float = 1.0,
) -> list[dict[str, Any]]:
    """The biggest connected patches of a boolean change mask, biggest first.

    Each patch has its size in hectares, its share of all changed area, its centre
    and its bounding box ("west,south,east,north"), so a caller can quote real
    numbers instead of estimating them from a map. Pixels touching only at a
    corner are not connected (4-connectivity).
    """
    from scipy import ndimage

    labels, n = ndimage.label(mask)
    if n == 0:
        return []
    sizes = np.bincount(labels.ravel())[1:]  # pixels per label (label 1 -> index 0)
    total_px = int(sizes.sum())
    west, south, east, north = bbox
    h, w = mask.shape
    dx, dy = (east - west) / w, (north - south) / h
    slices = ndimage.find_objects(labels)
    out = []
    for i in np.argsort(sizes)[::-1][:top]:
        ha = float(sizes[i] * pixel_ha)
        if ha < min_ha:
            break
        rows, cols = slices[i]
        cy, cx = ndimage.center_of_mass(labels == i + 1)
        out.append({
            "ha": round(ha, 1),
            "share_of_changed_pct": round(100.0 * sizes[i] / total_px, 1),
            "center_lon": round(west + (cx + 0.5) * dx, 5),
            "center_lat": round(north - (cy + 0.5) * dy, 5),
            "bbox": f"{west + cols.start * dx:.5f},{north - rows.stop * dy:.5f},"
                    f"{west + cols.stop * dx:.5f},{north - rows.start * dy:.5f}",
        })
    return out


def change_between(
    before_path: str,
    after_path: str,
    index: str,
    bands: list[str],
    has_scl: bool,
    threshold: float,
) -> dict[str, Any]:
    """Index of two rasters on the same grid, their delta statistics and the changed extents."""
    from asi_formula import bbox_area_ha, change_extent, summarize_change

    arr_b, tags_b = read_raster(before_path)
    arr_a, tags_a = read_raster(after_path)
    shape_b, shape_a = arr_b.shape[:2], arr_a.shape[:2]
    if not _same_grid(tags_b, tags_a, shape_b, shape_a):
        raise RasterIndexError(
            "The two rasters are not on the same grid (different size or place). "
            "Fetch both with the same bbox, width and height."
        )
    before, info = compute_index(arr_b, index, bands, has_scl)
    after, _ = compute_index(arr_a, index, bands, has_scl)

    box = raster_bbox(tags_b, shape_b)
    pixel_ha = bbox_area_ha(list(box)) / (shape_b[0] * shape_b[1])
    ones_b = np.isfinite(before).astype(np.float32)
    ones_a = np.isfinite(after).astype(np.float32)
    stats = summarize_change(before, after, ones_b, ones_a, pixel_ha, threshold)
    # One image per period: scene counts are not meaningful here.
    stats.pop("scenes_per_pixel_before", None)
    stats.pop("scenes_per_pixel_after", None)
    if not stats.get("empty"):
        with np.errstate(invalid="ignore"):
            delta = after.astype(np.float64) - before.astype(np.float64)
            stats["increase_extent"] = change_extent(delta > threshold, box)
            stats["decrease_extent"] = change_extent(delta < -threshold, box)
            stats["largest_decrease_patches"] = largest_blobs(delta < -threshold, box, pixel_ha)
            stats["largest_increase_patches"] = largest_blobs(delta > threshold, box, pixel_ha)
    return {
        "before": before, "after": after, "info": info, "stats": stats,
        "bbox": box, "pixel_ha": pixel_ha, "geo_tags": tags_b,
    }


def summarize(values: np.ndarray) -> dict[str, Any]:
    """Compact statistics over the valid pixels."""
    ok = values[np.isfinite(values)]
    total = int(values.size)
    out: dict[str, Any] = {
        "pixels": total,
        "valid_pixels": int(ok.size),
        "valid_fraction": round(ok.size / total, 4) if total else 0.0,
    }
    if ok.size:
        p10, p50, p90 = np.percentile(ok, [10, 50, 90])
        out.update(
            mean=round(float(ok.mean()), 4),
            median=round(float(p50), 4),
            p10=round(float(p10), 4),
            p90=round(float(p90), 4),
            min=round(float(ok.min()), 4),
            max=round(float(ok.max()), 4),
        )
    return out


def write_index_tiff(values: np.ndarray, extratags: list[tuple], path: Path) -> None:
    """Write the index as a one-band FLOAT32 GeoTIFF on the input's grid."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tifffile.imwrite(path, values, extratags=extratags)
