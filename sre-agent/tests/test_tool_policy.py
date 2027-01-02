"""A tool setting holds for every tool, and an agent cannot get past its parent's."""

import asyncio
import logging

import pytest
from agent import InteractiveAgentSession
from config import AgentConfig, TeamConfig, ToolsConfig, _agent_tools, _coerce_tools, _team_tools
from tool_policy import KNOWN_TOOLS, ToolPolicy, tool_rule


def agent(name, enabled=("*",), disabled=()):
    tools = ToolsConfig(enabled=list(enabled), disabled=list(disabled))
    return AgentConfig(name=name, tools=tools)


def permitted(enabled=("*",), disabled=()):
    rule = tool_rule(ToolsConfig(enabled=list(enabled), disabled=list(disabled)), "test")
    return {name for name in KNOWN_TOOLS if rule.permits(name)}


class Run:
    """Plays the CLI's events for a policy. The root agent is None."""

    def __init__(self, *args, **kwargs):
        self.policy = ToolPolicy(*args, **kwargs)
        self.types = {None: None}
        self.calls = 0

    def may(self, caller, tool):
        return self.refusal(caller, tool) is None

    def refusal(self, caller, tool, call_id="other"):
        return self.policy.refusal(tool, call_id, caller, self.types[caller])

    def dispatch(self, caller, tool="Agent"):
        self.calls += 1
        call_id = f"call-{self.calls}"
        assert self.refusal(caller, tool, call_id) is None
        return call_id

    def start(self, agent_id, agent_type):
        self.types[agent_id] = agent_type
        self.policy.agent_started(agent_id, agent_type)

    def spawn(self, caller, agent_id, agent_type="general-purpose"):
        call_id = self.dispatch(caller)
        self.start(agent_id, agent_type)
        return call_id


# --- names and allowlists ---


@pytest.mark.parametrize("name", ["bsah", "mcp__github__get_issue", "docker_ps", "Bash(git *)", ""])
def test_a_name_that_matches_no_tool_never_widens_an_allowlist(name):
    assert permitted(["Read", name]) == {"Read"}
    assert permitted([name]) == set()


def test_an_empty_allowlist_permits_nothing():
    assert permitted([]) == set()


def test_names_that_match_no_tool_are_logged(caplog):
    with caplog.at_level(logging.WARNING):
        setting = ToolsConfig(enabled=["Read", "raed", "mcp__x"], disabled=["bsah", "mcp__y__z"])
        tool_rule(setting, "agent a")
    assert caplog.messages == [
        "The tools setting of agent a has names that match no tool and allow nothing: mcp__x, raed",
        "The tools setting of agent a has names that match no tool and switch nothing off: "
        "bsah, mcp__y__z",
    ]


@pytest.mark.parametrize("name", [*KNOWN_TOOLS, "mcp__github__get_issue", "AToolAddedLater"])
def test_every_tool_can_be_switched_off_and_is_outside_other_allowlists(name):
    off = tool_rule(ToolsConfig(disabled=[name.upper()]), "test")
    assert not off.permits(name)
    assert not tool_rule(ToolsConfig(enabled=["Nothing"]), "test").permits(name)
    assert tool_rule(ToolsConfig(enabled=[name.lower()]), "test").permits(name)


@pytest.mark.parametrize(
    ("setting", "tool"),
    [
        ("Task", "Agent"),
        ("Agent", "Task"),
        ("Agent", "Workflow"),
        ("Bash", "Monitor"),
        ("Edit", "NotebookEdit"),
        ("Cron*", "CronCreate"),
        ("mcp__github", "mcp__github__get_issue"),
        ("mcp__*", "mcp__github__get_issue"),
        ("bash_run", "Bash"),
        ("repo_search_text", "Grep"),
        (" bash ", "Bash"),
    ],
)
def test_settings_that_cover_another_name(setting, tool):
    assert not tool_rule(ToolsConfig(disabled=[setting]), "test").permits(tool)
    assert tool_rule(ToolsConfig(enabled=[setting]), "test").permits(tool)


def test_a_server_name_does_not_cover_a_longer_server_name():
    rule = tool_rule(ToolsConfig(enabled=["mcp__git"]), "test")
    assert not rule.permits("mcp__github__get_issue")


# --- config shapes ---


