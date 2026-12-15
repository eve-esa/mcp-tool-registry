"""
HTTP layer for the Open-Meteo MCP server.

server.py holds the MCP tools. This module holds everything they share:

    ENDPOINTS      the nine Open-Meteo hosts, each overridable with an OPEN_METEO_*_API_URL variable
                   (for a self-hosted Open-Meteo or the paid customer API)
    get_json       GET with a per-endpoint cache, a response size limit and readable errors
    render         compact JSON that stays under 25,000 characters, or a tool error when it cannot

Nothing runs at import time: the HTTP client is created on the first request.
"""

from __future__ import annotations

import json
import os
import time
from collections import OrderedDict
from typing import Any
from urllib.parse import urlencode

import httpx
from fastmcp.exceptions import ToolError

# service -> (environment variable that overrides the host, default host)
ENDPOINTS: dict[str, tuple[str, str]] = {
    "forecast": ("OPEN_METEO_API_URL", "https://api.open-meteo.com"),
    "air_quality": ("OPEN_METEO_AIR_QUALITY_API_URL", "https://air-quality-api.open-meteo.com"),
    "marine": ("OPEN_METEO_MARINE_API_URL", "https://marine-api.open-meteo.com"),
    "archive": ("OPEN_METEO_ARCHIVE_API_URL", "https://archive-api.open-meteo.com"),
    "seasonal": ("OPEN_METEO_SEASONAL_API_URL", "https://seasonal-api.open-meteo.com"),
    "ensemble": ("OPEN_METEO_ENSEMBLE_API_URL", "https://ensemble-api.open-meteo.com"),
    "geocoding": ("OPEN_METEO_GEOCODING_API_URL", "https://geocoding-api.open-meteo.com"),
    "flood": ("OPEN_METEO_FLOOD_API_URL", "https://flood-api.open-meteo.com"),
    "climate": ("OPEN_METEO_CLIMATE_API_URL", "https://climate-api.open-meteo.com"),
}

REQUEST_TIMEOUT_S = 30
MAX_RESPONSE_BYTES = 5_000_000
MAX_LONG_RESPONSE_BYTES = 10_000_000  # archive and climate answer with decades of data
LONG_RESPONSES = {"archive", "climate"}

# How long an answer stays valid. Forecasts are re-run every few hours, history never changes.
TTL_S = {
    "forecast": 15 * 60,
    "ensemble": 15 * 60,
    "air_quality": 30 * 60,
    "marine": 30 * 60,
    "flood": 60 * 60,
    "seasonal": 6 * 60 * 60,
    "archive": 24 * 60 * 60,
    "archive_recent": 60
    * 60,  # the archive fills its latest days late, so a range that ends this close to today is short-lived
    "climate": 24 * 60 * 60,
    "geocoding": 7 * 24 * 60 * 60,
    "elevation": 30 * 24 * 60 * 60,
}
ARCHIVE_RECENT_DAYS = 5

DEFAULT_CACHE_BYTES = 20_000_000
CHARACTER_LIMIT = 25_000  # a longer answer is shortened and marked truncated: true
SERIES_KEYS = ("hourly", "daily", "minutely_15", "weekly", "monthly")  # parallel time-series arrays

_cache: OrderedDict[str, tuple[float, str]] = OrderedDict()  # key -> (expires at, response text)
_cache_bytes = 0
_http: httpx.AsyncClient | None = None


def _client() -> httpx.AsyncClient:
    global _http
    if _http is None:
        _http = httpx.AsyncClient(
            timeout=REQUEST_TIMEOUT_S,
            headers={"Accept": "application/json", "User-Agent": "EVE-Open-Meteo-MCP"},
        )
    return _http


def _cache_limit() -> int:
    """OPEN_METEO_CACHE_MAX_BYTES: 0 turns the cache off. A blank or invalid value means the default."""
    raw = os.getenv("OPEN_METEO_CACHE_MAX_BYTES", "").strip()
    try:
        limit = int(raw) if raw else DEFAULT_CACHE_BYTES
    except ValueError:
        return DEFAULT_CACHE_BYTES
    return limit if limit >= 0 else DEFAULT_CACHE_BYTES


def _cache_get(key: str) -> str | None:
    entry = _cache.get(key)
    if entry is None:
        return None
    expires, text = entry
    if expires < time.monotonic():
        _cache_drop(key)
        return None
    _cache.move_to_end(key)
    return text


def _cache_drop(key: str) -> None:
    global _cache_bytes
    entry = _cache.pop(key, None)
    if entry is not None:
        _cache_bytes -= len(entry[1])


def _cache_put(key: str, text: str, ttl_s: float) -> None:
    global _cache_bytes
    limit = _cache_limit()
    if limit == 0 or len(text) > limit:
        return
    _cache_drop(key)
    _cache[key] = (time.monotonic() + ttl_s, text)
    _cache_bytes += len(text)
    while _cache_bytes > limit:  # least recently used first
        _cache_drop(next(iter(_cache)))


def archive_ttl(end_date: str) -> int:
    """Archive answers for a range that ends within ARCHIVE_RECENT_DAYS of today are cached for 1 hour, not 24."""
    cutoff = time.time() - ARCHIVE_RECENT_DAYS * 86400
    try:
        end = time.mktime(time.strptime(end_date, "%Y-%m-%d"))
    except ValueError:
        return TTL_S["archive_recent"]
    return TTL_S["archive_recent"] if end >= cutoff else TTL_S["archive"]


