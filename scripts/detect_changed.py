"""
Detect which MCP server folders changed in the current push.

Compares HEAD against the previous commit and returns server folder names
whose files were modified. With --scheduled, returns instead the servers whose
deploy.yaml asks for a rebuild today (UTC); see deploy_config.py.

Usage:
    python scripts/detect_changed.py [--base-ref HEAD~1]
    python scripts/detect_changed.py --all
    python scripts/detect_changed.py --scheduled
    python scripts/detect_changed.py --include-excluded

Servers in ``GENERIC_DEPLOY_EXCLUDE`` are omitted by default. Pass
``--include-excluded`` to include them.

Outputs JSON to stdout:  ["effis", "ticket-manager"]
"""

import datetime as dt
import json
import subprocess
import sys
from pathlib import Path

# Servers with a dedicated workflow; omitted from the generic deploy.yml matrix.
GENERIC_DEPLOY_EXCLUDE = frozenset({"eve_retrieval"})

# Files that do not affect the running server; changing only these skips deploy.
# deploy.yaml only sets when the scheduled deploy rebuilds the server.
NON_DEPLOY_FILES = frozenset({"README.md", "CITATION.cff", "deploy.yaml"})


def get_changed_files(base_ref: str = "HEAD~1") -> list[str]:
    result = subprocess.run(
        ["git", "diff", "--name-only", base_ref, "HEAD"],
        capture_output=True,
        text=True,
        check=True,
    )
    return [f for f in result.stdout.strip().split("\n") if f]


def extract_server_names(changed_files: list[str]) -> list[str]:
    servers = set()
    for filepath in changed_files:
        parts = Path(filepath).parts
        if len(parts) == 3 and parts[2] in NON_DEPLOY_FILES:
            continue
        if len(parts) >= 2 and parts[0] == "servers":
            server_name = parts[1]
            server_dir = Path("servers") / server_name
            if (server_dir / "server.py").exists():
                servers.add(server_name)
    return sorted(servers)


def get_all_servers() -> list[str]:
    """Return all server folders that have a server.py entrypoint."""
    servers_dir = Path("servers")
    if not servers_dir.is_dir():
        return []
    return sorted(
        d.name for d in servers_dir.iterdir()
        if d.is_dir() and (d / "server.py").exists()
    )


def get_scheduled_servers(today: dt.date) -> list[str]:
    """Servers whose deploy.yaml asks for a rebuild on `today`. A deploy.yaml that is not valid raises."""
    from deploy_config import rebuild_due  # local: needs PyYAML, which the other modes do not

    return [s for s in get_all_servers() if rebuild_due(Path("servers") / s, today)]


def main():
    if "--all" in sys.argv:
        servers = get_all_servers()
    elif "--scheduled" in sys.argv:
        servers = get_scheduled_servers(dt.datetime.now(dt.UTC).date())
    else:
        base_ref = "HEAD~1"
        if len(sys.argv) > 2 and sys.argv[1] == "--base-ref":
            base_ref = sys.argv[2]
        changed_files = get_changed_files(base_ref)
        servers = extract_server_names(changed_files)

    if "--include-excluded" not in sys.argv:
        servers = [s for s in servers if s not in GENERIC_DEPLOY_EXCLUDE]

    print(json.dumps(servers))


if __name__ == "__main__":
    main()
