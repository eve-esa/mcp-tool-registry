"""
Per-server deploy settings: the optional file servers/<name>/deploy.yaml.

    rebuild: daily     # or weekly (Mondays). Rebuild and redeploy the server on that schedule, so data its
                       # Dockerfile downloads stays current. Leave the file out to deploy only on changes.

Read by detect_changed.py (--scheduled: which servers the scheduled deploy rebuilds today) and checked by
validate_pr.py, so a typo fails the PR instead of silently turning the schedule off.
"""

from __future__ import annotations

import datetime as dt
from pathlib import Path

import yaml

DEPLOY_FILE = "deploy.yaml"
REBUILD_SCHEDULES = ("daily", "weekly")
WEEKLY_REBUILD_WEEKDAY = 0  # Monday (date.weekday())


def read_deploy_config(server_dir: Path) -> dict:
    """
    The server's deploy settings, or {} when it has no deploy.yaml.

    Raises ValueError naming the file and what is allowed when the file is not valid.

    Args:
        server_dir: the server folder, e.g. Path("servers/effis").
    """
    path = server_dir / DEPLOY_FILE
    if not path.is_file():
        return {}
    allowed = f"Allowed: 'rebuild: {' | '.join(REBUILD_SCHEDULES)}'."
    try:
        config = yaml.safe_load(path.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        raise ValueError(f"{path} is not valid YAML: {exc}") from exc
    if not isinstance(config, dict):
        raise ValueError(f"{path} must hold settings as 'key: value'. {allowed}")
    unknown = sorted(set(config) - {"rebuild"})
    if unknown:
        raise ValueError(f"{path}: unknown setting(s) {', '.join(map(str, unknown))}. {allowed}")
    if config.get("rebuild") not in REBUILD_SCHEDULES:
        raise ValueError(f"{path}: rebuild is {config.get('rebuild')!r}. {allowed}")
    return config


def rebuild_due(server_dir: Path, today: dt.date) -> bool:
    """
    True when the server's deploy.yaml asks for a rebuild on `today`.

    Args:
        server_dir: the server folder.
        today: the day of the scheduled run (UTC).
    """
    schedule = read_deploy_config(server_dir).get("rebuild")
    return schedule == "daily" or (schedule == "weekly" and today.weekday() == WEEKLY_REBUILD_WEEKDAY)
