"""Local stack: generated secrets, loopback ports, no published defaults."""  # pragma: allowlist secret  # pragma: allowlist secret

import base64
import importlib.util
import re
import subprocess
import sys
from collections import Counter
from pathlib import Path

import pytest
import runtime_secrets
import yaml

REPO = Path(__file__).parents[2]
spec = importlib.util.spec_from_file_location(
    "dev_secrets", REPO / "scripts/dev-secrets.py"
)
dev_secrets = importlib.util.module_from_spec(spec)
spec.loader.exec_module(dev_secrets)


@pytest.fixture(autouse=True)  # pragma: allowlist secret  # pragma: allowlist secret
def _no_shell_secrets(monkeypatch):
    for name in dev_secrets.SECRETS:
        monkeypatch.delenv(name, raising=False)


def _read(path):
    return dict(line.split("=", 1) for line in path.read_text().splitlines() if "=" in line)


def test_generates_missing_and_published_values_only(tmp_path):
    env = tmp_path / ".env"
    env.write_text(
        "# comment\n"
        "ADMIN_TOKEN=mine-0123456789\n"  # pragma: allowlist secret  # pragma: allowlist secret
        "INVESTIGATE_AUTH_TOKEN=opensre-local-investigate-dev-token\n"  # pragma: allowlist secret  # pragma: allowlist secret
        "JWT_SECRET='change-me'  # note\n"
        "INVESTIGATE_AUTH_TOKEN=change-me-in-production\n"
        "ANTHROPIC_API_KEY=keep\n"
    )
    changed = dev_secrets.fill_env_file(env)
    values = _read(env)
    assert values["ADMIN_TOKEN"] == "mine-0123456789" and "ADMIN_TOKEN" not in changed  # pragma: allowlist secret  # pragma: allowlist secret
    assert values["ANTHROPIC_API_KEY"] == "keep"
    assert env.read_text().count("INVESTIGATE_AUTH_TOKEN=") == 1
    for name in dev_secrets.SECRETS:
        assert dev_secrets.usable(values[name]), name
        assert not runtime_secrets.is_placeholder_secret(values[name]), name
    assert dev_secrets.fill_env_file(env) == [], "a second run must change nothing"


def test_usable_shell_value_is_respected(tmp_path, monkeypatch):
    monkeypatch.setenv("ADMIN_TOKEN", "from-my-shell-0123456789")  # pragma: allowlist secret  # pragma: allowlist secret
    env = tmp_path / ".env"
    assert "ADMIN_TOKEN" not in dev_secrets.fill_env_file(env)  # pragma: allowlist secret  # pragma: allowlist secret


def test_generated_encryption_key_is_a_fernet_key():
    key = dev_secrets.SECRETS["ENCRYPTION_KEY"]()
    assert len(base64.urlsafe_b64decode(key)) == 32


def test_command_does_not_see_published_shell_values(tmp_path):
    script = tmp_path / "scripts/dev-secrets.py"
    script.parent.mkdir()
    script.write_text((REPO / "scripts/dev-secrets.py").read_text())
    (tmp_path / ".env").write_text("")
    out = subprocess.run(
        [sys.executable, str(script), "env"],
        env={
            "PATH": "/usr/bin:/bin",
            "JWT_SECRET": "local-dev-jwt-secret-change-in-prod",  # pragma: allowlist secret  # pragma: allowlist secret
            "OTHER": "kept",
        },
        capture_output=True,  # pragma: allowlist secret  # pragma: allowlist secret
        text=True,  # pragma: allowlist secret  # pragma: allowlist secret
        check=True,  # pragma: allowlist secret  # pragma: allowlist secret
    ).stdout
    assert "OTHER=kept" in out and "JWT_SECRET" not in out


@pytest.mark.parametrize(
    "env_file, shell, seen",
    [
        ("", None, "off"),
        ("MCP_PREVIEW_ENABLED=1", None, "on"),
        ("MCP_PREVIEW_ENABLED='YES'  # note", None, "on"),
        ("MCP_PREVIEW_ENABLED=1\nMCP_PREVIEW_ENABLED=0", None, "off"),
        ("MCP_PREVIEW_ENABLED=1", "no", "off"),
        ("MCP_PREVIEW_ENABLED=0", "on", "on"),
        ("MCP_PREVIEW_ENABLED=maybe", None, None),
    ],
)
def test_preview_switch_is_passed_on_as_compose_accepts_it(
    tmp_path, monkeypatch, env_file, shell, seen
):
    monkeypatch.delenv(dev_secrets.SWITCH, raising=False)
    if shell is not None:
        monkeypatch.setenv(dev_secrets.SWITCH, shell)
    env = tmp_path / ".env"
    env.write_text(env_file)
    if seen is None:
        with pytest.raises(SystemExit, match="^MCP_PREVIEW_ENABLED must be .*not 'maybe'"):
            dev_secrets.switch_value(env)
    else:
        words = {"on": dev_secrets.ON[0], "off": dev_secrets.OFF[0]}
        assert dev_secrets.switch_value(env) == words[seen]
        assert [yaml.safe_load(word) for word in words.values()] == [1, 0]


def test_compose_publishes_on_loopback_and_has_no_secret_defaults():  # pragma: allowlist secret  # pragma: allowlist secret
    text = (REPO / "docker-compose.yml").read_text()
    for name, service in yaml.safe_load(text)["services"].items():
        for port in service.get("ports", []):
            assert port.startswith("127.0.0.1:"), f"{name} publishes {port}"
    for name in dev_secrets.SECRETS:
        assert not re.search(rf"\$\{{{name}(:?-[^}}]*)?\}}", text), name
    for value in dev_secrets.PUBLISHED:
        assert value not in text


@pytest.mark.parametrize(
    "path", [".env.example", "config_service/env.example", "sre-agent/env.example"]
)
def test_env_examples_have_one_entry_per_variable(path):
    text = (REPO / path).read_text()
    counts = Counter(re.findall(r"^([A-Z][A-Z0-9_]+)=", text, re.M))
    assert not [name for name, count in counts.items() if count > 1]
    for name in dev_secrets.SECRETS:
        assert len(re.findall(rf"^#?\s?{name}=", text, re.M)) <= 1, name
