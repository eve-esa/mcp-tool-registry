"""
Tests for scripts/sync_skills.py. No network: the token and the back office
call are passed in.

Usage:
    python -m pytest tests/test_sync_skills.py -v
"""

from __future__ import annotations

import sys
import urllib.error
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))

from sync_skills import all_skills, skills_in_paths, sync, valid_skill_name  # noqa: E402, I001


def tokens(audience: str) -> str:
    return f"token-for-{audience}"


class Backoffice:
    def __init__(self, status=200, payload=None, raises=None):
        self.calls: list[tuple[str, str, dict]] = []
        self.status = status
        self.payload = payload if payload is not None else {
            "action": "created",
            "enabled": True,
            "messages": [],
        }
        self.raises = raises

    def __call__(self, base_url, token, body):
        self.calls.append((base_url, token, body))
        if self.raises:
            raise self.raises
        return self.status, self.payload


def test_skills_in_paths_needs_a_file_inside_a_skill_folder():
    paths = [
        "skills/README.md",
        "skills/CONTRIBUTING.md",
        "skills/burn-severity/SKILL.md",
        "skills/burn-severity/scripts/dnbr.py",
        "skills/old-skill/CITATION.cff",
        "skills/Bad_Name/SKILL.md",
        "servers/effis/server.py",
    ]
    assert skills_in_paths(paths) == ["burn-severity", "old-skill"]


def test_valid_skill_name():
    assert valid_skill_name("burn-severity")
    assert valid_skill_name("a1")
    for name in ("Burn", "burn_severity", "-a", "a-", "a--b", "x" * 65, ""):
        assert not valid_skill_name(name)


def test_all_skills_lists_folders_with_skill_md(tmp_path):
    (tmp_path / "with-skill").mkdir()
    (tmp_path / "with-skill" / "SKILL.md").write_text("---\n")
    (tmp_path / "no-skill").mkdir()
    (tmp_path / "README.md").write_text("x")
    assert all_skills(tmp_path) == ["with-skill"]
    assert all_skills(tmp_path / "missing") == []


def test_sync_posts_the_name_with_a_token_per_environment():
    post = Backoffice()
    ok, lines = sync(["burn-severity"], ["dev", "prod"], {}, token_for=tokens, post=post)
    assert ok
    assert post.calls == [
        ("https://backoffice.dev.eve-chat.chat", "token-for-eve-backoffice-dev", {"name": "burn-severity"}),
        ("https://backoffice.eve-chat.chat", "token-for-eve-backoffice-production", {"name": "burn-severity"}),
    ]
    assert lines == ["dev/burn-severity: created (enabled)", "prod/burn-severity: created (enabled)"]


def test_url_override():
    post = Backoffice()
    sync(["a"], ["staging"], {"BACKOFFICE_URL_STAGING": "http://localhost:8001/"}, token_for=tokens, post=post)
    assert post.calls[0][0] == "http://localhost:8001/"


def test_removed_and_left_deleted_are_reported():
    post = Backoffice(payload={"action": "left_deleted", "messages": ["An operator deleted this skill here."]})
    ok, lines = sync(["a"], ["dev"], {}, token_for=tokens, post=post)
    assert ok
    assert lines == ["dev/a: left_deleted", "::warning::dev/a: An operator deleted this skill here."]


def test_error_status_fails_and_reports_the_detail():
    post = Backoffice(status=400, payload={"detail": "name mismatch"})
    ok, lines = sync(["a"], ["dev"], {}, token_for=tokens, post=post)
    assert not ok
    assert lines == ["::error::dev/a: back office answered 400 name mismatch"]


def test_validation_detail_list_is_printed():
    post = Backoffice(status=422, payload={"detail": [{"msg": "bad"}]})
    ok, lines = sync(["a"], ["dev"], {}, token_for=tokens, post=post)
    assert not ok
    assert lines[0].startswith("::error::dev/a: back office answered 422 [")


def test_unreachable_back_office_fails_but_continues():
    post = Backoffice(raises=urllib.error.URLError("down"))
    ok, lines = sync(["a", "b"], ["dev"], {}, token_for=tokens, post=post)
    assert not ok
    assert len(post.calls) == 2
    assert all("unreachable" in line for line in lines)


def test_token_failure_fails_without_calling():
    def no_token(_audience):
        raise RuntimeError("no OIDC token available")

    post = Backoffice()
    ok, lines = sync(["a"], ["dev"], {}, token_for=no_token, post=post)
    assert not ok
    assert post.calls == []
    assert "could not get an OIDC token" in lines[0]


def test_invalid_name_is_never_sent():
    post = Backoffice()
    ok, lines = sync(["../servers/effis"], ["dev"], {}, token_for=tokens, post=post)
    assert not ok
    assert post.calls == []
    assert lines == ["::error::dev/../servers/effis: not a valid skill name"]
