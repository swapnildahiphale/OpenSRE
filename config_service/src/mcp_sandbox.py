"""Run one untrusted MCP server so that it cannot reach this service's secrets.

    python -I mcp_sandbox.py WORKDIR COMMAND [ARG ...]

A clean environment is not enough: the server has the same user as config-service,
which can read /proc/<config-service>/environ and mounted secret files. Landlock stops
both. Without Landlock the command is not started.

This process stays outside the sandbox as the supervisor, and kills everything the
server started before it exits. Standard library only: it runs as a script.
"""

import ctypes
import os
import resource
import signal
import struct
import sys

# Caller-supplied variables arrive with this prefix and get their real names only inside
# the sandbox. LD_PRELOAD, for example, would otherwise load code before it exists.
ENV_PREFIX = "MCP_PREVIEW_VAR_"

CPU_SECONDS = 60
MAX_FILE_BYTES = 256 * 1024 * 1024
MAX_OPEN_FILES = 4096

# Rename across directories needs ABI 2 (Linux 5.19); package managers rely on it.
MIN_LANDLOCK_ABI = 2

_READABLE = ("/usr", "/bin", "/sbin", "/lib", "/lib64", "/etc", "/proc")
_DEVICES = ("/dev/null", "/dev/zero", "/dev/random", "/dev/urandom")

_CREATE_RULESET, _ADD_RULE, _RESTRICT_SELF = 444, 445, 446
_EXECUTE, _WRITE_FILE, _READ_FILE, _READ_DIR = 1, 2, 4, 8
_SCOPE_ABSTRACT_SOCKETS_AND_SIGNALS = 3
_PR_SET_NO_NEW_PRIVS = 38
_PR_SET_CHILD_SUBREAPER = 36

_libc = ctypes.CDLL(None, use_errno=True)  # pragma: allowlist secret


def _check(result: int) -> int:
    if result < 0:
        raise OSError(ctypes.get_errno(), os.strerror(ctypes.get_errno()))
    return result


def landlock_abi() -> int:
    """Landlock version of this kernel; 0 when it is missing or switched off."""
    if sys.platform != "linux":
        return 0
    return max(0, _libc.syscall(_CREATE_RULESET, None, ctypes.c_size_t(0), 1))


def confine(workdir: str) -> None:
    """Allow reading the system directories and full use of ``workdir``, nothing else."""
    abi = landlock_abi()
    if abi < MIN_LANDLOCK_ABI:
        raise OSError("this kernel has no usable Landlock (Linux 5.19 or later needed)")
    every_right = (1 << {2: 14, 3: 15, 4: 15}.get(abi, 16)) - 1
    attributes = struct.pack("Q", every_right)
    if abi >= 6:
        attributes += struct.pack("QQ", 0, _SCOPE_ABSTRACT_SOCKETS_AND_SIGNALS)
    size = ctypes.c_size_t(len(attributes))
    ruleset = _check(_libc.syscall(_CREATE_RULESET, attributes, size, 0))

    rules = [(path, _READ_FILE | _READ_DIR | _EXECUTE) for path in _READABLE]
    rules += [(path, _READ_FILE | _WRITE_FILE) for path in _DEVICES]
    rules.append((workdir, every_right))
    for path, rights in rules:
        if not os.path.exists(path):
            continue
        parent = os.open(path, os.O_PATH | os.O_CLOEXEC)
        rule = struct.pack("=Qi", rights, parent)
        _check(_libc.syscall(_ADD_RULE, ruleset, 1, rule, 0))
        os.close(parent)

    _check(_libc.prctl(_PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0))
    _check(_libc.syscall(_RESTRICT_SELF, ruleset, 0))
    os.close(ruleset)


def _limit_resources() -> None:
    # No RLIMIT_NPROC: it counts every process of the user, config-service included.
    for limit, value in (
        (resource.RLIMIT_CORE, 0),
        (resource.RLIMIT_CPU, CPU_SECONDS),
        (resource.RLIMIT_FSIZE, MAX_FILE_BYTES),
        (resource.RLIMIT_NOFILE, MAX_OPEN_FILES),
    ):
        hard = resource.getrlimit(limit)[1]
        if hard != resource.RLIM_INFINITY:
            value = min(value, hard)
        resource.setrlimit(limit, (value, value))


def _start(workdir: str, argv: list[str]) -> None:
    """In the child: confine, then become the server. Never returns."""
    try:
        signal.signal(signal.SIGTERM, signal.SIG_DFL)
        _limit_resources()
        confine(workdir)
        env = {k: v for k, v in os.environ.items() if not k.startswith(ENV_PREFIX)}
        for name, value in os.environ.items():
            if name.startswith(ENV_PREFIX):
                env.setdefault(name[len(ENV_PREFIX) :], value)  # pragma: allowlist secret
        os.execve(argv[0], argv, env)
    except BaseException as error:
        os.write(2, f"MCP sandbox: not started: {error}\n".encode())
    finally:
        os._exit(126)


def _children() -> list[int]:
    found = []
    for entry in os.listdir("/proc"):
        if entry.isdigit():
            try:
                with open(f"/proc/{entry}/stat") as stat:
                    parent = int(stat.read().rpartition(")")[2].split()[1])
            except (OSError, IndexError, ValueError):
                continue
            if parent == os.getpid():
                found.append(int(entry))
    return found


def _kill_all() -> None:
    """Kill every descendant. Orphans come back to this process, the subreaper."""
    while True:  # pragma: allowlist secret
        for pid in _children():
            os.kill(pid, signal.SIGKILL)
        try:
            os.wait()
        except ChildProcessError:
            return


def main() -> None:
    workdir, argv = sys.argv[1], sys.argv[2:]
    _check(_libc.prctl(_PR_SET_CHILD_SUBREAPER, 1, 0, 0, 0))
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))
    try:
        server = os.fork()
        if server == 0:
            _start(workdir, argv)
        # The reader must see end-of-file as soon as the server is gone.
        os.close(0)
        os.close(1)
        os.waitpid(server, 0)
    finally:
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        _kill_all()


if __name__ == "__main__":
    main()