@pytest.mark.parametrize(
    ("raw", "enabled", "disabled"),
    [
        (None, ["*"], []),
        ({}, ["*"], []),
        ({"enabled": []}, [], []),
        ({"disabled": ["Bash"]}, ["*"], ["Bash"]),
        ({"Bash": False}, ["*"], ["Bash"]),
        ({"Read": True, "Bash": False}, ["Read"], ["Bash"]),  # pragma: allowlist secret
        ({"enabled": ["*"], "Bash": False}, ["*"], ["Bash"]),
        ({"Bash": {"enabled": False}}, ["*"], ["Bash"]),
        (["Read"], ["Read"], []),
        ({"enabled": "Read"}, ["Read"], []),
    ],
)
def test_config_shapes(raw, enabled, disabled):
    assert _coerce_tools(raw) == ToolsConfig(enabled=enabled, disabled=disabled)


@pytest.mark.parametrize(
    "raw", [7, {"enabled": None}, {"enabled": {"Read": True}}, {"disabled": [1]}, {"Bash": "no"}, {"Bash": {}}]  # pragma: allowlist secret
)
def test_a_malformed_setting_is_an_error(raw):
    with pytest.raises(ValueError, match="agents.a.tools"):
        _agent_tools("a", {"tools": raw})


def test_console_changes_to_an_agent_are_applied():
    cfg = {
        "tools": {"Read": True},  # pragma: allowlist secret
        "enable_extra_tools": ["Grep"],
        "disable_default_tools": ["Read"],  # pragma: allowlist secret
    }
    tools = _agent_tools("a", cfg)
    assert permitted(tools.enabled, tools.disabled) == {"Grep"}


def test_a_team_switch_that_is_on_is_not_an_allowlist():
    tools = _team_tools({"Grep": True, "Bash": False})  # pragma: allowlist secret
    assert permitted(tools.enabled, tools.disabled) == set(KNOWN_TOOLS) - {"Bash", "Monitor"}


# --- agents that start agents ---


def test_no_settings_refuse_nothing():
    run = Run(None, None, [])
    run.spawn(None, "a")
    assert run.may(None, "Bash") and run.may("a", "AToolAddedLater")


def test_team_setting_holds_for_every_agent():
    run = Run(ToolsConfig(disabled=["Bash"]), agent("root"), [agent("k8s", ["Bash", "Read"])])
    run.spawn(None, "a", "k8s")
    assert not run.may(None, "Bash") and not run.may("a", "Bash")
    assert run.may("a", "Read")


def test_a_built_in_agent_keeps_the_limits_of_its_parent_at_any_depth():
    run = Run(None, agent("root"), [agent("github", disabled=["Bash"])])
    run.spawn(None, "a", "github")
    run.spawn("a", "b")
    run.spawn("b", "c", "Explore")
    run.spawn("c", "d", "github")
    for agent_id in "abcd":
        assert "switched off" in run.refusal(agent_id, "Bash")
        assert run.may(agent_id, "Read")
    assert run.may(None, "Bash")


def test_a_custom_agent_gets_the_intersection_with_its_parent():
    run = Run(
        None,
        agent("root", ["Agent", "Read", "Grep", "Bash"]),
        [agent("one", ["Agent", "Read", "Bash", "Write"]), agent("two", ["Read", "Grep", "Write"])],
    )
    run.spawn(None, "a", "one")
    run.spawn("a", "b", "two")
    assert {t for t in KNOWN_TOOLS if run.may("b", t)} == {"Read"}
    assert not run.may("a", "Write")


def test_agents_started_one_after_another_do_not_limit_each_other():
    run = Run(None, agent("root"), [agent("github", disabled=["Bash"])])
    run.dispatch(None)
    run.dispatch(None)
    run.start("a", "github")
    run.start("b", "general-purpose")
    run.spawn("a", "a1")
    run.spawn("b", "b1")
    assert not run.may("a1", "Bash")
    assert run.may("b1", "Bash")


def test_an_unclear_parent_means_the_limits_of_every_candidate():
    run = Run(None, agent("root"), [agent("x", disabled=["Bash"]), agent("y", disabled=["Write"])])
    run.spawn(None, "a", "x")
    run.spawn(None, "b", "y")
    run.dispatch("a")
    run.dispatch("b")
    run.start("a1", "general-purpose")
    run.start("b1", "general-purpose")
    for agent_id in ("a1", "b1"):
        assert not run.may(agent_id, "Bash") and not run.may(agent_id, "Write")
        assert run.may(agent_id, "Read")


