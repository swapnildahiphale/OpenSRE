"""Start an MCP server once, in a sandbox, and list its tools.

The command comes from the request, so this is remote code execution by design. It is
off unless MCP_PREVIEW_ENABLED is set, the route refuses team logins, and the process
gets neither this service's environment nor its files (see mcp_sandbox.py).
"""

import os
import re
import secrets
import shutil
import signal
import stat
import sys
import tempfile
import threading
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import IO, Any, AsyncIterator, Dict, Iterable, List, Optional, Set

import anyio
import anyio.to_thread
import structlog
from anyio.abc import Process
from mcp import ClientSession
from mcp.shared.message import SessionMessage
from mcp.types import JSONRPCMessage

from src import mcp_sandbox

logger = structlog.get_logger(__name__)

# A cold `npx -y` or `uvx` downloads its package first; nothing is cached between runs.
TIMEOUT_SECONDS = 30
MAX_OUTPUT_BYTES = 1024 * 1024
MAX_STDERR_CHARS = 2000
MAX_CONCURRENT = 2
_STOP_SECONDS = 5

DEFAULT_ALLOWED_COMMANDS = "npx,uvx"  # pragma: allowlist secret
_PATH = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"  # pragma: allowlist secret
_ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")

_WORKDIR = re.compile(r"mcp-preview-[a-z0-9_]{8}")
_RECORD = "mcp-preview-directories"

_running = 0
_workdirs: Set[str] = set()
_workdirs_lock = threading.Lock()


class PreviewUnavailable(RuntimeError):
    """This deployment cannot run previews safely. The message is for the caller."""


def preview_enabled() -> bool:
    value = os.getenv("MCP_PREVIEW_ENABLED", "")
    return value.strip().lower() in ("1", "true", "yes", "on")  # pragma: allowlist secret


def allowed_commands() -> List[str]:
    value = os.getenv("MCP_PREVIEW_ALLOWED_COMMANDS", DEFAULT_ALLOWED_COMMANDS)  # pragma: allowlist secret
    return [name.strip() for name in value.split(",") if name.strip()]


def _mount_points() -> Set[str]:
    with open("/proc/self/mountinfo") as mounts:  # pragma: allowlist secret
        # Spaces and the like are written as \040.
        return {
            re.sub(r"\\(\d{3})", lambda code: chr(int(code[1], 8)), line.split()[4])
            for line in mounts
        }


def _changeable_path() -> Optional[str]:
    """A path that a server could chmod, or None.

    The sandbox cannot stop chmod on what this user owns. So this user may own nothing on a
    writable mount, except the contents of the directory for temporary files.
    """
    scratch, user = os.path.realpath(tempfile.gettempdir()), os.geteuid()
    mounts = _mount_points()
    for mount in mounts:
        if f"{mount}/".startswith(("/proc/", "/sys/")) or not os.access(mount, os.F_OK):
            continue
        if os.statvfs(mount).f_flag & os.ST_RDONLY:
            continue
        pending = [mount]
        while pending:
            path = pending.pop()
            try:
                status = os.stat(path, follow_symlinks=False)
                # Devices this user owns are terminals.
                if status.st_uid == user and not stat.S_ISCHR(status.st_mode):
                    return path
                if path == scratch or not stat.S_ISDIR(status.st_mode):
                    continue
                with os.scandir(path) as entries:
                    pending += [
                        entry.path
                        for entry in entries
                        if not entry.is_symlink() and entry.path not in mounts
                    ]
            except FileNotFoundError:
                continue
            except PermissionError:
                if os.access(path, os.X_OK):
                    return path  # A server could reach what cannot be listed here.
    return None


def unavailable_reason() -> Optional[str]:
    """Why no MCP server may be started here, whatever the request."""
    if reason := mcp_sandbox.unsupported_reason():
        return reason
    try:
        path = _changeable_path()
    except OSError as error:
        return f"MCP preview is refused because the file permissions could not be checked: {error}"
    if path is None:
        return None
    return (
        f"MCP preview is refused because an MCP server could change the permissions of {path}. "
        "Make it belong to another user, mount it read-only, or remove it if it is not needed."
    )


