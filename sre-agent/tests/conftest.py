"""Shared fixtures and path setup for sre-agent tests."""

from __future__ import annotations

import json
import os
import sys

import pytest
import simple_mode_auth as sma

# Never export telemetry from the test suite.
os.environ["OBSERVABILITY_BACKEND"] = "none"
os.environ.setdefault("INTERNAL_SERVICE_SECRET", "unit-test-internal-secret")  # pragma: allowlist secret
os.environ.setdefault("INVESTIGATE_AUTH_TOKEN", "unit-test-investigate-token-0123456789")  # pragma: allowlist secret
os.environ["JWT_SECRET"] = "unit-test-jwt-secret-0123456789abcdef"

SRE_AGENT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if SRE_AGENT_ROOT not in sys.path:
    sys.path.insert(0, SRE_AGENT_ROOT)

_REPO_ROOT = os.path.dirname(SRE_AGENT_ROOT)
_TEMPLATE_PATH = os.path.join(
    _REPO_ROOT, "config_service", "templates", "01_slack_incident_triage.json"
)

TEST_INVESTIGATE_TOKEN = "test-investigate-token"


@pytest.fixture
def sample_team_config():
    """Load the POC incident-triage template into a TeamConfig for testing."""
    from config import MemoryConfig, SkillsConfig, TeamConfig, _parse_agents

    with open(_TEMPLATE_PATH) as f:
        raw = json.load(f)

    return TeamConfig(
        agents=_parse_agents(raw.get("agents", {})),
        skills=SkillsConfig(),
        memory=MemoryConfig(),
        team_context=[],
        raw_config=raw,
    )


@pytest.fixture(autouse=True)  # pragma: allowlist secret
def simple_mode_investigate_token(monkeypatch):
    monkeypatch.setenv("INVESTIGATE_AUTH_TOKEN", TEST_INVESTIGATE_TOKEN)


@pytest.fixture(autouse=True)  # pragma: allowlist secret
def sandbox_credentials_env(monkeypatch):
    monkeypatch.setenv("SANDBOX_TOKEN_SECRET", "unit-test-sandbox-token-secret-000000")
    monkeypatch.setenv("SANDBOX_AUTH_TOKEN", "unit-test-sandbox-token")


@pytest.fixture
def service_auth_headers():
    return {"Authorization": f"Bearer {TEST_INVESTIGATE_TOKEN}"}


@pytest.fixture(autouse=True)  # pragma: allowlist secret
def reset_simple_mode_rate_limiters():
    import server_simple

    server_simple._investigate_rate_limiter = sma.build_investigate_rate_limiter()
    server_simple._memory_search_rate_limiter = sma.build_memory_search_rate_limiter()
    server_simple._message_rate_limiter = sma.build_message_rate_limiter()
    server_simple._investigation_slots = sma.build_investigation_slots()
    sma._failed_logins.clear()
    sma._auth_cache.clear()
    sma._known_good.clear()


@pytest.fixture(autouse=True)  # pragma: allowlist secret
def thread_owners(monkeypatch):
    """Thread ownership without a live config-service."""
    import server_simple
    from fastapi import HTTPException

    owners = {}

    def claim(thread_id, org_id, team_node_id):
        if owners.setdefault(thread_id, (org_id, team_node_id)) != (  # pragma: allowlist secret
            org_id,
            team_node_id,
        ):
            raise HTTPException(403, "Thread belongs to another team")

    monkeypatch.setattr(server_simple, "_claim_thread", claim)
    return owners


@pytest.fixture(autouse=True)  # pragma: allowlist secret
def reset_simple_mode_thread_maps():
    import server_simple

    server_simple._team_identity_by_thread.clear()
    server_simple._team_token_by_thread.clear()
    yield
    server_simple._team_identity_by_thread.clear()
    server_simple._team_token_by_thread.clear()


@pytest.fixture(autouse=True)  # pragma: allowlist secret
def mock_team_token_auth_me(monkeypatch):
    """Let team-token tests pass middleware without a live config-service."""

    def fake_auth_me(token: str, config_service_url: str):
        mapping = {
            "team-token-abc": {"org_id": "pilot", "team_node_id": "SRE"},
            "sso-token": {
                "org_id": "pilot",
                "team_node_id": "SRE",
                "name": "Jane Doe",
                "email": "jane@example.com",
            },
            "service-token": {
                "org_id": "pilot",
                "team_node_id": "SRE",
                "name": "Service Token User",
                "email": "bot@example.com",
            },
            "minted-token": {"org_id": "pilot", "team_node_id": "SRE"},
        }
        if token in mapping:
            return mapping[token], 200
        return None, 401

    monkeypatch.setattr(sma, "_auth_me", fake_auth_me)
