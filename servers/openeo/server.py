"""
openEO MCP Server (forwarder)
=============================
Forwards every MCP call to the hosted openEO MCP server, so the tools stay
maintained in one place. The caller sends a  CDSE refresh token in
the ``X-OpenEO-Refresh-Token`` header. This server trades it at the CDSE token
endpoint for a access token, caches that in memory until shortly
before it expires, and sends it upstream as ``Authorization: Bearer <token>``.

Tools: whatever the upstream server lists (docs search, process graph
generation, job creation, job status, logs and results).

Usage:
    python server.py                      # streamable HTTP on :8000/mcp
    python server.py --transport stdio    # stdio

Environment:
    OPENEO_MCP_URL — upstream MCP endpoint (default https://mcp.openeo.vito.be/mcp)
    OPENEO_REFRESH_TOKEN — refresh token used when no header is sent (stdio, shared account)
    OPENEO_TOKEN_URL — CDSE token endpoint

The OIDC client id needed for the refresh is read from the refresh token's own
``azp`` claim, so tokens from any CDSE client work without configuration.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request

from fastmcp import Client, FastMCP
from fastmcp.client.transports import StreamableHttpTransport
from fastmcp.server.dependencies import get_http_headers
from fastmcp.server.providers.proxy import ProxyProvider

UPSTREAM_URL = os.getenv("OPENEO_MCP_URL", "https://mcp.openeo.vito.be/mcp")
TOKEN_URL = os.getenv(
    "OPENEO_TOKEN_URL",
    "https://identity.dataspace.copernicus.eu/auth/realms/CDSE/protocol/openid-connect/token",
)
REFRESH_HEADER = "x-openeo-refresh-token"
EXPIRY_MARGIN_SECONDS = 60

# sha256(refresh token) -> (access token, expires at); refresh tokens are never stored.
_access_tokens: dict[str, tuple[str, float]] = {}


def _client_id(refresh_token: str) -> str:
    """OIDC client that issued the token (``azp`` claim). Not verified here; CDSE checks the token."""
    try:
        payload = refresh_token.split(".")[1]
        return json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))["azp"]
    except (IndexError, ValueError, KeyError, TypeError):
        raise PermissionError("The openEO refresh token is not a CDSE token; log in again.") from None


def _refresh(refresh_token: str) -> tuple[str, float]:
    data = urllib.parse.urlencode(
        {"grant_type": "refresh_token", "refresh_token": refresh_token, "client_id": _client_id(refresh_token)}
    ).encode()
    try:
        with urllib.request.urlopen(urllib.request.Request(TOKEN_URL, data=data), timeout=30) as resp:
            body = json.load(resp)
    except urllib.error.HTTPError as exc:
        raise PermissionError(
            f"CDSE refused the openEO refresh token (HTTP {exc.code}); log in again to get a new one."
        ) from None
    return body["access_token"], time.time() + int(body.get("expires_in", 300)) - EXPIRY_MARGIN_SECONDS


async def _access_token(refresh_token: str) -> str:
    key = hashlib.sha256(refresh_token.encode()).hexdigest()
    cached = _access_tokens.get(key)
    if cached is None or cached[1] <= time.time():
        cached = await asyncio.to_thread(_refresh, refresh_token)
        _access_tokens[key] = cached
    return cached[0]


async def _upstream_client() -> Client:
    """New upstream client per request, carrying only the caller's openEO token.

    A plain Client forwards no inbound headers, so the AgentCore Authorization
    header never leaves this server.
    """
    refresh_token = get_http_headers(include={REFRESH_HEADER}).get(REFRESH_HEADER) or os.getenv("OPENEO_REFRESH_TOKEN")
    token = await _access_token(refresh_token) if refresh_token else None
    return Client(StreamableHttpTransport(UPSTREAM_URL, auth=token))


mcp = FastMCP("openEO")
# cache_ttl=0: list tools per request with that caller's token.
mcp.add_provider(ProxyProvider(_upstream_client, cache_ttl=0))


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="openEO MCP forwarder")
    parser.add_argument("--transport", choices=["stdio", "streamable-http"], default="streamable-http")
    args = parser.parse_args()

    if args.transport == "stdio":
        mcp.run(transport="stdio")
    else:
        mcp.run(
            transport="streamable-http",
            host="0.0.0.0",
            port=8000,
            path="/mcp",
            stateless_http=True,
        )
