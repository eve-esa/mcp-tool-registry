import io

import httpx
import numpy as np
from matplotlib.colors import SymLogNorm
from matplotlib.figure import Figure
from matplotlib.lines import Line2D
from matplotlib.patches import Patch
from polygon_exposure import buffered_perimeter, estimate
from rasterio.io import MemoryFile
from rasterio.plot import plotting_extent
from shapely.geometry import box, mapping


async def fetch_raster(bounds, year):
    west, south, east, north = bounds
    # Add a margin around the ring for edge pixels and the map frame.
    margin = max(east - west, north - south) * .04 + .002
    area = box(west - margin, south - margin, east + margin, north + margin)
    async with httpx.AsyncClient(timeout=120) as client:
        response = await client.post("https://api.worldpop.org/v3/raster", json={
            "geojson": mapping(area), "year": year, "resolution": "100m",
        })
        response.raise_for_status()
        return response.content


def make_answer(geom, place, fire_date, year, km, raster_bytes, *, requested_year=None):
    outer = buffered_perimeter(geom, km)
    with MemoryFile(raster_bytes) as mem, mem.open() as src:
        if src.tags().get("YEAR") != str(year):
            raise ValueError("WorldPop raster year differs from the requested year.")
        stats = estimate(geom, mem.name, km)
        grid = np.ma.masked_invalid(src.read(1, masked=True))
        grid = np.ma.masked_less(grid, 0)
        extent = plotting_extent(src)
    primary, secondary = [
        stats[k]["residents_in_valid_cells"] for k in ("inside_perimeter", "outside_ring")
    ]
    def label(value):
        return "unavailable" if value is None else f"{value:,.0f} residents"

    year_label = f"WorldPop {year}"
    if requested_year is not None and requested_year != year:
        difference = abs(year - requested_year)
        unit = "year" if difference == 1 else "years"
        direction = "later" if year > requested_year else "earlier"
        year_label += f" ({difference} {unit} {direction} than requested {requested_year})"

    text = (f"{place} wildfire ({fire_date}), {year_label}. "
            f"Primary exposure inside the mapped perimeter: {label(primary)}. "
            f"Secondary exposure in the surrounding {km:g} km ring: {label(secondary)}. "
            "Figures estimate residential population in cells with assigned values.")
    fig = Figure(figsize=(8, 8), layout="constrained")
    ax = fig.subplots()
    maximum = max(1, float(grid.max())) if grid.count() else 1
    ticks = [0] + [v * 10**k for k in range(max(1, int(np.ceil(np.log10(maximum))) + 1))
                   for v in (1, 5) if v * 10**k < maximum]
    ceiling = next(v * 10**k for k in range(12) for v in (1, 2.5, 5, 10) if v * 10**k >= maximum)
    if ceiling >= 25 and 25 not in ticks:
        ticks.append(25)
    ticks = sorted(set(ticks + [ceiling]))
    import matplotlib as mpl
    cmap = mpl.colormaps["Blues"].copy()
    cmap.set_bad("#e6e3dd")
    im = ax.imshow(grid, extent=extent, interpolation="nearest", cmap=cmap,
                   norm=SymLogNorm(linthresh=1, vmin=0, vmax=ceiling))
    for geom_to_plot, color, style in [(geom, "#b74913", "-"), (outer, "#40536a", "--")]:
        for poly in getattr(geom_to_plot, "geoms", [geom_to_plot]):
            for boundary in [poly.exterior, *poly.interiors]:
                ax.plot(*boundary.xy, color=color, linestyle=style, linewidth=1)
    ax.set_aspect(1 / np.cos(np.radians(geom.centroid.y)))
    ax.set_axis_off()
    ax.set_title(f"{place} wildfire | Residential exposure\nMapped perimeter dated {fire_date}")
    ax.legend(handles=[Line2D([], [], color="#b74913", label="Fire perimeter"),
                       Line2D([], [], color="#40536a", ls="--", label=f"{km:g} km limit"),
                       Patch(color="#e6e3dd", label="No population value assigned")],
              loc="upper center", bbox_to_anchor=(.5, 0), ncol=3, fontsize=8, frameon=False)
    bar = fig.colorbar(im, ax=ax, orientation="horizontal", shrink=.8, pad=.09, aspect=45)
    bar.set_ticks(ticks, labels=[f"{v:g}" for v in ticks])
    bar.minorticks_off()
    bar.set_label(f"Estimated residents per 100 m cell | {year_label}\n"
                  f"Primary: {label(primary)}   •   Secondary: {label(secondary)}")
    output = io.BytesIO()
    fig.savefig(output, format="png", dpi=145)
    return text, output.getvalue()