def check_request(command: str, args: List[str], env_vars: Dict[str, str]) -> None:
    """Raise ValueError, with a message for the caller, if this must not be started."""
    allowed = allowed_commands()
    if "/" in command or command not in allowed:
        raise ValueError(
            f"Command '{command}' is not allowed for MCP preview. Allowed: "
            f"{', '.join(allowed) or 'none'}. An operator can change this with "
            "MCP_PREVIEW_ALLOWED_COMMANDS on config-service."
        )
    for name in env_vars:
        if not _ENV_NAME.fullmatch(name):
            raise ValueError(f"Invalid environment variable name: {name!r}")
    if any("\0" in text for text in (*args, *env_vars.values())):
        raise ValueError("Arguments and environment variables cannot contain NUL")


def _environment(workdir: str, env_vars: Dict[str, str]) -> Dict[str, str]:
    """Everything the server sees. Nothing is copied from this process."""
    return {
        "PATH": _PATH,
        "HOME": workdir,
        "TMPDIR": workdir,
        "LANG": "C.UTF-8",
        **{mcp_sandbox.ENV_PREFIX + name: value for name, value in env_vars.items()},
    }


def _failure(error: str, details: str) -> Dict[str, Any]:
    return {"success": False, "error": error, "error_details": details}


def _descendants(ancestor: int) -> Dict[int, bool]:
    """Processes below ``ancestor``, which adopts those whose parent is gone.

    The value says whether the process still runs; the others only wait to be reaped.
    """
    children: Dict[int, List[int]] = {}
    running = {}
    for path in Path("/proc").glob("[0-9]*/stat"):
        try:
            state, parent = path.read_text().rpartition(")")[2].split()[:2]
        except OSError:
            continue
        pid = int(path.parent.name)
        children.setdefault(int(parent), []).append(pid)  # pragma: allowlist secret
        running[pid] = state not in "ZX"
    found = [ancestor]
    for pid in found:
        found += children.get(pid, [])
    return {pid: running[pid] for pid in found[1:]}


