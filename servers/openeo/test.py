"""Local test: run a fake upstream + token endpoint and the forwarder, then check which token reaches upstream.

python test.py
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import socket

import uvicorn
from fastmcp import Client, FastMCP
from fastmcp.client.transports import StreamableHttpTransport
from fastmcp.exceptions import ToolError
from fastmcp.server.dependencies import get_http_headers
from starlette.requests import Request
from starlette.responses import JSONResponse


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


UPSTREAM_PORT, PROXY_PORT = _free_port(), _free_port()
os.environ["OPENEO_MCP_URL"] = f"http://127.0.0.1:{UPSTREAM_PORT}/mcp"
os.environ["OPENEO_TOKEN_URL"] = f"http://127.0.0.1:{UPSTREAM_PORT}/token"
os.environ.pop("OPENEO_REFRESH_TOKEN", None)

import server  # noqa: E402  (reads env at import)

ISSUING_CLIENT = "some-cdse-client"


def rt(user: str) -> str:
    """Fake CDSE refresh token: JWT-shaped, issued to ISSUING_CLIENT (azp claim)."""
    payload = base64.urlsafe_b64encode(json.dumps({"azp": ISSUING_CLIENT, "sub": user}).encode()).decode()
    return f"header.{payload.rstrip('=')}.signature"


# Fake CDSE users: name -> access token lifetime in seconds.
# A lifetime equal to the forwarder's safety margin is already expired when received.
USERS = {"alice": 1800, "bob": 1800, "short": server.EXPIRY_MARGIN_SECONDS}
KNOWN_TOKENS = {rt(user): user for user in USERS}

upstream = FastMCP("fake openEO")
token_requests: list[dict[str, str]] = []
upstream_calls: list[str] = []


@upstream.custom_route("/token", methods=["POST"])
async def token(request: Request) -> JSONResponse:
    """Fake CDSE token endpoint: like Keycloak, the client id must match the token's issuing client."""
    form = dict(await request.form())
    token_requests.append(form)
    refresh_token = form.get("refresh_token")
    user = KNOWN_TOKENS.get(refresh_token)
    if form.get("grant_type") != "refresh_token" or user is None or form.get("client_id") != ISSUING_CLIENT:
        return JSONResponse({"error": "invalid_grant"}, status_code=400)
    issued = sum(r.get("refresh_token") == refresh_token for r in token_requests)
    return JSONResponse({"access_token": f"at-{user}-{issued}", "expires_in": USERS[user]})


@upstream.tool()
def whoami() -> str:
    """Return the Authorization header the upstream received."""
    seen = get_http_headers(include={"authorization"}).get("authorization", "<none>")
    upstream_calls.append(seen)
    return seen


async def _serve(app, port: int) -> uvicorn.Server:
    server = uvicorn.Server(uvicorn.Config(app, port=port, log_level="warning"))
    asyncio.create_task(server.serve())
    while not server.started:
        await asyncio.sleep(0.05)
    return server


async def _call(headers: dict[str, str]) -> tuple[list[str], str]:
    url = f"http://127.0.0.1:{PROXY_PORT}/mcp"
    async with Client(StreamableHttpTransport(url, headers=headers)) as client:
        names = [t.name for t in await client.list_tools()]
        result = await client.call_tool("whoami", {})
        return names, result.content[0].text


def _as(refresh_token: str) -> dict[str, str]:
    """Headers as AgentCore sends them: its own Cognito token plus the user's openEO refresh token."""
    return {"Authorization": "Bearer cognito-token", "X-OpenEO-Refresh-Token": refresh_token}


async def test_refresh_token_is_traded_for_access_token_sent_upstream() -> None:
    names, seen = await _call(_as(rt("alice")))
    assert names == ["whoami"], names
    assert seen == "Bearer at-alice-1", f"upstream saw {seen!r}; the Cognito token must never be forwarded"


async def test_access_token_is_reused_while_valid() -> None:
    await _call(_as(rt("alice")))
    _, seen = await _call(_as(rt("alice")))
    assert seen == "Bearer at-alice-1", seen
    assert len(token_requests) == 1, token_requests


async def test_expired_access_token_is_refreshed() -> None:
    _, first = await _call(_as(rt("short")))
    _, second = await _call(_as(rt("short")))
    assert first.startswith("Bearer at-short-") and second.startswith("Bearer at-short-"), (first, second)
    assert first != second, f"expired access token {first!r} was reused"


async def test_users_never_get_each_others_access_token() -> None:
    _, alice = await _call(_as(rt("alice")))
    _, bob = await _call(_as(rt("bob")))
    _, alice_again = await _call(_as(rt("alice")))
    assert (alice, bob, alice_again) == ("Bearer at-alice-1", "Bearer at-bob-1", "Bearer at-alice-1")


async def _assert_call_fails_without_reaching_upstream(refresh_token: str) -> None:
    try:
        await _call(_as(refresh_token))
    except ToolError:
        pass
    else:
        raise AssertionError("call with a bad refresh token succeeded")
    assert upstream_calls == [], upstream_calls


async def test_rejected_refresh_token_fails_without_reaching_upstream() -> None:
    await _assert_call_fails_without_reaching_upstream(rt("revoked"))
    assert {r["refresh_token"] for r in token_requests} == {rt("revoked")}, token_requests


async def test_non_cdse_token_fails_without_asking_cdse() -> None:
    await _assert_call_fails_without_reaching_upstream("not-a-jwt")
    assert token_requests == [], token_requests


async def test_without_refresh_token_nothing_is_sent_upstream() -> None:
    _, seen = await _call({"Authorization": "Bearer cognito-token"})
    assert seen == "<none>", seen
    assert token_requests == [], token_requests


async def test_shared_account_token_from_env_is_used_without_header() -> None:
    os.environ["OPENEO_REFRESH_TOKEN"] = rt("bob")
    try:
        _, seen = await _call({"Authorization": "Bearer cognito-token"})
    finally:
        del os.environ["OPENEO_REFRESH_TOKEN"]
    assert seen == "Bearer at-bob-1", seen


TESTS = [
    test_refresh_token_is_traded_for_access_token_sent_upstream,
    test_access_token_is_reused_while_valid,
    test_expired_access_token_is_refreshed,
    test_users_never_get_each_others_access_token,
    test_rejected_refresh_token_fails_without_reaching_upstream,
    test_non_cdse_token_fails_without_asking_cdse,
    test_without_refresh_token_nothing_is_sent_upstream,
    test_shared_account_token_from_env_is_used_without_header,
]


async def main() -> int:
    servers = [
        await _serve(upstream.http_app(stateless_http=True), UPSTREAM_PORT),
        await _serve(server.mcp.http_app(stateless_http=True), PROXY_PORT),
    ]
    failures = 0
    try:
        for test in TESTS:
            # Fresh state per test: no cached access tokens, no recorded requests.
            server._access_tokens.clear()
            token_requests.clear()
            upstream_calls.clear()
            try:
                await test()
                print(f"ok: {test.__name__}")
            except Exception as exc:
                failures += 1
                print(f"FAIL: {test.__name__}: {type(exc).__name__}: {exc}")
    finally:
        for s in servers:
            s.should_exit = True
        await asyncio.sleep(0.2)
    print(f"{len(TESTS) - failures}/{len(TESTS)} passed")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
