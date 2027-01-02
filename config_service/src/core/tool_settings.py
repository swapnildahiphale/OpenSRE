"""Names in tools settings that match no tool of the agent.

sre-agent enforces the settings and ignores such a name, so a typo in ``disabled`` leaves the
tool on. These warnings show that when the configuration is saved or validated.
"""

from fnmatch import fnmatchcase
from typing import Any, Dict, List, Tuple

# The names that sre-agent/tool_policy.py knows, in lower case, with the former names. The
# agent connects to no MCP server, so no "mcp__" name matches a tool.
# sre-agent/tests/test_default_config_drift.py compares the two lists.  # pragma: allowlist secret
KNOWN_TOOL_NAMES = frozenset(
    """
    agent askuserquestion bash croncreate crondelete cronlist edit enterplanmode enterworktree
    exitplanmode exitworktree glob grep monitor notebookedit read reportfindings schedulewakeup
    sendmessage skill task taskcreate taskget tasklist taskoutput taskstop taskupdate webfetch
    websearch workflow write
    bash_run edit_file list_directory read_file repo_search_text web_search write_file
    """.split()
)


def tool_setting_warnings(config: Dict[str, Any]) -> List[str]:
    """One sentence for each name that has no effect."""
    settings = [("tools", config.get("tools"), {})]
    agents = config.get("agents")
    for name, agent in agents.items() if isinstance(agents, dict) else ():
        if isinstance(agent, dict):
            settings.append((f"agents.{name}.tools", agent.get("tools"), agent))
    warnings = []
    for where, tools, agent in settings:
        on, off = _names(tools)
        if where == "tools" and isinstance(tools, dict) and "enabled" not in tools:
            on = []  # Switches of the team that are on do not make an allowlist.
        on += _strings(agent.get("enable_extra_tools"))
        off += _strings(agent.get("disable_default_tools"))  # pragma: allowlist secret
        for names, effect in ((off, "switches nothing off"), (on, "allows nothing")):
            warnings += [
                f'{where}: "{name}" matches no tool of the agent, so it {effect}.'
                for name in dict.fromkeys(names)
                if not _is_known(name)
            ]
    return warnings


def _is_known(name: str) -> bool:
    pattern = name.strip().lower()
    return any(fnmatchcase(known, pattern) for known in KNOWN_TOOL_NAMES)


def _strings(value: Any) -> List[str]:
    if isinstance(value, str):
        return [value]
    return [v for v in value if isinstance(v, str)] if isinstance(value, list) else []


def _names(tools: Any) -> Tuple[List[str], List[str]]:
    """The names that are switched on and off, in every shape that the agent accepts."""
    if not isinstance(tools, dict):
        return _strings(tools), []
    on, off = _strings(tools.get("enabled")), _strings(tools.get("disabled"))
    for name, value in tools.items():
        if name in ("enabled", "disabled"):
            continue
        value = value.get("enabled") if isinstance(value, dict) else value
        if isinstance(value, bool):
            (on if value else off).append(name)
    return on, off
