"""Offline test for the chart renderer (no network, no LLM).

Renders the drought chart (every McKee class) and the anomaly chart, and
checks that each is a valid PNG of the expected size and a few tens of KB.

Run from this directory: python -m pytest test_charts.py -q
"""

import struct

import charts


def test_drought_chart_png_is_small_valid_png():
    spei = [
        {"month": f"2025-{m:02d}", "index": i, "class": c}
        for m, (i, c) in enumerate(
            [(0.2, "near normal"), (-1.2, "moderately dry"), (-1.7, "severely dry"), (-2.3, "extremely dry"),
             (1.1, "moderately wet"), (2.1, "extremely wet")],
            start=1,
        )
    ]
    spi = [{**e, "index": e["index"] * 0.8} for e in spei]
    png = charts.drought_chart_png(spei, spi, 3, "Drought at test", "footer")
    assert png.startswith(b"\x89PNG\r\n\x1a\n")  # PNG signature
    width, height = struct.unpack(">II", png[16:24])  # IHDR width/height (big-endian)
    assert (width, height) == (800, 360)
    assert len(png) < 40_000  # palette compression keeps each attached chart small


def test_anomaly_chart_png_is_small_valid_png():
    temps = {year: (year % 7 - 3) * 0.4 for year in range(1991, 2021)} | {2026: 2.1}
    rain = {year: (year % 5 - 2) * 9.0 for year in range(1991, 2021)} | {2026: -25.0}
    panels = [
        {"label": "Mean temperature\nanomaly (°C)", "anomalies": temps, "above": "#d6604d", "below": "#4393c3"},
        {"label": "Precipitation\nanomaly (mm)", "anomalies": rain, "above": "#1b7837", "below": "#8c510a"},
    ]
    png = charts.anomaly_chart_png(panels, 2026, "Anomaly at test", "footer")
    assert png.startswith(b"\x89PNG\r\n\x1a\n")
    width, height = struct.unpack(">II", png[16:24])
    assert (width, height) == (800, 480)
    assert len(png) < 50_000
