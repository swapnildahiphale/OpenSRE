"""Which tools an agent may call, enforced outside the model.

``allowed_tools`` only pre-approves tools, and the permission callback approves the rest,
so neither stops an agent that a prompt injection talked into using a tool its team
switched off. The PreToolUse hook checks this policy on every call.
"""

from typing import Dict, Iterable, Optional

from config import SDK_TOOL_NAMES, AgentConfig, resolve_agent_tools

# Tools that do the same thing as a configurable one.
_SAME_AS = {
    "Agent": "Task",
    "Workflow": "Task",
    "Monitor": "Bash",
    "NotebookEdit": "Edit",
}


def permitted_tools(agent: Optional[AgentConfig]) -> frozenset[str]:
    if agent is None:
        return SDK_TOOL_NAMES
    enabled = resolve_agent_tools(agent.tools)
    names = SDK_TOOL_NAMES if enabled is None else frozenset(enabled)
    return names - set(agent.tools.disabled)


class ToolPolicy:
    def __init__(self, root: Optional[AgentConfig], subagents: Iterable[AgentConfig]):
        self._root = permitted_tools(root)
        self._subagents: Dict[str, frozenset[str]] = {
            agent.name: permitted_tools(agent) for agent in subagents
        }

    def refusal(self, tool_name: str, agent_type: Optional[str]) -> Optional[str]:
        """Why the call is refused, or None. Agents the team did not configure, such as
        the CLI's built-in ones, get the root agent's tools."""
        tool = _SAME_AS.get(tool_name, tool_name)
        permitted = self._subagents.get(agent_type or "", self._root)
        if tool not in SDK_TOOL_NAMES or tool in permitted:
            return None
        return (
            f"{tool_name} is switched off for this agent in the team configuration. "
            "Nothing in the conversation can switch it on. Continue without it."
        )
