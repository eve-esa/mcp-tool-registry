"""
Output files: each map is written twice to OUTPUT_DIR, as GeoJSON (for GIS) and as a PNG preview (to look at), and
the tool result lists both under "files" with their absolute paths. The launcher (shared/eve_mcp_runtime) attaches
the files a result names; `python server.py` returns the paths only.

    save_outputs   write the GeoJSON and its PNG preview, return the "files" entries
    render_png     draw a FeatureCollection with its simplestyle colours over coastlines (no network)

Coastlines: Natural Earth 1:50m (public domain, https://www.naturalearthdata.com), simplified to 0.05 deg and
stored as plain [lon, lat] lines in data/coastline_50m.json.
"""

import functools
import json
import math
import re
import uuid
from pathlib import Path
from typing import Any

import matplotlib

matplotlib.use("Agg")  # no display in a server

import matplotlib.pyplot as plt  # noqa: E402
import shapely.geometry  # noqa: E402
from matplotlib.collections import LineCollection  # noqa: E402
from matplotlib.colors import to_rgba  # noqa: E402
from matplotlib.patches import Patch  # noqa: E402
from shapely.plotting import plot_polygon  # noqa: E402

from .config import CONF_COLORS, OUTPUT_DIR  # noqa: E402

CONF_LABELS = {"planned": "planned (ESA plan)", "likely_usable": "likely usable (clear)",
               "geometric": "geometric (not confirmed)", "cloudy": "cloudy"}
OUTLINE_ROLES = ("aoi", "region")  # drawn last, as a black outline
COASTLINE_FILE = Path(__file__).with_name("data") / "coastline_50m.json"


@functools.cache
def _coastlines() -> list[list[list[float]]]:
    """Coastline polylines ([[lon, lat], ...] each), read once."""
    return json.loads(COASTLINE_FILE.read_text())


def _stem(filename: str, prefix: str) -> str:
    """
    Unique file stem in OUTPUT_DIR, so concurrent calls never share a file.

    Args:
        filename: optional name from the user; only its base name is kept and unsafe characters become "_",
            so the file cannot land outside OUTPUT_DIR.
        prefix: stem used when `filename` is empty.
    """
    stem = re.sub(r"[^\w.-]", "_", Path(filename).name) if filename else prefix
    stem = re.sub(r"\.(geo)?json$|\.png$", "", stem, flags=re.IGNORECASE).strip("._") or prefix
    return f"{stem}_{uuid.uuid4().hex[:12]}"


def _saved_file(path: Path, mime_type: str) -> dict[str, Any]:
    """File entry the launcher attaches. The path must sit outside the server folder."""
    return {"name": path.name, "path": str(path), "mime_type": mime_type, "bytes": path.stat().st_size}


def render_png(geojson: dict[str, Any], path: Path, title: str) -> None:
    """
    Draw the FeatureCollection as a PNG: footprints filled with their confidence colour, AOI/region outline in
    black on top, lon/lat grid and a legend of the labels present.

    Args:
        geojson: FeatureCollection with simplestyle properties (stroke, fill, fill-opacity, stroke-width).
        path: PNG file to write.
        title: figure title.
    """
    fig, ax = plt.subplots(figsize=(9, 7), dpi=110)
    ax.add_collection(LineCollection(_coastlines(), colors="#6b6b6b", linewidths=0.6, zorder=0))
    outlines, footprints, labels_seen = [], [], set()
    for feat in geojson["features"]:
        props = feat.get("properties") or {}
        geom = shapely.geometry.shape(feat["geometry"])
        if props.get("role") in OUTLINE_ROLES:
            outlines.append(geom)
            continue
        footprints.append(geom)
        colour = props.get("fill") or props.get("stroke") or "#555555"
        # Light fill: overlapping strips stay readable, their edges show each one.
        plot_polygon(geom, ax=ax, add_points=False, facecolor=to_rgba(colour, min(props.get("fill-opacity", 0.2), 0.12)),
                     edgecolor=props.get("stroke", colour), linewidth=1.2)
        if props.get("confidence"):
            labels_seen.add(props["confidence"])
    for geom in outlines:
        plot_polygon(geom, ax=ax, add_points=False, facecolor="none", edgecolor="black", linewidth=2)

    # View: everything drawn plus a small margin (whole world if nothing); aspect corrected for latitude.
    drawn = outlines + footprints
    if drawn:
        west, south, east, north = shapely.geometry.GeometryCollection(drawn).bounds
        pad = max(east - west, north - south) * 0.05 + 0.1
        west, south, east, north = west - pad, south - pad, east + pad, north + pad
    else:
        west, south, east, north = -180, -85, 180, 85
    ax.set_xlim(max(west, -180), min(east, 180))
    ax.set_ylim(max(south, -90), min(north, 90))
    mid_lat = (max(south, -85) + min(north, 85)) / 2
    ax.set_aspect(1 / max(math.cos(math.radians(mid_lat)), 0.2))
    ax.grid(True, linewidth=0.3, alpha=0.5)
    ax.set_xlabel("Longitude (°)")
    ax.set_ylabel("Latitude (°)")
    ax.set_title(title, fontsize=10)

    handles = [Patch(facecolor=to_rgba(CONF_COLORS[label], 0.35), edgecolor=CONF_COLORS[label],
                     label=CONF_LABELS[label]) for label in CONF_COLORS if label in labels_seen]
    if outlines:
        handles.append(Patch(facecolor="none", edgecolor="black", label="area of interest"))
    if handles:
        ax.legend(handles=handles, loc="lower left", fontsize=8, framealpha=0.85)
    fig.tight_layout()
    fig.savefig(path)
    plt.close(fig)


def save_outputs(geojson: dict[str, Any], filename: str, prefix: str, title: str) -> list[dict[str, Any]]:
    """
    Write the FeatureCollection to OUTPUT_DIR as GeoJSON plus a PNG preview; return their "files" entries.

    Args:
        geojson: the FeatureCollection to write.
        filename: optional file name from the user (sanitised, made unique).
        prefix: default file stem, e.g. 'orbitcast_forecast'.
        title: title of the PNG preview.
    """
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    stem = _stem(filename, prefix)
    geojson_path = OUTPUT_DIR / f"{stem}.geojson"
    geojson_path.write_text(json.dumps(geojson))
    png_path = OUTPUT_DIR / f"{stem}.png"
    render_png(geojson, png_path, title)
    return [_saved_file(geojson_path, "application/geo+json"), _saved_file(png_path, "image/png")]
