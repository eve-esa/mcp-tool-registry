"""
Validate a pull request against the MCP server monorepo conventions.

Checks performed (exit code 1 on any failure):
    1. Single-server scope — PR touches at most one server directory
    2. Required files      — server.py, requirements.txt and CITATION.cff exist
    3. Server directory    — name matches AgentCore agentRuntimeName
    4. No secrets          — no .env, .pem, .key, credentials committed
    5. Entrypoint schema   — server.py follows the AgentCore contract
    6. requirements.txt    — non-empty, all deps have version constraints
    7. .env.template       — only ${PLACEHOLDER} patterns, no leaked secrets
    8. File size guard     — no file exceeds MAX_FILE_SIZE_MB
    9. Hardcoded secrets   — scan source files for inline credentials
   10. CITATION.cff        — valid Citation File Format 1.2.0
   11. deploy.yaml         — if present, only known settings (scripts/deploy_config.py)

Non-blocking checks (warnings only — do NOT fail the build):
   12. README citation     — README.md generated section matches CITATION.cff
                             (.github/workflows/sync-readmes.yml writes it after merge)
   13. Ruff lint           — run ruff on the server directory, report findings

Usage:
    python scripts/validate_pr.py                     # auto-detect via git diff
    python scripts/validate_pr.py --base-ref origin/main
    python scripts/validate_pr.py --files f1 f2 ...   # explicit file list
"""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
from pathlib import Path

from citation import CFF_FILENAME, README_FILENAME, load_cff, render_readme, validate_cff

MAX_FILE_SIZE_MB = 5
# CreateAgentRuntime agentRuntimeName. A hyphen is rejected.
# https://docs.aws.amazon.com/bedrock-agentcore-control/latest/APIReference/API_CreateAgentRuntime.html
SERVER_NAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]{0,47}$")
REQUIRED_SERVER_FILES = ["server.py", "requirements.txt", CFF_FILENAME]
FORBIDDEN_FILE_PATTERNS = [
    "*.pem",
    "*.key",
    "credentials.json",
    "token.json",
    "*.p12",
    "*.pfx",
]
INFRA_PATHS = {"shared", "scripts", ".github"}

# Patterns that match hardcoded secrets in source code.
# Each tuple: (compiled regex, human-readable description).
# The regexes run per-line on .py files in the changed server directory.
_SECRET_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (
        re.compile(r"""(?:password|passwd|pwd)\s*=\s*["'][^"']{8,}["']""", re.IGNORECASE),
        "hardcoded password assignment",
    ),
    (
        re.compile(r"""(?:api_key|apikey|api_secret)\s*=\s*["'][^"']{8,}["']""", re.IGNORECASE),
        "hardcoded API key",
    ),
    (
        re.compile(r"""(?:secret_key|secret)\s*=\s*["'][^"']{16,}["']""", re.IGNORECASE),
        "hardcoded secret key",
    ),
    (
        re.compile(r"""(?:access_token|auth_token|bearer)\s*=\s*["'][^"']{16,}["']""", re.IGNORECASE),
        "hardcoded access/auth token",
    ),
    (
        re.compile(r"""["']AKIA[0-9A-Z]{16}["']"""),
        "AWS access key ID (AKIA...)",
    ),
    (
        re.compile(r"""["'][0-9a-zA-Z/+]{40}["']"""),
        "possible AWS secret access key (40-char base64)",
    ),
    (
        re.compile(r"""(?:Authorization|Bearer)\s*["']Bearer\s+[A-Za-z0-9\-._~+/]+=*["']""", re.IGNORECASE),
        "hardcoded Bearer token",
    ),
    (
        re.compile(r"""["']ghp_[0-9a-zA-Z]{36}["']"""),
        "GitHub personal access token",
    ),
    (
        re.compile(r"""["']sk-[0-9a-zA-Z\-_]{20,}["']"""),
        "OpenAI / Stripe secret key",
    ),
]
# Lines matching these patterns are false-positive suppressions:
# doc strings, comments, example/placeholder values, os.environ reads.
_SECRET_FALSE_POSITIVE = re.compile(
    r"""(^\s*#|^\s*["']{3}|os\.environ|os\.getenv|"""
    r"""getenv\(|\.get\(|"""
    r"""\$\{|<[A-Z_]+>|"""
    r"""example|placeholder|your[_-]|changeme|xxx|dummy|"""
    r"""REPLACE_ME)""",
    re.IGNORECASE,
)


class ValidationError:
    def __init__(self, check: str, message: str) -> None:
        self.check = check
        self.message = message

    def __str__(self) -> str:
        return f"[{self.check}] {self.message}"


def get_changed_files(base_ref: str) -> list[str]:
    result = subprocess.run(
        ["git", "diff", "--name-only", "--diff-filter=ACMR", base_ref, "HEAD"],
        capture_output=True,
        text=True,
        check=True,
    )
    return [f for f in result.stdout.strip().split("\n") if f]


