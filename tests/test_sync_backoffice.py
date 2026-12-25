"""
Tests for scripts/sync_backoffice.py. No AWS and no network: the runtime list
and the back office call are passed in.

Usage:
    python -m pytest tests/test_sync_backoffice.py -v
"""

from __future__ import annotations

import sys
import urllib.error
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))

from sync_backoffice import all_servers, runtime_name, sync  # noqa: E402, I001

ARNS = {
    "effis": "arn:aws:bedrock-agentcore:eu-west-1:111111111111:runtime/effis-AAAAAAAAAA",
    "eve_retrieval_dev": "arn:aws:bedrock-agentcore:eu-west-1:111111111111:runtime/eve_retrieval_dev-B",
    "eve_retrieval_staging": "arn:aws:bedrock-agentcore:eu-west-1:111111111111:runtime/eve_retrieval_staging-C",
    "eve_retrieval_prod": "arn:aws:bedrock-agentcore:eu-west-1:111111111111:runtime/eve_retrieval_prod-D",
}
ENV: dict[str, str] = {}


def tokens(audience: str) -> str:
    return f"token-for-{audience}"


class Backoffice:
    def __init__(self, status=200, payload=None, raises=None):
        self.calls: list[tuple[str, str, dict]] = []
        self.status = status
        self.payload = payload if payload is not None else {
            "created": False,
            "url_matches": True,
            "citation": "updated",
            "environment": "missing",
            "messages": [],
            "server": {"config": {"headers": {"X-Secret": "do-not-print"}}},
        }
        self.raises = raises

    def __call__(self, base_url, token, body):
        self.calls.append((base_url, token, body))
        if self.raises:
            raise self.raises
        return self.status, self.payload


def test_runtime_names():
    assert runtime_name("effis", "dev") == "effis"
    assert runtime_name("eve_retrieval", "staging") == "eve_retrieval_staging"
    assert runtime_name("eve_retrieval", "prod") == "eve_retrieval_prod"


def test_prod_uses_the_production_audience_and_the_prod_runtime():
    backoffice = Backoffice()
    ok, lines = sync(
        ["effis", "eve_retrieval"], ["prod"], ARNS, ENV, token_for=tokens, post=backoffice
    )
    assert ok, lines
    assert backoffice.calls == [
        (
            "https://backoffice.eve-chat.chat",
            "token-for-eve-backoffice-production",
            {"name": "effis", "runtime_arn": ARNS["effis"]},
        ),
        (
            "https://backoffice.eve-chat.chat",
            "token-for-eve-backoffice-production",
            {"name": "eve_retrieval", "runtime_arn": ARNS["eve_retrieval_prod"]},
        ),
    ]


def test_each_environment_gets_its_own_key_url_and_runtime():
    backoffice = Backoffice()
    env = {"BACKOFFICE_URL_STAGING": "https://staging.example"}
    ok, lines = sync(["effis", "eve_retrieval"], ["dev", "staging"], ARNS, env, token_for=tokens, post=backoffice)
    assert ok, lines
    assert backoffice.calls == [
        ("https://backoffice.dev.eve-chat.chat", "token-for-eve-backoffice-dev",
         {"name": "effis", "runtime_arn": ARNS["effis"]}),
        ("https://backoffice.dev.eve-chat.chat", "token-for-eve-backoffice-dev",
         {"name": "eve_retrieval", "runtime_arn": ARNS["eve_retrieval_dev"]}),
        ("https://staging.example", "token-for-eve-backoffice-staging",
         {"name": "effis", "runtime_arn": ARNS["effis"]}),
        ("https://staging.example", "token-for-eve-backoffice-staging",
         {"name": "eve_retrieval", "runtime_arn": ARNS["eve_retrieval_staging"]}),
    ]


def test_the_row_config_is_never_printed():
    ok, lines = sync(["effis"], ["dev"], ARNS, ENV, token_for=tokens, post=Backoffice())
    assert ok
    assert "do-not-print" not in "\n".join(lines)
    assert lines == ["dev/effis: refreshed; CITATION.cff updated; environment.yaml missing"]


def test_no_token_fails_the_run_and_calls_nothing():
    def no_token(audience):
        raise RuntimeError("no OIDC token available: the job needs permissions: id-token: write")

    backoffice = Backoffice()
    ok, lines = sync(["effis"], ["dev"], ARNS, ENV, token_for=no_token, post=backoffice)
    assert not ok
    assert backoffice.calls == []
    assert "id-token: write" in lines[0]