def test_an_agent_without_a_known_parent_has_no_tools():
    run = Run(None, None, [])
    run.start("a", "workflow-subagent")
    assert "could not determine which agent" in run.refusal("a", "Read")
    assert run.policy.refusal("Read", "c", None, "general-purpose")


def test_calls_that_ended_are_not_parents():
    run = Run(None, None, [])
    run.policy.call_ended(run.dispatch(None))
    run.start("a", "general-purpose")
    assert not run.may("a", "Read")
    run.dispatch(None)
    run.policy.start_turn()
    run.start("b", "general-purpose")
    assert not run.may("b", "Read")


def test_a_stopped_agent_is_no_longer_a_parent():
    run = Run(None, None, [agent("x", disabled=["Bash"])])
    run.spawn(None, "a", "x")
    run.dispatch("a")
    run.policy.agent_stopped("a")
    run.spawn(None, "b")
    assert run.may("b", "Bash")


def test_continuing_an_agent_adds_the_limits_of_the_sender():
    run = Run(None, None, [agent("x", disabled=["Bash"])])
    run.spawn(None, "free")
    run.spawn(None, "limited", "x")
    run.dispatch("limited", "SendMessage")
    run.start("free", "general-purpose")
    assert not run.may("free", "Bash")
    # The root has no limits to add, and cannot take any away.
    run.dispatch(None, "SendMessage")
    run.start("limited", "x")
    assert not run.may("limited", "Bash")


# --- what the CLI is told ---


def session(**kwargs):
    made = InteractiveAgentSession.__new__(InteractiveAgentSession)
    made._cwd, made.resume, made.scope = "/tmp", None, None
    made._skills_plugin = type("NoPlugin", (), {"is_dir": lambda self: False})()
    made._disabled_skills = []
    made._can_use_tool_handler = None
    made.team_config = TeamConfig(**kwargs)
    made._agent_registry, made._open_dispatches = {}, []
    made._pending_tool_starts, made._pending_tool_ends = [], []
    made._build_options()
    return made


def with_prompt(cfg):
    cfg.prompt.system = "p"
    return cfg


def test_agents_are_offered_only_what_they_may_use():
    options = session(
        agents={
            "investigator": agent("investigator", disabled=["Write"]),
            "one": with_prompt(agent("one", ["Read", "Write", "raed"])),
            "two": with_prompt(agent("two")),
        }
    ).options
    assert options.agents["one"].tools == ["Read"]
    assert "Bash" in options.agents["two"].tools and "Write" not in options.agents["two"].tools
    assert "Write" not in options.allowed_tools and "Bash" in options.allowed_tools


def test_unrestricted_agents_are_offered_everything():
    agents = {"investigator": agent("investigator"), "one": with_prompt(agent("one"))}
    options = session(agents=agents).options
    assert options.agents["one"].tools is None
    assert options.allowed_tools == InteractiveAgentSession.DEFAULT_TOOLS  # pragma: allowlist secret


# --- errors in the hook ---


def pre_tool_use(made, **event):
    output = asyncio.run(made._async_pre_tool_use({"tool_name": "Bash", **event}, "t1", None))
    return output.get("hookSpecificOutput", {})


def test_an_error_in_the_check_refuses_the_call(monkeypatch):
    made = session()

    def broken(*args):
        raise RuntimeError("bug")

    monkeypatch.setattr(made._tool_policy, "refusal", broken)
    output = pre_tool_use(made)
    assert output["permissionDecision"] == "deny"
    assert "could not be checked" in output["permissionDecisionReason"]


def test_a_call_without_a_tool_name_is_refused():
    output = asyncio.run(session()._async_pre_tool_use({}, "t1", None))
    assert output["hookSpecificOutput"]["permissionDecision"] == "deny"


@pytest.mark.parametrize("disabled", [[], ["Bash"]])
def test_an_error_in_the_bookkeeping_does_not_change_the_decision(monkeypatch, disabled):
    made = session(tools=ToolsConfig(disabled=disabled))

    def broken(*args):
        raise RuntimeError("bug")

    monkeypatch.setattr(made, "_on_pre_tool_use", broken)
    monkeypatch.setattr(made, "_on_post_tool_use_failure", broken)
    assert pre_tool_use(made).get("permissionDecision") == ("deny" if disabled else None)