def extract_server_names(changed_files: list[str]) -> set[str]:
    """Return the servers whose folder has a changed file.

    A file directly under ``servers/``, such as ``servers/CONTRIBUTING.md``,
    belongs to no server.
    """
    servers: set[str] = set()
    for filepath in changed_files:
        parts = Path(filepath).parts
        if len(parts) >= 3 and parts[0] == "servers":
            servers.add(parts[1])
    return servers


def has_infra_changes(changed_files: list[str]) -> list[str]:
    hits: list[str] = []
    for filepath in changed_files:
        top_dir = Path(filepath).parts[0] if Path(filepath).parts else ""
        if top_dir in INFRA_PATHS:
            hits.append(filepath)
    return hits


def check_single_server(changed_files: list[str]) -> list[ValidationError]:
    servers = extract_server_names(changed_files)
    if len(servers) > 1:
        infra = has_infra_changes(changed_files)
        if infra:
            return []
        names = ", ".join(sorted(servers))
        return [
            ValidationError(
                "single-server",
                f"PR modifies {len(servers)} servers ({names}). "
                f"Each PR must touch at most one server directory.",
            )
        ]
    return []


def check_required_files(server_name: str) -> list[ValidationError]:
    errors: list[ValidationError] = []
    server_dir = Path("servers") / server_name
    for filename in REQUIRED_SERVER_FILES:
        if not (server_dir / filename).exists():
            errors.append(
                ValidationError(
                    "required-files",
                    f"servers/{server_name}/{filename} is missing. "
                    f"Every server must include {', '.join(REQUIRED_SERVER_FILES)}.",
                )
            )
    return errors


def check_server_name(server_name: str) -> list[ValidationError]:
    """The directory name is passed to AgentCore as agentRuntimeName."""
    if SERVER_NAME_RE.fullmatch(server_name):
        return []
    return [
        ValidationError(
            "server-name",
            f"servers/{server_name}: directory name must match "
            "[A-Za-z][A-Za-z0-9_]{0,47}. AgentCore uses it as agentRuntimeName "
            "and rejects hyphens. Use name_in_satellite, not name-in-satellite.",
        )
    ]


def check_no_secrets(changed_files: list[str]) -> list[ValidationError]:
    errors: list[ValidationError] = []
    for filepath in changed_files:
        p = Path(filepath)

        if p.name == ".env" and p.parts[0] == "servers":
            errors.append(
                ValidationError(
                    "no-secrets",
                    f"{filepath}: .env files must not be committed. "
                    f"Use .env.template with ${{PLACEHOLDER}} syntax instead.",
                )
            )

        for pattern in FORBIDDEN_FILE_PATTERNS:
            if p.match(pattern):
                errors.append(
                    ValidationError(
                        "no-secrets",
                        f"{filepath}: files matching '{pattern}' must not be committed.",
                    )
                )
                break
    return errors


def check_entrypoint_schema(server_name: str) -> list[ValidationError]:
    errors: list[ValidationError] = []
    server_py = Path("servers") / server_name / "server.py"
    if not server_py.exists():
        return errors  # already caught by required-files check

    content = server_py.read_text(encoding="utf-8")

    if not re.search(r"FastMCP\s*\(", content):
        errors.append(
            ValidationError(
                "entrypoint-schema",
                f"servers/{server_name}/server.py: missing FastMCP(...) instantiation.",
            )
        )

    if 'host="0.0.0.0"' not in content and "host='0.0.0.0'" not in content:
        errors.append(
            ValidationError(
                "entrypoint-schema",
                f'servers/{server_name}/server.py: must bind to host="0.0.0.0" '
                f"for container networking.",
            )
        )

    if "port=8000" not in content:
        errors.append(
            ValidationError(
                "entrypoint-schema",
                f"servers/{server_name}/server.py: must use port=8000 "
                f"(matches shared/Dockerfile EXPOSE 8000).",
            )
        )

    if "stateless_http=True" not in content:
        errors.append(
            ValidationError(
                "entrypoint-schema",
                f"servers/{server_name}/server.py: must set stateless_http=True "
                f"(required for AgentCore).",
            )
        )

    if 'transport="streamable-http"' not in content and "transport='streamable-http'" not in content:
        errors.append(
            ValidationError(
                "entrypoint-schema",
                f"servers/{server_name}/server.py: must call "
                f'mcp.run(transport="streamable-http") in the __main__ block.',
            )
        )

    return errors


