"""
Chart rendering for the Climate Risk MCP server (matplotlib, headless).

Responsibility: turn the monthly SPEI/SPI lists from ``climate.index_series``
into a compact PNG for the ``drought_history`` tool, and the yearly windows
from ``climate.yearly_windows`` into one for ``climate_anomaly``.

How it fits:
    server.py     computes the inputs, builds title/footer, calls this module
                  in a worker thread and writes the bytes to a PNG file.
    climate.py    produces the inputs (monthly indices, yearly windows).
    era5_store.py is not involved.

Kept apart from the statistics so the numbers can be tested without a
plotting backend, and the charts without network access.
"""

from __future__ import annotations

import io
from datetime import date

import matplotlib
from PIL import Image as PILImage  # Pillow ships with matplotlib

# "Agg" renders to memory only: the server has no display.
matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402 - the backend must be chosen first
from matplotlib.patches import Patch  # noqa: E402

# McKee class -> bar colour, dry (brown/orange) to wet (green), after the usual
# drought-monitor palette. Keys must match the labels in climate._CLASSES.
CLASS_COLOURS = {
    "extremely dry": "#7f2704",
    "severely dry": "#d94801",
    "moderately dry": "#fd8d3c",
    "near normal": "#bdbdbd",
    "moderately wet": "#74c476",
    "very wet": "#31a354",
    "extremely wet": "#006d2c",
}