def query_params(params: dict[str, Any]) -> dict[str, str]:
    """Drop empty values and write the rest the way Open-Meteo reads them: lists comma-joined, booleans true/false."""
    query: dict[str, str] = {}
    for key, value in params.items():
        if value is None:
            continue
        if isinstance(value, bool):
            query[key] = "true" if value else "false"
        elif isinstance(value, (list, tuple)):
            if value:
                query[key] = ",".join(str(item) for item in value)
        else:
            query[key] = str(value)
    return query


def _api_error(status: int, text: str) -> str:
    reason = ""
    try:
        body = json.loads(text)
        if isinstance(body, dict):
            reason = str(body.get("reason") or body.get("error") or "")
    except ValueError:
        reason = text[:200]
    if status == 429:
        return "Open-Meteo rate limit reached. Wait and retry; the free API allows 600 calls a minute, 5,000 an hour, 10,000 a day per IP."
    if status in (400, 422):
        return f"Invalid request parameters: {reason or 'rejected by Open-Meteo'}"
    if status >= 500:
        return f"Open-Meteo server error ({status}): {reason or 'no detail'}"
    return f"Open-Meteo answered HTTP {status}: {reason or 'no detail'}"


async def _download(url: str, query: dict[str, str], max_bytes: int) -> str:
    body = bytearray()
    try:
        async with _client().stream("GET", url, params=query) as response:
            async for chunk in response.aiter_bytes():
                body += chunk
                if len(body) > max_bytes:
                    raise ToolError(
                        "Response too large to process. Narrow the request: shorten start_date/end_date "
                        "or ask for fewer variables."
                    )
            status = response.status_code
    except httpx.TimeoutException as exc:
        raise ToolError(
            f"Open-Meteo did not answer within {REQUEST_TIMEOUT_S} s. Retry, or narrow the request."
        ) from exc
    except httpx.HTTPError as exc:
        raise ToolError(f"Could not reach Open-Meteo: {exc!r}") from exc
    text = body.decode("utf-8", errors="replace")
    if status >= 400:
        raise ToolError(_api_error(status, text))
    return text


async def get_json(service: str, path: str, params: dict[str, Any], ttl_s: float) -> Any:
    """GET one Open-Meteo endpoint and return the parsed JSON. Identical requests are served from memory for ttl_s."""
    env_var, default_host = ENDPOINTS[service]
    host = (os.getenv(env_var) or default_host).rstrip("/")
    query = query_params(params)
    key = f"{host}{path}?{urlencode(sorted(query.items()))}"
    text = _cache_get(key)
    if text is None:
        limit = MAX_LONG_RESPONSE_BYTES if service in LONG_RESPONSES else MAX_RESPONSE_BYTES
        text = await _download(host + path, query, limit)
        _cache_put(key, text, ttl_s)
    try:
        data = json.loads(text)
    except ValueError as exc:
        raise ToolError("Open-Meteo returned something that is not JSON.") from exc
    if isinstance(data, dict) and data.get("error") is True:  # Open-Meteo can also report a problem with HTTP 200
        raise ToolError(f"Invalid request parameters: {data.get('reason', 'rejected by Open-Meteo')}")
    return data


def _compact(value: Any) -> str:
    return json.dumps(value, separators=(",", ":"), ensure_ascii=False)


def _shorten(container: dict[str, Any], ratio: float) -> None:
    for field, value in container.items():
        if isinstance(value, list):
            container[field] = value[: max(1, int(len(value) * ratio))]


def render(data: Any) -> str:
    """Compact JSON of a result. One over CHARACTER_LIMIT is shortened and gets truncated: true and a message.

    Every array under hourly / daily / minutely_15 / weekly / monthly is cut by the same ratio, so the series stay
    aligned with each other and with `time`. A geocoding result list is cut the same way.
    """
    text = _compact(data)
    if len(text) <= CHARACTER_LIMIT or not isinstance(data, dict):
        return text
    series = [key for key in SERIES_KEYS if isinstance(data.get(key), dict)]
    has_results = isinstance(data.get("results"), list)
    if not series and not has_results:
        return text  # no shape we know how to cut; better whole than guessed
    original = len(text)
    out = json.loads(text)
    notice = {
        "truncated": True,
        "truncation_message": (
            f"Response truncated from {original} characters to stay within {CHARACTER_LIMIT:,}. "
            "Narrow the request (start_date/end_date, forecast_days, past_days or fewer variables) to get all of it."
        ),
    }
    candidate = _compact({**out, **notice})
    for _ in range(8):
        if len(candidate) <= CHARACTER_LIMIT:
            break
        ratio = CHARACTER_LIMIT / len(candidate)
        for key in series:
            _shorten(out[key], ratio)
        if has_results:
            out["results"] = out["results"][: max(1, int(len(out["results"]) * ratio))]
        candidate = _compact({**out, **notice})
    if len(candidate) > CHARACTER_LIMIT:  # every series is down to one value and the names alone are too long
        raise ToolError(
            f"The response is {original:,} characters, and still over {CHARACTER_LIMIT:,} with a single value per "
            "series, so it cannot be shortened to fit. Ask for fewer variables, models or members (for an ensemble, "
            "a model ending in _ensemble_mean returns the mean only)."
        )
    return candidate
