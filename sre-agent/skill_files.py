"""The skills the platform ships: what a session loads and which files are trusted."""

import logging
import shutil
from functools import lru_cache
from pathlib import Path
from typing import Any, Collection

import yaml

logger = logging.getLogger(__name__)

# Root-owned in the image, because the agent's shell can write to /app.
SHIPPED_CLAUDE_DIR = Path("/opt/opensre/.claude")
_APP_CLAUDE_DIR = Path("/app/.claude")
# The plugin name in .claude/.claude-plugin/plugin.json.
SKILL_PREFIX = "opensre:"


def shipped_claude_dir() -> Path:
    return SHIPPED_CLAUDE_DIR if SHIPPED_CLAUDE_DIR.is_dir() else _APP_CLAUDE_DIR


@lru_cache
def warn_about_unshipped_skills() -> None:
    """Runs once, before an agent has a shell that could add a folder to /app."""
    shipped = shipped_claude_dir()
    missing = [
        file.parent.name
        for file in sorted(_APP_CLAUDE_DIR.glob("skills/*/SKILL.md"))
        if not (shipped / "skills" / file.parent.name / "SKILL.md").is_file()
    ]
    if missing:
        logger.warning(
            "These skills do not load, because they are in %s but not in %s: %s",
            _APP_CLAUDE_DIR / "skills",
            shipped / "skills",
            ", ".join(missing),
        )


def refresh_workspace_skills(workspace: Path) -> Path:
    """Replace the workspace's ``.claude`` with the shipped one.

    Skills name their scripts and guides by a path in the workspace. The instructions
    themselves come from the shipped copy, because the agent's shell can write to this one.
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


@lru_cache
def shipped_skill_texts(claude_dir: Path) -> dict[Path, str]:
    """The text of each shipped skill file, by its path below ``skills``.

    The first session loads it, so before any agent has a shell that could change a file.
    """
    root = claude_dir / "skills"
    texts = {}
    for file in root.rglob("*"):
        if file.is_file():
            try:
                texts[file.relative_to(root)] = file.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                logger.warning("%s cannot be read, so its content is not trusted", file)
    return texts


def is_shipped_skill_text(path: str, cwd: str, response: Any) -> bool:
    """Whether the Read tool returned exactly the shipped content of the skill file ``path``.

    The file may have changed since, so only the returned text counts.
    """
    source = shipped_claude_dir()
    resolved = Path(cwd, path).resolve()
    for root in (Path(cwd).resolve() / ".claude" / "skills", source.resolve() / "skills"):
        if resolved.is_relative_to(root):
            shipped = shipped_skill_texts(source).get(resolved.relative_to(root))
            file = response.get("file") if isinstance(response, dict) else None
            if shipped is None or not isinstance(file, dict):
                return False
            start, count = file.get("startLine"), file.get("numLines")
            if type(start) is not int or type(count) is not int or start < 1 or count < 1:
                return False
            lines = shipped.split("\n")[start - 1 : start - 1 + count]
            return file.get("content") == "\n".join(lines)
    return False


def skill_commands(claude_dir: Path, disabled: Collection[str] = ()) -> frozenset[str]:
    """What loads a skill at the start of a prompt, without the slash."""
    names = {file.parent.name for file in claude_dir.glob("skills/*/SKILL.md")} - set(disabled)
    return frozenset(prefix + name for name in names for prefix in ("", SKILL_PREFIX))


def skills_prompt(claude_dir: Path, disabled: Collection[str] = ()) -> str:
    """The list of skills for a system prompt, without the folders in ``disabled``."""
    lines = []
    for file in sorted((claude_dir / "skills").glob("*/SKILL.md")):
        if file.parent.name in disabled:
            continue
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
