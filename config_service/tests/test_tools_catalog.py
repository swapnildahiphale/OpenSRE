"""Tool ids in the metadata are names that a tools setting can use."""

import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

from fastapi import FastAPI
from fastapi.testclient import TestClient
from src.api.routes.tool_metadata import router
from src.core.tool_settings import tool_setting_warnings
from src.core.tools_catalog import AGENT_TOOLS
from src.services.config_service_rds import ConfigServiceRDS

ROOT = Path(__file__).resolve().parents[1]


def test_metadata_says_which_tools_a_setting_controls():
    app = FastAPI()
    app.include_router(router)
    client = TestClient(app)
    tools = client.get("/api/v1/tools/metadata").json()["tools"]
    assert {t["id"] for t in tools if t["enforced"]} == set(AGENT_TOOLS)
    assert len({t["id"] for t in tools}) > len(AGENT_TOOLS)
    assert client.get("/api/v1/tools/metadata/Bash").json()["enforced"] is True  # pragma: allowlist secret
    assert client.get("/api/v1/tools/metadata/docker_ps").json()["enforced"] is False


def test_a_team_tool_setting_reaches_the_agent_in_every_shape():
    setting = {
        "enabled": ["Read"],
        "disabled": ["Bash"],
        "Grep": False,
        "Glob": {"enabled": False, "name": "Glob"},
        "old": {"name": "metadata only"},
        "typo": "off",
    }
    config = ConfigServiceRDS._add_tools_catalog_and_clean_structure(
        SimpleNamespace(), {"tools": setting}, MagicMock()
    )
    assert config["tools"] == {
        "enabled": ["Read"],
        "disabled": ["Bash"],
        "Grep": False,
        "Glob": False,
        "typo": "off",
    }


def test_template_requirements():
    path = ROOT / "scripts" / "seed_templates.py"
    spec = importlib.util.spec_from_file_location("seed_templates", path)
    seed = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(seed)
    template = json.loads((ROOT / "templates" / "06_news_comedian.json").read_text())
    assert seed.extract_requirements(template) == (["Slack"], [])
    template["agents"]["coordinator"]["tools"] = {"enabled": ["Read"], "disabled": ["Bash"]}
    template["agents"]["joke_writer"]["tools"] = {"Grep": True, "Edit": False}  # pragma: allowlist secret
    assert seed.extract_requirements(template) == (["Slack"], ["Grep", "Read"])


def test_names_that_match_no_tool_get_a_warning():
    config = {
        "tools": {"disabled": ["bsah", "Bash", "mcp__x__y"], "docker_ps": True, "raed": False},  # pragma: allowlist secret
        "agents": {
            "a": {"tools": {"enabled": ["Read", "Cron*", "*", "web_search", "Raed"]}},
            "b": {"tools": ["skil"], "disable_default_tools": ["Grpe"]},  # pragma: allowlist secret
            "c": {"tools": {"disabled": "Bsh", "Grep": {"enabled": False}}},
        },
    }
    assert tool_setting_warnings(config) == [
        'tools: "bsah" matches no tool of the agent, so it switches nothing off.',
        'tools: "mcp__x__y" matches no tool of the agent, so it switches nothing off.',
        'tools: "raed" matches no tool of the agent, so it switches nothing off.',
        'agents.a.tools: "Raed" matches no tool of the agent, so it allows nothing.',
        'agents.b.tools: "Grpe" matches no tool of the agent, so it switches nothing off.',
        'agents.b.tools: "skil" matches no tool of the agent, so it allows nothing.',
        'agents.c.tools: "Bsh" matches no tool of the agent, so it switches nothing off.',
    ]


def test_warnings_ignore_settings_of_the_wrong_type():
    for config in ({}, {"tools": None, "agents": []}, {"tools": {"enabled": 1}, "agents": {"a": 1}}):
        assert tool_setting_warnings(config) == []
