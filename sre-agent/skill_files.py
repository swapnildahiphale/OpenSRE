"""The skills the platform ships: what a session loads and which files are trusted."""

import filecmp
import logging
import shutil
from pathlib import Path

import yaml

logger = logging.getLogger(__name__)

# Root-owned in the image, because the agent's shell can write to /app.
SHIPPED_CLAUDE_DIR = Path("/opt/opensre/.claude")
_APP_CLAUDE_DIR = Path("/app/.claude")
# The plugin name in .claude/.claude-plugin/plugin.json.
SKILL_PREFIX = "opensre:"


def shipped_claude_dir() -> Path:
    return SHIPPED_CLAUDE_DIR if SHIPPED_CLAUDE_DIR.is_dir() else _APP_CLAUDE_DIR


def refresh_workspace_skills(workspace: Path) -> Path:
    """Replace the workspace's ``.claude`` with the shipped one.

    The agent's shell can write to the workspace, and a resumed session loads its skills
    from there again.
    """
    target = workspace / ".claude"
    if target.is_symlink() or target.is_file():
        target.unlink()
    elif target.is_dir():
        shutil.rmtree(target)
    source = shipped_claude_dir()
    if source.is_dir():
        shutil.copytree(source, target)
    return target


def is_shipped_skill_file(path: str, cwd: str) -> bool:
    """Whether ``path`` is a skill file with exactly the shipped content."""
    source = shipped_claude_dir().resolve() / "skills"
    resolved = Path(cwd, path).resolve()
    for root in (Path(cwd).resolve() / ".claude" / "skills", source):
        if resolved.is_relative_to(root):
            original = source / resolved.relative_to(root)
            return (
                resolved.is_file()
                and original.is_file()
                and filecmp.cmp(resolved, original, shallow=False)
            )
    return False


def skills_prompt(claude_dir: Path) -> str:
    """The list of skills for a system prompt.

    Call it before the session starts: the agent's shell can write to ``claude_dir`` later.
    """
    lines = []
    for file in sorted((claude_dir / "skills").glob("*/SKILL.md")):
        try:
            header = yaml.safe_load(file.read_text(encoding="utf-8").split("---", 2)[1])
            description = " ".join(str(header["description"]).split())
        except (OSError, ValueError, LookupError, TypeError, yaml.YAMLError):
            logger.warning("The header of %s cannot be read, so it has no description", file)
            description = "(no description)"
        lines.append(f"- {SKILL_PREFIX}{file.parent.name}: {description}")
    if not lines:
        return ""
    return (
        "\n\n## Skills\n\n"
        "Call the `Skill` tool with one of these names to load its instructions:\n\n"
        + "\n".join(lines)
        + "\n"
    )