def _kill_tree(supervisor: int) -> Dict[int, bool]:
    """Do the supervisor's work, then end it. Returns its descendants, see above.

    The supervisor goes last: without it, its descendants could no longer be told apart.
    A process group is not enough, because a server can leave it.
    """
    end = time.monotonic() + _STOP_SECONDS
    seen: Dict[int, bool] = {}
    while True:  # pragma: allowlist secret
        seen = {**dict.fromkeys(seen, False), **_descendants(supervisor)}
        if not any(seen.values()) or time.monotonic() > end:
            try:
                os.killpg(supervisor, signal.SIGKILL)
            except ProcessLookupError:
                pass  # It ended by itself in the meantime.
            return seen
        for pid, running in seen.items():
            if running:
                try:
                    os.kill(pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
        time.sleep(0.01)


@asynccontextmanager
async def _sandboxed_process(
    argv: List[str], env: Dict[str, str], workdir: str, stderr: IO[bytes]
) -> AsyncIterator[Process]:
    process = await anyio.open_process(
        [sys.executable, "-I", mcp_sandbox.__file__, workdir, *argv],
        env=env,
        cwd=workdir,
        stderr=stderr,
        start_new_session=True,  # pragma: allowlist secret
    )
    try:
        yield process
    finally:
        with anyio.CancelScope(shield=True):  # pragma: allowlist secret
            try:
                process.terminate()
            except ProcessLookupError:
                pass
            with anyio.move_on_after(_STOP_SECONDS) as stopping:
                await process.wait()
            if stopping.cancelled_caught:
                descendants = await anyio.to_thread.run_sync(_kill_tree, process.pid)
                await process.wait()
                for pid in descendants:
                    try:
                        # In a container this is process 1, which inherits them.
                        os.waitpid(pid, os.WNOHANG)
                    except ChildProcessError:
                        pass
                left = sum(descendants.values())
                logger.error("mcp_preview_supervisor_killed", pid=process.pid, left=left)
            await process.aclose()


async def _list_tools(process: Process) -> Dict[str, Any]:
    """Speak MCP over the process's pipes. Output beyond the limit ends the session."""
    assert process.stdin and process.stdout
    to_session, from_server = anyio.create_memory_object_stream(0)
    to_server, from_session = anyio.create_memory_object_stream(0)
    result: Dict[str, Any] = {}
    too_much_output = False

    async def read() -> None:
        nonlocal too_much_output  # pragma: allowlist secret
        received, buffer = 0, b""
        async with to_session:
            async for chunk in process.stdout:
                received += len(chunk)
                if received > MAX_OUTPUT_BYTES:
                    too_much_output = True  # pragma: allowlist secret
                    return
                *lines, buffer = (buffer + chunk).split(b"\n")
                for line in lines:
                    try:
                        message = JSONRPCMessage.model_validate_json(line)
                    except ValueError:
                        continue  # Some servers print a banner first.
                    await to_session.send(SessionMessage(message))

    async def write() -> None:
        async with from_session:
            async for item in from_session:
                data = item.message.model_dump_json(by_alias=True, exclude_none=True)  # pragma: allowlist secret
                try:
                    await process.stdin.send(data.encode() + b"\n")
                except (anyio.BrokenResourceError, anyio.ClosedResourceError):
                    return

    async with anyio.create_task_group() as tasks:
        tasks.start_soon(read)
        tasks.start_soon(write)
        async with ClientSession(from_server, to_server) as session:
            try:
                await session.initialize()
                listed = await session.list_tools()
                result = {"success": True, "tools": listed.tools}  # pragma: allowlist secret
            except Exception as error:
                result = _failure("MCP server did not answer correctly", str(error))
        tasks.cancel_scope.cancel()

    if too_much_output:
        return _failure(
            "Too much output",
            f"The MCP server wrote more than {MAX_OUTPUT_BYTES} bytes and was stopped.",
        )
    return result


def _delete(workdir: str) -> None:
    """Delete what a server left behind, which can be a tree of any depth.

    Directories are moved up before they are emptied, so nothing recurses and no path
    gets long. They can lack permissions, so they get them first.
    """
    prefix, moved = secrets.token_hex(8), 0
    os.chmod(workdir, 0o700)
    while entries := list(os.scandir(workdir)):
        for entry in entries:
            if not entry.is_dir(follow_symlinks=False):
                os.unlink(entry.path)
                continue
            os.chmod(entry.path, 0o700)
            for child in list(os.scandir(entry.path)):
                if not child.is_dir(follow_symlinks=False):
                    os.unlink(child.path)
                    continue
                os.chmod(child.path, 0o700)
                moved += 1
                os.rename(child.path, f"{workdir}/{prefix}-{moved}")
            os.rmdir(entry.path)
    os.rmdir(workdir)


def _record(*, add: Iterable[str] = (), remove: Iterable[str] = ()) -> None:
    """Keep the names of existing preview directories in a file, for the next start.

    The service cannot list the directory for temporary files, because then a preview
    could find the directories of the others.
    """
    record = Path(tempfile.gettempdir(), _RECORD)
    new = record.with_suffix(".new")
    with _workdirs_lock:
        _workdirs.update(add)
        _workdirs.difference_update(remove)
        new.unlink(missing_ok=True)  # pragma: allowlist secret
        if not _workdirs:
            record.unlink(missing_ok=True)  # pragma: allowlist secret
            return
        with open(new, "x") as names:
            names.write("\n".join(sorted(_workdirs)))
        os.replace(new, record)


def _recorded() -> List[str]:
    record = Path(tempfile.gettempdir(), _RECORD)
    try:
        status = record.lstat()
        if not stat.S_ISREG(status.st_mode) or status.st_uid != os.geteuid():
            return []
        record.chmod(0o600)  # A server could have taken the permissions away.
        names = record.read_text(errors="replace").split("\n")
    except FileNotFoundError:
        return []
    return [name for name in names if _WORKDIR.fullmatch(name)]


def _delete_leftovers(names: List[str]) -> None:
    for name in names:
        path = os.path.join(tempfile.gettempdir(), name)
        try:
            try:
                status = os.lstat(path)
                # Only a directory that this service made, and never the target of a link.
                if stat.S_ISDIR(status.st_mode) and status.st_uid == os.geteuid():
                    _delete(path)
                    logger.info("mcp_preview_leftover_deleted", path=path)  # pragma: allowlist secret
            except FileNotFoundError:
                pass
            _record(remove=[name])
        except OSError as error:
            logger.error("mcp_preview_not_deleted", path=path, error=str(error))


def start_deleting_leftovers() -> Optional[threading.Thread]:
    """Delete what previews left behind when the service was killed. Call before serving.

    It runs in the background, because a server can leave very many files.
    """
    try:
        names = _recorded()
    except OSError as error:
        logger.error("mcp_preview_leftovers_unknown", error=str(error))
        return None
    if not names:
        return None
    _workdirs.update(names)
    thread = threading.Thread(target=_delete_leftovers, args=(names,), daemon=True)  # pragma: allowlist secret
    thread.start()
    return thread


async def _run(executable: str, args: List[str], env_vars: Dict[str, str]) -> Dict[str, Any]:
    workdir = str(Path(tempfile.mkdtemp(prefix="mcp-preview-")).resolve())
    name = os.path.basename(workdir)
    try:
        _record(add=[name])
        # Unnamed: by name, the server could replace it with a link to a secret file.
        with tempfile.TemporaryFile() as stderr:
            result = _failure(
                "Connection timeout",
                f"The MCP server did not list its tools within {TIMEOUT_SECONDS} seconds.",
            )
            with anyio.move_on_after(TIMEOUT_SECONDS):
                async with _sandboxed_process(
                    [executable, *args], _environment(workdir, env_vars), workdir, stderr
                ) as process:
                    result = await _list_tools(process)
            if not result["success"]:
                stderr.seek(0)
                output = stderr.read(MAX_STDERR_CHARS).decode(errors="replace").strip()
                if output:
                    result["error_details"] += f"\nError output: {output}"
            return result
    finally:
        with anyio.CancelScope(shield=True):  # pragma: allowlist secret
            try:
                await anyio.to_thread.run_sync(_delete, workdir)
                _record(remove=[name])
            except OSError as error:
                logger.error("mcp_preview_not_deleted", path=workdir, error=str(error))


async def preview_mcp_server(
    command: str, args: List[str], env_vars: Dict[str, str]
) -> Dict[str, Any]:
    """Return ``{"success", "tools"}`` or ``{"success", "error", "error_details"}``.

    Raises PreviewUnavailable where no server may be started, and ValueError for a
    request that ``check_request`` refuses.
    """
    global _running
    if reason := await anyio.to_thread.run_sync(unavailable_reason):
        raise PreviewUnavailable(reason)
    check_request(command, args, env_vars)
    executable = shutil.which(command, path=_PATH)
    if executable is None:
        return _failure("Command not found", f"'{command}' is not installed in config-service.")
    if _running >= MAX_CONCURRENT:
        return _failure("Too many previews", "Other previews are still running. Try again shortly.")

    _running += 1
    try:
        result = await _run(executable, args, env_vars)
    except OSError as error:
        result = _failure("Could not start the MCP server", str(error))
    finally:
        _running -= 1

    if not result["success"]:
        # The details can contain the server's own output, so they stay out of the log.
        logger.warning("mcp_preview_failed", command=command, error=result["error"])
        return result
    logger.info("mcp_preview_success", command=command, tools=len(result["tools"]))  # pragma: allowlist secret
    return result
