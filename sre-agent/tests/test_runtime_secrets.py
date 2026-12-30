"""Platform secrets stay out of the agent's shell and out of recorded output."""

import json
import os
import subprocess
import sys
import textwrap
from pathlib import Path

import httpx
import internal_http
import jwt
import pytest
import runtime_secrets
from tool_output_sanitize import sanitize_tool_end_payload

ROOT = Path(__file__).parents[1]
LIST_CLUSTERS = (
    ROOT / ".claude/skills/infrastructure-kubernetes/scripts/list_clusters.py"
)
SECRET = "unit-test-shared-secret-0123456789abcdef"


@pytest.fixture(autouse=True)  # pragma: allowlist secret
def _clean_state(monkeypatch):
    monkeypatch.setattr(runtime_secrets, "_sealed", {})
    monkeypatch.setattr(runtime_secrets, "_session_secrets", set())


@pytest.mark.skipif(sys.platform != "linux", reason="prctl and /proc are Linux-only")
@pytest.mark.skipif(os.geteuid() == 0, reason="root can read every /proc entry")
def test_child_shell_cannot_reach_sealed_secrets():
    script = textwrap.dedent(
        """
        import os, subprocess, runtime_secrets as rs
        rs.seal_platform_secrets()
        out = subprocess.getoutput(
            "env; cat /proc/$PPID/environ; tr '\\\\0' '\\\\n' < /proc/self/environ"
        )
        assert rs.get_secret("INTERNAL_SERVICE_SECRET")
        print(out)
        """
    )
    result = subprocess.run(
        [sys.executable, "-c", script],
        cwd=ROOT,
        capture_output=True,  # pragma: allowlist secret
        text=True,  # pragma: allowlist secret
        env={
            "PATH": os.environ["PATH"],
            "PYTHONPATH": str(ROOT),
            "INTERNAL_SERVICE_SECRET": SECRET,
            "INVESTIGATE_AUTH_TOKEN": "unit-test-investigate-0123456789",
            "TOKEN_PEPPER": "unit-test-pepper-0123456789",
            "KEEP_ME": "visible",
        },
    )
    assert result.returncode == 0, result.stderr
    assert "KEEP_ME=visible" in result.stdout
    assert "Permission denied" in result.stdout
    for leaked in (SECRET, "unit-test-investigate", "unit-test-pepper"):
        assert leaked not in result.stdout


@pytest.mark.parametrize(
    "value",
    [
        "opensre-local-internal-auth-dev-token",  # pragma: allowlist secret
        "opensre-local-investigate-dev-token",  # pragma: allowlist secret
        "change-me",
        "generate-with-openssl-rand-hex-32",
        "",
    ],
)
def test_published_values_are_not_usable(monkeypatch, value):
    monkeypatch.setenv("INTERNAL_SERVICE_SECRET", value)
    assert runtime_secrets.get_secret("INTERNAL_SERVICE_SECRET") == ""
    with pytest.raises(RuntimeError, match="INTERNAL_SERVICE_SECRET"):
        internal_http.internal_service_headers()


@pytest.mark.parametrize("tool", ["Bash", "Read", "Grep"])
@pytest.mark.parametrize(
    "command", ["echo $GRAFANA_API_KEY", "cat /proc/self/environ", "python -c 'x'"]
)
def test_secret_values_are_redacted_however_they_were_read(monkeypatch, tool, command):
    monkeypatch.setenv("GRAFANA_API_KEY", "glsa_unit_test_value")
    out, err = sanitize_tool_end_payload(
        tool,
        {"command": command},
        json.dumps({"stdout": "PATH=/bin\0GRAFANA_API_KEY=glsa_unit_test_value\0"}),
        "failed with glsa_unit_test_value",
    )
    assert "glsa_unit_test_value" not in out + err
    assert "PATH=/bin" in out


def test_sealed_and_session_secrets_are_redacted(monkeypatch):
    monkeypatch.setenv("NEO4J_DSN", "bolt://u:dsn-password-1@neo4j:7687")  # pragma: allowlist secret
    runtime_secrets._sealed["INTERNAL_SERVICE_SECRET"] = SECRET
    runtime_secrets.register_session_secret("minted-team-token")
    event = {
        "text": f"found {SECRET}",
        "nested": [{"input": "Bearer minted-team-token"}, 3, None, "dsn-password-1"],
    }
    clean = json.dumps(runtime_secrets.redact(event))
    for leaked in (SECRET, "minted-team-token", "dsn-password-1"):
        assert leaked not in clean
    assert event["text"] == f"found {SECRET}", "the original must not be mutated"


def test_short_values_and_paths_are_not_redacted(monkeypatch):
    monkeypatch.setenv("MAX_TOKENS", "4096")
    monkeypatch.setenv("AWS_WEB_IDENTITY_TOKEN_FILE", "/var/run/secrets/token")
    text = "used 4096 tokens from /var/run/secrets/token"
    assert runtime_secrets.redact_text(text) == text


def test_org_headers_carry_a_short_lived_org_bound_token(monkeypatch):
    monkeypatch.setenv("INTERNAL_SERVICE_SECRET", SECRET)
    headers = internal_http.org_service_headers("acme")
    assert set(headers) == {"X-Internal-Service"}
    claims = jwt.decode(
        headers["X-Internal-Service"],
        SECRET,
        algorithms=["HS256"],
        audience="opensre-config-service-internal",
    )
    assert (claims["iss"], claims["org_id"]) == ("sre-agent", "acme")
    assert claims["exp"] - claims["iat"] <= 300


def test_team_config_uses_the_bearer_token_only(monkeypatch):
    import config

    calls = []

    def fake_get(url, headers, timeout):
        calls.append(headers)
        return httpx.Response(
            200, json={"effective_config": {}}, request=httpx.Request("GET", url)
        )

    monkeypatch.setattr(config.httpx, "get", fake_get)
    monkeypatch.delenv("TEAM_TOKEN", raising=False)
    monkeypatch.setenv("OPENSRE_TENANT_ID", "acme")
    monkeypatch.setenv("OPENSRE_TEAM_ID", "t1")
    with pytest.raises(RuntimeError, match="No team token"):
        config.load_team_config()
    config.load_team_config("tok")
    assert calls == [{"Authorization": "Bearer tok"}]


def _run_list_clusters(**env):
    return subprocess.run(
        [sys.executable, str(LIST_CLUSTERS), "--json"],
        capture_output=True,  # pragma: allowlist secret
        text=True,  # pragma: allowlist secret
        env={"PATH": os.environ["PATH"], "HOME": "/nonexistent", **env},
    )


def test_list_clusters_reports_failure_instead_of_an_empty_list():
    result = _run_list_clusters(
        CONFIG_SERVICE_URL="http://127.0.0.1:9",
        OPENSRE_TENANT_ID="acme",
        OPENSRE_TEAM_ID="t1",
    )
    assert json.loads(result.stdout)["gateway_error"] == "TEAM_TOKEN is not set"
    result = _run_list_clusters(
        CONFIG_SERVICE_URL="http://127.0.0.1:9", TEAM_TOKEN="tok"
    )
    assert "request failed" in json.loads(result.stdout)["gateway_error"]