def check_requirements_txt(server_name: str) -> list[ValidationError]:
    errors: list[ValidationError] = []
    req_path = Path("servers") / server_name / "requirements.txt"
    if not req_path.exists():
        return errors

    lines = req_path.read_text(encoding="utf-8").strip().splitlines()
    non_empty = [
        ln.strip()
        for ln in lines
        if ln.strip() and not ln.strip().startswith("#")
    ]

    if not non_empty:
        errors.append(
            ValidationError(
                "requirements-txt",
                f"servers/{server_name}/requirements.txt is empty.",
            )
        )
        return errors

    version_re = re.compile(r"[><=!~]")
    for line in non_empty:
        if line.startswith("-e ") or line.startswith("file:"):
            errors.append(
                ValidationError(
                    "requirements-txt",
                    f"servers/{server_name}/requirements.txt: "
                    f"local/editable installs are not allowed: '{line}'",
                )
            )
            continue

        pkg_part = line.split(";")[0].strip()
        if not version_re.search(pkg_part):
            errors.append(
                ValidationError(
                    "requirements-txt",
                    f"servers/{server_name}/requirements.txt: "
                    f"'{line}' has no version constraint. "
                    f"Pin at least a minimum version (e.g. httpx>=0.27.0).",
                )
            )

    return errors


def check_env_template(server_name: str) -> list[ValidationError]:
    errors: list[ValidationError] = []
    tmpl_path = Path("servers") / server_name / ".env.template"
    if not tmpl_path.exists():
        return errors

    placeholder_re = re.compile(r"\$\{[A-Z_][A-Z0-9_]*\}")
    suspicious_value_re = re.compile(r"^[A-Za-z0-9+/=]{20,}$")

    for i, raw_line in enumerate(tmpl_path.read_text(encoding="utf-8").splitlines(), 1):
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue

        if "=" not in line:
            errors.append(
                ValidationError(
                    "env-template",
                    f"servers/{server_name}/.env.template line {i}: "
                    f"expected KEY=VALUE format, got: '{line}'",
                )
            )
            continue

        _, value = line.split("=", 1)
        value = value.strip()

        if placeholder_re.fullmatch(value):
            continue

        if suspicious_value_re.match(value):
            errors.append(
                ValidationError(
                    "env-template",
                    f"servers/{server_name}/.env.template line {i}: "
                    f"value looks like a hardcoded secret. "
                    f"Use ${{SECRET_NAME}} placeholders instead.",
                )
            )

    return errors


def check_deploy_config(server_name: str) -> list[ValidationError]:
    """servers/<name>/deploy.yaml, if present, holds only settings deploy_config.py knows."""
    from deploy_config import read_deploy_config  # scripts/ is on sys.path when this script runs

    try:
        read_deploy_config(Path("servers") / server_name)
    except ValueError as exc:
        return [ValidationError("deploy-config", str(exc))]
    return []


def check_file_sizes(changed_files: list[str]) -> list[ValidationError]:
    errors: list[ValidationError] = []
    max_bytes = MAX_FILE_SIZE_MB * 1024 * 1024
    for filepath in changed_files:
        p = Path(filepath)
        if p.exists() and p.stat().st_size > max_bytes:
            size_mb = p.stat().st_size / (1024 * 1024)
            errors.append(
                ValidationError(
                    "file-size",
                    f"{filepath}: {size_mb:.1f} MB exceeds the "
                    f"{MAX_FILE_SIZE_MB} MB limit.",
                )
            )
    return errors


def check_hardcoded_secrets(changed_files: list[str]) -> list[ValidationError]:
    """Scan changed .py files under servers/ for inline credentials."""
    errors: list[ValidationError] = []
    for filepath in changed_files:
        p = Path(filepath)
        if p.suffix != ".py" or not p.exists():
            continue
        if p.parts[0] != "servers":
            continue

        try:
            lines = p.read_text(encoding="utf-8").splitlines()
        except Exception:
            continue

        for lineno, line in enumerate(lines, 1):
            if _SECRET_FALSE_POSITIVE.search(line):
                continue
            for pattern, description in _SECRET_PATTERNS:
                if pattern.search(line):
                    snippet = line.strip()
                    if len(snippet) > 120:
                        snippet = snippet[:117] + "..."
                    errors.append(
                        ValidationError(
                            "hardcoded-secret",
                            f"{filepath}:{lineno}: {description}  →  {snippet}",
                        )
                    )
                    break  # one hit per line is enough

    return errors


def check_citation(server_name: str) -> list[ValidationError]:
    """Validate CITATION.cff against the official CFF 1.2.0 schema."""
    cff_path = Path("servers") / server_name / CFF_FILENAME
    if not cff_path.exists():
        return []  # already caught by required-files check

    try:
        messages = validate_cff(load_cff(cff_path))
    except ValueError as exc:
        messages = [str(exc)]

    return [
        ValidationError("citation", f"{cff_path}: {message}")
        for message in messages
    ]


