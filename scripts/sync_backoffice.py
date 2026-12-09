#!/usr/bin/env python3
"""
Tell the back offices (dev, staging, and production) about servers deployed to AgentCore.

For each server and environment, looks up the server's AgentCore runtime ARN
and calls ``POST /mcp-servers/sync`` on that environment's back office. The
back office creates a row for a server it does not have, and otherwise refreshes
the row's CITATION.cff and environment.yaml, read at the commit this workflow
run is for. Dev and staging create that row enabled. Production creates it
disabled; this script does not choose the flag, and a later sync never changes it.

No back office secret is stored here. Each call carries a GitHub Actions OIDC
token minted for that environment's audience; the back office accepts it only
from this repository's main branch, and only on the sync route. The job needs
``permissions: id-token: write``.

Usage (inside GitHub Actions):
    python scripts/sync_backoffice.py --server effis
    python scripts/sync_backoffice.py --server eve_retrieval --env dev
    python scripts/sync_backoffice.py --all

Optional: BACKOFFICE_URL_<DEV|STAGING|PROD> overrides the back office address.

Exits 1 when a call fails or a server's CITATION.cff or environment.yaml could
not be stored. A server with no runtime yet is a warning, not a failure.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import quote

ENVIRONMENTS = ("dev", "staging", "prod")
DEFAULT_URLS = {
    "dev": "https://backoffice.dev.eve-chat.chat",
    "staging": "https://backoffice.staging.eve-chat.chat",
    "prod": "https://backoffice.eve-chat.chat",
}
# The back office checks the token's audience, so a dev token is refused by
# staging and by production. Production's BACKOFFICE_ENVIRONMENT is the word
# "production", so its audience is eve-backoffice-production. The key here
# stays "prod": eve_retrieval's runtime is eve_retrieval_prod.
AUDIENCES = {
    "dev": "eve-backoffice-dev",
    "staging": "eve-backoffice-staging",
    "prod": "eve-backoffice-production",
}
# Servers deployed as one runtime per environment, named <server>_<env>.
PER_ENVIRONMENT_RUNTIME = frozenset({"eve_retrieval"})


def runtime_name(server: str, environment: str) -> str:
    if server in PER_ENVIRONMENT_RUNTIME:
        return f"{server}_{environment}"
    return server


def all_servers(root: Path = Path("servers")) -> list[str]:
    """Server folders with a server.py entrypoint, as detect_changed.py counts them."""
    if not root.is_dir():
        return []
    return sorted(d.name for d in root.iterdir() if d.is_dir() and (d / "server.py").exists())


def list_runtime_arns(region: str) -> dict[str, str]:
    """agentRuntimeName -> agentRuntimeArn for every runtime in the account."""
    import boto3

    client = boto3.client("bedrock-agentcore-control", region_name=region)
    arns: dict[str, str] = {}
    token = None
    while True:
        kwargs = {"maxResults": 100}
        if token:
            kwargs["nextToken"] = token
        response = client.list_agent_runtimes(**kwargs)
        for runtime in response.get("agentRuntimes", []):
            arns[runtime["agentRuntimeName"]] = runtime["agentRuntimeArn"]
        token = response.get("nextToken")
        if not token:
            return arns


def github_oidc_token(audience: str) -> str:
    """A token for this job, from the Actions runtime. Never printed."""
    url = os.environ.get("ACTIONS_ID_TOKEN_REQUEST_URL")
    request_token = os.environ.get("ACTIONS_ID_TOKEN_REQUEST_TOKEN")
    if not url or not request_token:
        raise RuntimeError("no OIDC token available: the job needs permissions: id-token: write")
    request = urllib.request.Request(
        f"{url}&audience={quote(audience, safe='')}",
        headers={"Authorization": f"bearer {request_token}"},
    )
    with urllib.request.urlopen(request, timeout=30) as response:
        return json.loads(response.read())["value"]


def post_sync(base_url: str, token: str, body: dict, timeout: float = 60.0) -> tuple[int, dict]:
    request = urllib.request.Request(
        f"{base_url.rstrip('/')}/mcp-servers/sync",
        data=json.dumps(body).encode(),
        method="POST",
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {token}",
            "User-Agent": "mcp-tool-registry-sync",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.status, json.loads(response.read() or b"{}")
    except urllib.error.HTTPError as exc:
        try:
            payload = json.loads(exc.read() or b"{}")
        except ValueError:
            payload = {}
        return exc.code, payload


def sync(
    servers: list[str],
    environments: list[str],
    arns: dict[str, str],
    env: dict[str, str],
    token_for=github_oidc_token,
    post=post_sync,
) -> tuple[bool, list[str]]:
    """Sync every server into every environment. Returns (ok, report lines).

    Only the outcome fields of the answer are printed.
    """
    ok = True
    lines: list[str] = []
    for environment in environments:
        base_url = env.get(f"BACKOFFICE_URL_{environment.upper()}", "").strip() or DEFAULT_URLS[environment]

        for server in servers:
            label = f"{environment}/{server}"
            arn = arns.get(runtime_name(server, environment))
            if not arn:
                lines.append(
                    f"::warning::{label}: no AgentCore runtime named "
                    f"{runtime_name(server, environment)}; skipped"
                )
                continue
            try:
                # A fresh token per call: they expire within minutes.
                token = token_for(AUDIENCES[environment])
            except (RuntimeError, urllib.error.URLError, OSError, KeyError, ValueError) as exc:
                ok = False
                lines.append(f"::error::{label}: could not get an OIDC token ({exc})")
                continue
            try:
                status, payload = post(base_url, token, {"name": server, "runtime_arn": arn})
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                ok = False
                lines.append(f"::error::{label}: back office unreachable ({exc})")
                continue
            if status not in (200, 201):
                ok = False
                detail = payload.get("detail", "") if isinstance(payload, dict) else ""
                lines.append(f"::error::{label}: back office answered {status} {detail}".rstrip())
                continue

            if payload.get("deleted"):
                # An operator deleted the server on this back office; it stays deleted.
                lines.append(f"{label}: left deleted on this back office")
                continue
            if payload.get("created"):
                action = "created (enabled)" if payload.get("enabled") else "created (disabled)"
            else:
                action = "refreshed"
            citation = payload.get("citation")
            environment_file = payload.get("environment")
            lines.append(
                f"{label}: {action}; CITATION.cff {citation}; environment.yaml {environment_file}"
            )
            if citation == "error" or environment_file in {"invalid", "error"}:
                ok = False
                level = "error"
            else:
                level = "warning"
            for message in payload.get("messages") or []:
                lines.append(f"::{level}::{label}: {message}")
            if payload.get("url_matches") is False:
                lines.append(f"::warning::{label}: stored config.url does not point at this runtime")
    return ok, lines


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.strip().splitlines()[0])
    parser.add_argument("--server", action="append", default=[], help="server folder; repeatable")
    parser.add_argument("--servers-json", help='JSON list, e.g. \'["effis", "cdse"]\'')
    parser.add_argument("--all", action="store_true", help="every folder under servers/")
    parser.add_argument(
        "--env",
        action="append",
        choices=ENVIRONMENTS,
        help="default: dev, staging, and prod",
    )
    parser.add_argument("--region", default="eu-west-1")
    args = parser.parse_args()

    servers = list(args.server)
    if args.servers_json:
        servers.extend(json.loads(args.servers_json))
    if args.all:
        servers.extend(all_servers())
    servers = sorted(set(servers))
    if not servers:
        print("No servers to sync.")
        return 0

    environments = args.env or list(ENVIRONMENTS)
    ok, lines = sync(servers, environments, list_runtime_arns(args.region), dict(os.environ))
    for line in lines:
        print(line)

    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as fh:
            fh.write("### Back office sync\n\n")
            for line in lines:
                fh.write(f"- {line.removeprefix('::warning::').removeprefix('::error::')}\n")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
