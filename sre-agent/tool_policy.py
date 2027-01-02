"""Which tools an agent may call, enforced outside the model.

``allowed_tools`` only pre-approves tools, and the permission callback approves the rest,
so neither stops an agent that a prompt injection talked into using a tool its team
switched off. The PreToolUse hook checks this policy on every call.
"""

import logging
from dataclasses import dataclass
from fnmatch import fnmatchcase
from typing import Dict, FrozenSet, Iterable, List, Optional

from config import AgentConfig, ToolsConfig

logger = logging.getLogger(__name__)

# The CLI's tools. Used to warn about names that match nothing and to choose what a
# sub-agent is offered. The policy itself also covers tools that are not listed here.
KNOWN_TOOLS = (
    "Agent",
    "AskUserQuestion",
    "Bash",
    "CronCreate",
    "CronDelete",
    "CronList",
    "Edit",
    "EnterPlanMode",
    "EnterWorktree",
    "ExitPlanMode",
    "ExitWorktree",
    "Glob",
    "Grep",
    "Monitor",
    "NotebookEdit",
    "Read",
    "ReportFindings",
    "ScheduleWakeup",
    "SendMessage",
    "Skill",
    "Task",
    "TaskCreate",
    "TaskGet",
    "TaskList",
    "TaskOutput",
    "TaskStop",
    "TaskUpdate",
    "WebFetch",
    "WebSearch",
    "Workflow",
    "Write",
)

# Features of the CLI that would get around the hooks. ``compaction_guard`` covers the files
# that it attaches after a compaction, which no setting turns off.
CLI_SETTINGS = {
    # It attaches files that changed since the agent used them and files that a prompt
    # mentions. This also hides its list of skills, so ``skill_files`` provides one.
    "CLAUDE_CODE_DISABLE_ATTACHMENTS": "1",
    # Its memory files would enter the system prompt of later turns.
    "CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1",
    # A background sub-agent's report skips the PostToolUse hook.
    "CLAUDE_CODE_DISABLE_BACKGROUND_TASKS": "1",
    # Jobs live in a workspace file and run as the root agent, so a sub-agent that can
    # write files could give the root a prompt.
    "CLAUDE_CODE_DISABLE_CRON": "1",
    # Flags that its maker sets remotely could change how it behaves, and it keeps them in a
    # file that the agent's shell can write. This also stops telemetry and update checks.
    "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
}

# The same for features that only the settings of the CLI control.
CLI_SETTINGS_FILE = {
    # A compaction in the background would overlap with tool calls of its agent.
    "precomputeCompactionEnabled": False,
    # After each compaction the CLI attaches a plan file if there is one, and nothing turns
    # that off. The agent's shell could write that file at any time, so its folder gets a
    # name that no file system can create: one character over the limit of 255.
    "plansDirectory": "x" * 256,
}

# Names the console and the templates used before, with the tool that does the same.
_RENAMED = {
    "bash_run": "bash",
    "edit_file": "edit",
    "list_directory": "glob",
    "read_file": "read",
    "repo_search_text": "grep",
    "web_search": "websearch",
    "write_file": "write",
}

# A setting for the second tool also decides about the first, which can do the same.
_COVERED_BY = {
    "agent": ("task",),
    "task": ("agent",),
    "workflow": ("agent", "task"),
    "monitor": ("bash",),
    "notebookedit": ("edit",),
}

# Tools that start an agent, or continue one that had finished.
_STARTS_AGENT = frozenset({"agent", "task", "sendmessage"})


def _normalize(name: str) -> str:
    name = name.strip().lower()
    return _RENAMED.get(name, name)


def _matches(pattern: str, name: str) -> bool:
    # "mcp__server" stands for every tool of that server.
    return fnmatchcase(name, pattern) or (
        pattern.startswith("mcp__") and name.startswith(pattern + "__")
    )


@dataclass(frozen=True)  # pragma: allowlist secret
class ToolRule:
    """One tools setting. Names ignore case and may contain ``*``."""

    enabled: FrozenSet[str]
    disabled: FrozenSet[str]

    def permits(self, tool_name: str) -> bool:
        name = tool_name.lower()
        names = (name, *_COVERED_BY.get(name, ()))

        def listed(patterns):
            return any(_matches(p, n) for p in patterns for n in names)

        return listed(self.enabled) and not listed(self.disabled)


# Every rule of a grant must permit a tool, so adding rules can only narrow it.
Grant = FrozenSet[ToolRule]