def drought_chart_png(
    spei: list[dict],
    spi: list[dict],
    scale: int,
    title: str,
    footer: str,
) -> bytes:
    """Render monthly SPEI as bars coloured by McKee class, with SPI as a line.

    SPEI gets the bars because it is the more complete drought signal (it
    includes evaporative demand); SPI is overlaid so a reader can tell
    rain-driven drought from heat-driven drying.

    Args:
        spei: Chronological ``{"month", "index", "class"}`` dicts; one bar each.
        spi: Same shape; matched to the bars by month (gaps become breaks).
        scale: Accumulation window in months, used in labels.
        title: Chart title (drawn left-aligned).
        footer: Small attribution line at the bottom (data source, baseline).

    Returns:
        PNG bytes, 800x360 px, palette-compressed by ``_compact_png``.
    """
    fig, ax = plt.subplots(figsize=(8, 3.6), dpi=100)
    months = [e["month"] for e in spei]
    x = range(len(months))
    ax.bar(x, [e["index"] for e in spei], color=[CLASS_COLOURS[e["class"]] for e in spei], width=0.85, zorder=2)
    spi_by_month = {e["month"]: e["index"] for e in spi}
    ax.plot(x, [spi_by_month.get(m) for m in months], color="#08306b", linewidth=1.4, label=f"SPI-{scale}", zorder=3)

    # Moderately / severely / extremely dry thresholds.
    for level, style in ((-1.0, ":"), (-1.5, "--"), (-2.0, "-")):
        ax.axhline(level, color="#7f2704", linestyle=style, linewidth=0.8, zorder=1)
    ax.axhline(0, color="#525252", linewidth=0.8, zorder=1)
    ax.set_ylim(-2.6, 2.6)  # the empirical index is bounded to about ±2.3
    ax.set_ylabel(f"SPEI-{scale}")
    step = max(1, len(months) // 12)  # at most ~12 x-axis labels
    ax.set_xticks(list(x)[::step], months[::step], rotation=45, ha="right", fontsize=8)
    ax.grid(axis="y", linewidth=0.3, zorder=0)
    ax.set_title(title, fontsize=10, loc="left")

    # Legend lists only the classes present, in dry-to-wet order, plus the SPI line.
    used = [c for c in CLASS_COLOURS if any(e["class"] == c for e in spei)]
    handles = [Patch(color=CLASS_COLOURS[c], label=c) for c in used]
    handles.append(ax.get_lines()[0])
    ax.legend(handles=handles, fontsize=7, ncol=min(4, len(handles)), loc="upper left", frameon=False)
    fig.text(0.01, 0.01, footer, fontsize=6.5, color="#525252")
    fig.tight_layout(rect=(0, 0.04, 1, 1))  # leave the bottom 4 % for the footer

    rendered = io.BytesIO()
    fig.savefig(rendered, format="png")
    plt.close(fig)  # pyplot keeps figures alive otherwise; a long-running server would leak memory
    return _compact_png(rendered.getvalue())


def window_label(start: date, end: date) -> str:
    """Name the calendar window a bar stands for, without a leading zero on the day.

    Same month collapses to the days ("1–31 Oct"). A window that crosses into
    another year keeps both years, so December–January is not read as one year.
    """
    if start.year == end.year and start.month == end.month:
        return f"{start.day}–{end.day} {start.strftime('%b')}"
    if start.year == end.year:
        return f"{start.day} {start.strftime('%b')}–{end.day} {end.strftime('%b')}"
    return f"{start.day} {start.strftime('%b')} {start.year}–{end.day} {end.strftime('%b')} {end.year}"


def anomaly_chart_png(panels: list[dict], highlight_year: int, title: str, footer: str) -> bytes:
    """Render one bar per year for the same calendar window, one panel per variable.

    The layout follows NOAA's Climate at a Glance and the C3S anomaly time
    series: each bar is that year's anomaly from the baseline mean, so the
    requested period (outlined in black) can be read as a rank among them.

    Args:
        panels: Top to bottom, each ``{"label", "anomalies", "above", "below"}``:
            y-axis label, ``{year: anomaly}`` including ``highlight_year``, and
            the bar colours for positive and negative anomalies.
        highlight_year: Year of the requested period; its bar is outlined.
        title: Chart title (drawn left-aligned on the top panel).
        footer: Small attribution line at the bottom (data source, baseline).

    Returns:
        PNG bytes, 800x480 px, palette-compressed by ``_compact_png``.
    """
    # squeeze=False keeps a 2-D array even for one panel. A bare Axes is not iterable.
    fig, axes = plt.subplots(len(panels), 1, figsize=(8, 4.8), dpi=100, sharex=True, squeeze=False)
    try:
        flat = axes.ravel()
        for ax, panel in zip(flat, panels, strict=True):
            years = sorted(panel["anomalies"])
            if highlight_year not in panel["anomalies"]:
                raise ValueError(f"no bar for {highlight_year}")
            values = [panel["anomalies"][y] for y in years]
            colours = [panel["above"] if v >= 0 else panel["below"] for v in values]
            bars = ax.bar(years, values, color=colours, width=0.8, zorder=2)
            current = bars[years.index(highlight_year)]
            current.set_edgecolor("black")
            current.set_linewidth(1.6)
            ax.annotate(
                f"{highlight_year}: {panel['anomalies'][highlight_year]:+.1f}",
                (highlight_year, panel["anomalies"][highlight_year]),
                xytext=(0, 4 if panel["anomalies"][highlight_year] >= 0 else -10),
                textcoords="offset points", ha="center", fontsize=7.5, fontweight="bold",
            )
            ax.axhline(0, color="#525252", linewidth=0.8, zorder=1)
            ax.set_ylabel(panel["label"], fontsize=8)
            ax.grid(axis="y", linewidth=0.3, zorder=0)
            ax.margins(y=0.15)  # room for the label above or below the highlighted bar
        flat[0].set_title(title, fontsize=10, loc="left")
        flat[-1].tick_params(axis="x", labelsize=8)
        fig.text(0.01, 0.01, footer, fontsize=6.5, color="#525252")
        fig.tight_layout(rect=(0, 0.04, 1, 1))

        rendered = io.BytesIO()
        fig.savefig(rendered, format="png")
        png = rendered.getvalue()
    finally:
        plt.close(fig)
    return _compact_png(png)


def _compact_png(png: bytes, colours: int = 64) -> bytes:
    """Re-encode a PNG as an optimized palette (indexed-colour) PNG.

    Why: matplotlib writes full RGBA, but a chart has only a handful of flat
    colours plus anti-aliasing. Quantising to a 64-colour palette is visually
    lossless for such images and shrinks the file several-fold, so each chart
    the launcher attaches stays a few tens of KB.

    Args:
        png: PNG bytes as produced by matplotlib.
        colours: Palette size; 64 keeps anti-aliased text edges smooth.
    """
    image = PILImage.open(io.BytesIO(png)).convert("RGB").quantize(colors=colours)
    out = io.BytesIO()
    image.save(out, format="PNG", optimize=True)
    return out.getvalue()
