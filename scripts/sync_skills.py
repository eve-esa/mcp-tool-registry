#!/usr/bin/env python3
"""
Tell the back offices (dev, staging, and production) about skills in skills/.

For each skill and environment, calls ``POST /skills/sync`` on that
environment's back office with the skill's folder name. The back office reads
``skills/<name>/`` from this repository at the commit the workflow run is for,
then creates or refreshes the skill's row, or soft-deletes it when the folder
is gone at that commit. Dev and staging create new rows enabled; production
creates them disabled. This script does not choose the flag.

No back office secret is stored here. Each call carries a GitHub Actions OIDC
token minted for that environment's audience, as in sync_backoffice.py; the
back office accepts it only from this repository's main branch.

Usage (inside GitHub Actions):
    python scripts/sync_skills.py --skill burn-severity --env dev
    python scripts/sync_skills.py --skills-json '["burn-severity"]'
    python scripts/sync_skills.py --all
    python scripts/sync_skills.py --changed-since <commit> --env dev

``--all`` syncs every folder that has a SKILL.md. It does not remove rows for
skills deleted earlier: a deletion is synced by the push that deletes the folder.

Optional: BACKOFFICE_URL_<DEV|STAGING|PROD> overrides the back office address.

Exits 1 when a call fails.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path

from sync_backoffice import AUDIENCES, DEFAULT_URLS, ENVIRONMENTS, github_oidc_token

# Agent Skills name rules: https://agentskills.io/specification
SKILL_NAME_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
SKILL_NAME_MAX = 64


def valid_skill_name(name: str) -> bool:
    return len(name) <= SKILL_NAME_MAX and SKILL_NAME_RE.fullmatch(name) is not None


def all_skills(root: Path = Path("skills")) -> list[str]:
    """Skill folders with a SKILL.md."""
    if not root.is_dir():
        return []
    return sorted(d.name for d in root.iterdir() if d.is_dir() and (d / "SKILL.md").is_file())


def skills_in_paths(paths: list[str]) -> list[str]:
    """Skill names from changed paths: skills/<name>/<anything>.

    Files directly under skills/, such as skills/README.md, name no skill.
    A deleted folder is kept: the back office removes its row.
    """
    names = set()
    for path in paths:
        parts = Path(path).parts
        if len(parts) >= 3 and parts[0] == "skills" and valid_skill_name(parts[1]):
            names.add(parts[1])
    return sorted(names)


def changed_skills(base: str) -> list[str]:
    """Skills with a file added, changed, or deleted between ``base`` and HEAD."""
    result = subprocess.run(
        ["git", "diff", "--name-only", base, "HEAD", "--", "skills"],
        capture_output=True,
        text=True,
        check=True,
    )
    return skills_in_paths([line for line in result.stdout.splitlines() if line])


def post_skill_sync(
    base_url: str, token: str, body: dict, timeout: float = 60.0
) -> tuple[int, dict]:
    request = urllib.request.Request(
        f"{base_url.rstrip('/')}/skills/sync",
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
    skills: list[str],
    environments: list[str],
    env: dict[str, str],
    token_for=github_oidc_token,
    post=post_skill_sync,
) -> tuple[bool, list[str]]:
    """Sync every skill into every environment. Returns (ok, report lines)."""
    ok = True
    lines: list[str] = []
    for environment in environments:
        base_url = env.get(f"BACKOFFICE_URL_{environment.upper()}", "").strip() or DEFAULT_URLS[environment]

        for skill in skills:
            label = f"{environment}/{skill}"
            if not valid_skill_name(skill):
                ok = False
                lines.append(f"::error::{label}: not a valid skill name")
                continue
            try:
                # A fresh token per call: they expire within minutes.
                token = token_for(AUDIENCES[environment])
            except (RuntimeError, urllib.error.URLError, OSError, KeyError, ValueError) as exc:
                ok = False
                lines.append(f"::error::{label}: could not get an OIDC token ({exc})")
                continue
            try:
                status, payload = post(base_url, token, {"name": skill})
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                ok = False
                lines.append(f"::error::{label}: back office unreachable ({exc})")
                continue
            if status not in (200, 201):
                ok = False
                detail = payload.get("detail", "") if isinstance(payload, dict) else ""
                if not isinstance(detail, str):
                    detail = json.dumps(detail)
                lines.append(f"::error::{label}: back office answered {status} {detail}".rstrip())
                continue

            action = payload.get("action", "?")
            if action in ("created", "restored", "updated"):
                state = "enabled" if payload.get("enabled") else "disabled"
                lines.append(f"{label}: {action} ({state})")
            else:
                lines.append(f"{label}: {action}")
            for message in payload.get("messages") or []:
                lines.append(f"::warning::{label}: {message}")
    return ok, lines


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.strip().splitlines()[0])
    parser.add_argument("--skill", action="append", default=[], help="skill folder; repeatable")
    parser.add_argument("--skills-json", help='JSON list, e.g. \'["burn-severity"]\'')
    parser.add_argument("--all", action="store_true", help="every folder under skills/ with a SKILL.md")
    parser.add_argument(
        "--changed-since",
        metavar="COMMIT",
        help="skills changed or deleted between COMMIT and HEAD",
    )
    parser.add_argument(
        "--env",
        action="append",
        choices=ENVIRONMENTS,
        help="default: dev, staging, and prod",
    )
    args = parser.parse_args()

    skills = list(args.skill)
    if args.skills_json:
        skills.extend(json.loads(args.skills_json))
    if args.all:
        skills.extend(all_skills())
    if args.changed_since:
        skills.extend(changed_skills(args.changed_since))
    skills = sorted(set(skills))
    if not skills:
        print("No skills to sync.")
        return 0

    environments = args.env or list(ENVIRONMENTS)
    ok, lines = sync(skills, environments, dict(os.environ))
    for line in lines:
        print(line)

    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as fh:
            fh.write("### Skill sync\n\n")
            for line in lines:
                fh.write(f"- {line.removeprefix('::warning::').removeprefix('::error::')}\n")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