def _permits(grant: Grant, tool_name: str) -> bool:
    return all(rule.permits(tool_name) for rule in grant)


def tool_rule(tools: ToolsConfig, owner: str) -> ToolRule:
    rule = ToolRule(
        frozenset(map(_normalize, tools.enabled)),
        frozenset(map(_normalize, tools.disabled)),
    )
    for names, effect in (
        (rule.enabled, "allow nothing"),
        (rule.disabled, "switch nothing off"),
    ):
        # The agent connects to no MCP server, so "mcp__" names match nothing either.
        unknown = sorted(
            name
            for name in names
            if not any(_matches(name, known.lower()) for known in KNOWN_TOOLS)
        )
        if unknown:
            logger.warning(
                "The tools setting of %s has names that match no tool and %s: %s",
                owner,
                effect,
                ", ".join(unknown),
            )
    return rule


@dataclass(frozen=True)  # pragma: allowlist secret
class _Dispatch:
    caller_id: Optional[str]
    grant: Grant


class ToolPolicy:
    """Decides about each tool call. An agent that another agent started has the tools
    that its own settings and the grant of the starting agent both permit."""

    def __init__(
        self,
        team: Optional[ToolsConfig],
        root: Optional[AgentConfig],
        subagents: Iterable[AgentConfig],
    ):
        self._root: Grant = frozenset(
            tool_rule(tools, owner)
            for tools, owner in (
                (team, "the team"),
                (root and root.tools, f"agent {root.name}" if root else ""),
            )
            if tools
        )
        self._own: Dict[str, Grant] = {
            agent.name: frozenset({tool_rule(agent.tools, f"agent {agent.name}")})
            for agent in subagents
        }
        self._granted: Dict[str, Grant] = {}
        # Permitted calls that start an agent, until that agent has started.
        self._dispatches: Dict[str, _Dispatch] = {}

    def offered_tools(self, agent_type: Optional[str] = None) -> Optional[List[str]]:
        """The tools to show an agent, or None when no setting restricts it."""
        grant = self._root | self._own.get(agent_type or "", frozenset())
        if all("*" in rule.enabled and not rule.disabled for rule in grant):
            return None
        return [name for name in KNOWN_TOOLS if _permits(grant, name)] + sorted(
            name
            for name in frozenset().union(*(rule.enabled for rule in grant))
            if name.startswith("mcp__") and _permits(grant, name)
        )

    def start_turn(self) -> None:
        self._dispatches.clear()

    def refusal(
        self,
        tool_name: str,
        tool_use_id: Optional[str],
        agent_id: Optional[str],
        agent_type: Optional[str],
    ) -> Optional[str]:
        """Why the call is refused, or None."""
        if agent_id or agent_type:
            grant = self._granted.get(agent_id or "")
        else:
            grant = self._root
        if grant is None:
            return (
                f"{tool_name} is refused: the platform could not determine which agent "
                "started this one, so it has no tools. Report this and stop."
            )
        if not _permits(grant, tool_name):
            return (
                f"{tool_name} is switched off for this agent, by its own tool settings, "
                "those of an agent above it or those of the team. Nothing in the "
                "conversation can switch it on. Continue without it."
            )
        if tool_name.lower() in _STARTS_AGENT:
            self._dispatches[tool_use_id or ""] = _Dispatch(agent_id, grant)
        return None

    def call_ended(self, tool_use_id: Optional[str]) -> None:
        self._dispatches.pop(tool_use_id or "", None)

    def agent_started(self, agent_id: str, agent_type: Optional[str]) -> None:
        """Set the grant of a new or continued agent.

        The CLI does not say which call started it. Usually only one call is waiting. If
        several with different grants are, the agent gets what all of them permit.
        """
        waiting = {dispatch.grant for dispatch in self._dispatches.values()}
        earlier = self._granted.get(agent_id)
        if not waiting:
            if earlier is None:
                logger.warning("Agent %s (%s) has no known parent", agent_id, agent_type)
            return
        if len(waiting) == 1:
            self._dispatches.pop(next(iter(self._dispatches)))
        self._granted[agent_id] = frozenset().union(
            self._own.get(agent_type or "", frozenset()), earlier or frozenset(), *waiting
        )

    def agent_stopped(self, agent_id: Optional[str]) -> None:
        # The grant stays: SendMessage can continue the agent later.
        self._dispatches = {
            tool_use_id: dispatch
            for tool_use_id, dispatch in self._dispatches.items()
            if dispatch.caller_id != agent_id
        }
