"""Helpers shared by the data-source modules."""

from __future__ import annotations

import math

import httpx


def short_error(exc: BaseException) -> str:
    """The reason in a few words: httpx puts the whole request address into its message."""
    if isinstance(exc, httpx.HTTPStatusError):
        return f"HTTP {exc.response.status_code}"
    if isinstance(exc, (TimeoutError, httpx.TimeoutException)):
        return "no answer in time"
    return (str(exc).splitlines() or [""])[0][:120] or type(exc).__name__


def haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 6371.0 * 2 * math.asin(math.sqrt(a))