def test_token_request_uses_the_runtime_and_audience(monkeypatch):
    import io

    import sync_backoffice

    seen = {}

    def urlopen(request, timeout):
        seen["url"] = request.full_url
        seen["auth"] = request.get_header("Authorization")
        return io.BytesIO(b'{"value": "jwt"}')

    monkeypatch.setenv("ACTIONS_ID_TOKEN_REQUEST_URL", "https://runtime.example/token?api-version=2.0")
    monkeypatch.setenv("ACTIONS_ID_TOKEN_REQUEST_TOKEN", "request-token")
    monkeypatch.setattr(sync_backoffice.urllib.request, "urlopen", urlopen)
    assert sync_backoffice.github_oidc_token("eve-backoffice-dev") == "jwt"
    assert seen == {
        "url": "https://runtime.example/token?api-version=2.0&audience=eve-backoffice-dev",
        "auth": "bearer request-token",
    }


def test_token_request_without_permission_is_explained(monkeypatch):
    import sync_backoffice

    monkeypatch.delenv("ACTIONS_ID_TOKEN_REQUEST_URL", raising=False)
    monkeypatch.delenv("ACTIONS_ID_TOKEN_REQUEST_TOKEN", raising=False)
    try:
        sync_backoffice.github_oidc_token("eve-backoffice-dev")
    except RuntimeError as exc:
        assert "id-token: write" in str(exc)
    else:
        raise AssertionError("expected RuntimeError")


def test_server_without_runtime_is_a_warning():
    backoffice = Backoffice()
    ok, lines = sync(["brand_new"], ["dev"], ARNS, ENV, token_for=tokens, post=backoffice)
    assert ok
    assert backoffice.calls == []
    assert lines[0].startswith("::warning::dev/brand_new: no AgentCore runtime")


def test_creation_is_reported():
    payload = {"created": True, "enabled": True, "url_matches": True, "citation": "updated",
               "environment": "updated", "messages": []}
    ok, lines = sync(["effis"], ["dev"], ARNS, ENV, token_for=tokens, post=Backoffice(201, payload))
    assert ok
    assert "created (enabled)" in lines[0]

    payload["enabled"] = False
    ok, lines = sync(["effis"], ["dev"], ARNS, ENV, token_for=tokens, post=Backoffice(201, payload))
    assert "created (disabled)" in lines[0]


def test_invalid_environment_file_fails_the_run():
    payload = {"created": False, "url_matches": True, "citation": "updated",
               "environment": "invalid", "messages": ["environment.yaml: links must be https"]}
    ok, lines = sync(["effis"], ["dev"], ARNS, ENV, token_for=tokens, post=Backoffice(200, payload))
    assert not ok
    assert "::error::dev/effis: environment.yaml: links must be https" in lines


def test_http_error_and_unreachable_fail_the_run():
    ok, lines = sync(["effis"], ["dev"], ARNS, ENV, token_for=tokens, post=Backoffice(403, {"detail": "Forbidden"}))
    assert not ok
    assert lines == ["::error::dev/effis: back office answered 403 Forbidden"]

    ok, lines = sync(["effis"], ["dev"], ARNS, ENV,
                     token_for=tokens, post=Backoffice(raises=urllib.error.URLError("timed out")))
    assert not ok
    assert "unreachable" in lines[0]


def test_url_mismatch_is_a_warning():
    payload = {"created": False, "url_matches": False, "citation": "missing",
               "environment": "missing", "messages": ["config.url was left as it is"]}
    ok, lines = sync(["effis"], ["dev"], ARNS, ENV, token_for=tokens, post=Backoffice(200, payload))
    assert ok
    assert "::warning::dev/effis: stored config.url does not point at this runtime" in lines


def test_all_servers_needs_server_py(tmp_path):
    (tmp_path / "effis").mkdir()
    (tmp_path / "effis" / "server.py").write_text("")
    (tmp_path / "notes").mkdir()
    assert all_servers(tmp_path) == ["effis"]


def test_deleted_server_is_reported_not_failed():
    payload = {"created": False, "deleted": True, "url_matches": True, "citation": "skipped",
               "environment": "skipped", "messages": ["An operator deleted this server here."]}
    ok, lines = sync(["effis"], ["dev"], ARNS, ENV, token_for=tokens, post=Backoffice(200, payload))
    assert ok
    assert lines == ["dev/effis: left deleted on this back office"]


def test_conflict_fails_the_run():
    ok, lines = sync(["effis"], ["dev"], ARNS, ENV, token_for=tokens,
                     post=Backoffice(409, {"detail": "The row created for effis was renamed"}))
    assert not ok
    assert lines == ["::error::dev/effis: back office answered 409 The row created for effis was renamed"]