def check_readme_citation(server_name: str) -> list[ValidationError]:
    """Report when README.md's generated section does not match CITATION.cff."""
    server_dir = Path("servers") / server_name
    if check_citation(server_name) or not (server_dir / CFF_FILENAME).exists():
        return []  # fix CITATION.cff first

    readme = server_dir / README_FILENAME
    current = readme.read_text(encoding="utf-8") if readme.exists() else None
    try:
        expected = render_readme(server_dir)
    except ValueError as exc:
        return [ValidationError("readme-citation", str(exc))]

    if current == expected:
        return []
    state = "is missing" if current is None else "is out of date with CITATION.cff"
    return [
        ValidationError(
            "readme-citation",
            f"{readme} {state}. Run: python scripts/citation.py {server_dir}",
        )
    ]


def check_server_startup(server_name: str) -> list[ValidationError]:
    """Verify the server can be imported without errors."""
    errors: list[ValidationError] = []
    server_dir = Path("servers") / server_name

    result = subprocess.run(
        [sys.executable, "-c", "import sys; sys.path.insert(0, '.'); import server"],
        capture_output=True,
        text=True,
        cwd=server_dir,
        timeout=15,
    )

    if result.returncode != 0:
        errors.append(
            ValidationError(
                "server-startup",
                f"servers/{server_name}/server.py: server did not startup",
            )
        )

    return errors


def run_ruff_lint(server_name: str) -> bool:
    """Run ruff on the server directory, printing GitHub annotations.

    Uses ruff's built-in ``--output-format=github`` so findings appear as
    inline annotations on the PR diff.  Returns True if warnings were found.

    Reference: https://docs.astral.sh/ruff/configuration/#output-format
    """
    server_dir = Path("servers") / server_name
    if not server_dir.is_dir():
        return False

    try:
        result = subprocess.run(
            ["ruff", "check", "--output-format=github", str(server_dir)],
            capture_output=True,
            text=True,
            timeout=60,
        )
    except FileNotFoundError:
        print("  ruff not installed — skipping lint check")
        return False
    except subprocess.TimeoutExpired:
        print("  ruff timed out — skipping lint check")
        return False

    output = result.stdout.strip()
    if output:
        print(output)
        return True
    return False


def main() -> None:
    parser = argparse.ArgumentParser(description="Validate PR against monorepo conventions")
    parser.add_argument(
        "--base-ref",
        default="origin/main",
        help="Git ref to diff against (default: origin/main)",
    )
    parser.add_argument(
        "--files",
        nargs="*",
        help="Explicit list of changed files (skips git diff)",
    )
    args = parser.parse_args()

    if args.files is not None:
        changed_files = args.files
    else:
        changed_files = get_changed_files(args.base_ref)

    if not changed_files:
        print("No changed files detected — nothing to validate.")
        sys.exit(0)

    all_errors: list[ValidationError] = []

    all_errors.extend(check_single_server(changed_files))
    all_errors.extend(check_no_secrets(changed_files))
    all_errors.extend(check_file_sizes(changed_files))
    all_errors.extend(check_hardcoded_secrets(changed_files))

    servers = extract_server_names(changed_files)
    for server_name in servers:
        all_errors.extend(check_server_name(server_name))
        all_errors.extend(check_required_files(server_name))
        all_errors.extend(check_entrypoint_schema(server_name))
        all_errors.extend(check_requirements_txt(server_name))
        all_errors.extend(check_env_template(server_name))
        all_errors.extend(check_citation(server_name))
        all_errors.extend(check_deploy_config(server_name))
        all_errors.extend(check_server_startup(server_name))

    infra_files = has_infra_changes(changed_files)
    if infra_files:
        print(f"::warning::PR modifies shared infrastructure: {', '.join(infra_files)}")

    for server_name in servers:
        for warning in check_readme_citation(server_name):
            print(f"::warning::{warning.message} (it is also written automatically after merge)")

    has_lint_warnings = False
    for server_name in servers:
        if run_ruff_lint(server_name):
            has_lint_warnings = True

    if all_errors:
        print(f"\n{'='*60}")
        print(f"  PR VALIDATION FAILED — {len(all_errors)} error(s)")
        print(f"{'='*60}\n")
        for err in all_errors:
            print(f"  ✗ {err}")
        print()
        sys.exit(1)
    else:
        print(f"\n{'='*60}")
        print("  PR VALIDATION PASSED")
        print(f"{'='*60}")
        print(f"  Changed files: {len(changed_files)}")
        print(f"  Servers touched: {', '.join(sorted(servers)) or 'none'}")
        if has_lint_warnings:
            print("  ⚠ Ruff found lint warnings — review recommended")
        if infra_files:
            print("  ⚠ Infrastructure files changed (requires maintainer review)")
        print()
        sys.exit(0)


if __name__ == "__main__":
    main()
