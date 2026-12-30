"""
SerpAPI MCP Server
=================
An MCP server that proxies search requests to Google via SerpAPI.

Tools:
    search Google — search Google and return organic results with titles, URLs, and snippets

Auth:
    Requires X-API-Key header with SerpAPI API key.
"""

from __future__ import annotations

import json
import logging
import os
import sys
from typing import Any

import httpx
from dotenv import load_dotenv
from fastmcp import FastMCP
from fastmcp.server.dependencies import get_http_headers

load_dotenv()

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s — %(message)s",
    stream=sys.stderr,
)
logger = logging.getLogger("serpapi-mcp")

SERPAPI_KEY = os.getenv("SERPAPI_API_KEY", "")
SERPAPI_URL = "https://serpapi.com/search"
SERP_HTTP_TIMEOUT = 60.0


mcp = FastMCP("SerpAPI")


def _get_request_headers() -> dict[str, str]:
    """Return HTTP headers from the current MCP request, or {} on stdio."""
    return get_http_headers(include_all=True)


def _resolve_serpapi_key() -> str:
    """Resolve SerpAPI key: prefer per-request header, fall back to env."""
    headers = _get_request_headers()
    return headers.get("x-api-key", "") or SERPAPI_KEY


@mcp.tool()
async def search_google(
    query: str,
    num: int = 10,
    api_key: str = None,
) -> str:
    """Search Google via SerpAPI and return organic results.

    Returns a JSON string containing a list of results with title, url, and snippet.

    Args:
        query: The search query string.
        num: Maximum number of results to return (default 10).
    """
    if not api_key:
        api_key = _resolve_serpapi_key()

    if not api_key:
        return json.dumps({
            "error": (
                "No API key available. Provide X-API-Key header or "
                "set SERPAPI_API_KEY in server .env file."
            )
        })

    params: dict[str, Any] = {
        "q": query,
        "api_key": api_key,
        "engine": "google",
        "num": min(num, 20),
    }

    try:
        async with httpx.AsyncClient(timeout=SERP_HTTP_TIMEOUT) as client:
            resp = await client.get(SERPAPI_URL, params=params)
            resp.raise_for_status()
    except httpx.HTTPStatusError as e:
        status = e.response.status_code
        logger.warning("SerpAPI returned HTTP %s", status)
        return json.dumps({"error": f"SerpAPI returned HTTP {status}"})
    except httpx.HTTPError as e:
        logger.warning("SerpAPI request failed: %s", type(e).__name__)
        return json.dumps({"error": f"SerpAPI request failed ({type(e).__name__})"})

    results = [
        {
            "title": item.get("title", ""),
            "url": item.get("link", ""),
            "snippet": item.get("snippet", ""),
        }
        for item in resp.json().get("organic_results", [])
        if item.get("link")
    ]

    return json.dumps({"results": results[:num]})


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="SerpAPI MCP Server")
    parser.add_argument(
        "--transport",
        choices=["stdio", "streamable-http"],
        default="streamable-http",
        help="Transport type (default: streamable-http)",
    )
    args = parser.parse_args()

    if args.transport == "stdio":
        mcp.run(transport="stdio")
    else:
        # AgentCore calls the container on 0.0.0.0, port=8000, path /mcp.
        mcp.run(
            transport="streamable-http",
            host="0.0.0.0",
            port=8000,
            path="/mcp",
            stateless_http=True,
        )
