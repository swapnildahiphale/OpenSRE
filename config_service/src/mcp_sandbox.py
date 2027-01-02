"""Run one untrusted MCP server so that it cannot reach this service's secrets.

    python -I mcp_sandbox.py WORKDIR COMMAND [ARG ...]

A clean environment is not enough: the server has the same user as config-service,
which can read /proc/<config-service>/environ and mounted secret files, and can signal
config-service. Landlock stops that. A seccomp filter stops changes to the limits and
priority of other processes, and kernel objects that would outlive the server. If either
is missing the command is not started.

Neither stops chmod on files this user owns, so the caller has to make sure that no such
file matters (see mcp_preview.py).

This process is the supervisor. It is out of the server's reach, and kills everything the
server started before it exits. Standard library only: it runs as a script.
"""

import ctypes
import os
import platform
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
# Only matters if config-service cannot stop this process; it does so much earlier.
MAX_SECONDS = 60

_SIGNALS = (signal.SIGTERM, signal.SIGALRM, signal.SIGCHLD)

# Before ABI 6 the server could signal its supervisor and outlive every limit.
MIN_LANDLOCK_ABI = 6

_READABLE = ("/usr", "/bin", "/sbin", "/lib", "/lib64", "/etc", "/proc/sys")
# Not /proc itself: /proc/<pid>/cmdline shows the arguments of other previews.
_READABLE_FILES = ("/proc/cpuinfo", "/proc/meminfo", "/proc/stat", "/proc/version")  # pragma: allowlist secret
_DEVICES = ("/dev/null", "/dev/zero", "/dev/random", "/dev/urandom")

_CREATE_RULESET, _ADD_RULE, _RESTRICT_SELF = 444, 445, 446
_EXECUTE, _WRITE_FILE, _READ_FILE, _READ_DIR = 1, 2, 4, 8
_MOVE = 1 << 13
_EVERY_RIGHT = (1 << 16) - 1
_SCOPE_ABSTRACT_SOCKETS, _SCOPE_SIGNALS = 1, 2
_PR_SET_NO_NEW_PRIVS = 38
_PR_SET_CHILD_SUBREAPER = 36
_PR_SET_SECCOMP, _SECCOMP_MODE_FILTER = 22, 2

# machine: (audit architecture, prlimit64, calls to refuse)
_SYSCALLS = {
    "x86_64": (
        0xC000003E,
        302,
        (
            *(141, 142, 144, 203, 251, 314),  # priority and scheduling of any process
            *(29, 30, 31, 64, 65, 66, 220, 68, 69, 70, 71),  # System V shm, sem, msg
            *(240, 241, 248, 249, 250),  # mq_open, mq_unlink, kernel keyrings
        ),
    ),
    "aarch64": (
        0xC00000B7,
        261,
        (
            *(140, 118, 119, 122, 30, 274),
            *(194, 195, 196, 190, 191, 192, 193, 186, 187, 188, 189),
            *(180, 181, 217, 218, 219),
        ),
    ),
}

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


def unsupported_reason() -> str | None:
    """Why this host cannot run the sandbox, for the caller to read."""
    abi = landlock_abi()
    if abi < MIN_LANDLOCK_ABI:
        return (
            "MCP preview needs Linux 6.12 or later with Landlock enabled "
            f"(Landlock ABI {MIN_LANDLOCK_ABI}). This host runs Linux {platform.release()} "
            f"with Landlock ABI {abi}."
        )
    if platform.machine() not in _SYSCALLS:
        return f"MCP preview does not support {platform.machine()} processors."
    return None


def _landlock(rules: list[tuple[str, int]], filesystem: int, scope: int) -> None:
    attributes = struct.pack("QQQ", filesystem, 0, scope)
    size = ctypes.c_size_t(len(attributes))
    ruleset = _check(_libc.syscall(_CREATE_RULESET, attributes, size, 0))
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


def _filter_system_calls() -> None:
    """Refuse (EPERM) what Landlock does not cover.

    That is changing another process's limits or any priority, and shared memory, queues,
    semaphores and keys: they have no owner process, so killing the server leaves them.
    """
    architecture, prlimit64, refused_calls = _SYSCALLS[platform.machine()]
    load, equal, at_least, done = 0x20, 0x15, 0x35, 0x06
    number, arch, first_argument = 0, 4, 16
    allow, refuse = 0x7FFF0000, 0x00050001

    # (operation, value, instructions to skip if the comparison holds, and if not)
    checks = [(equal, call, None, 0) for call in refused_calls]
    program = [
        (load, arch, 0, 0),
        (equal, architecture, 0, None),
        (load, number, 0, 0),
        (at_least, 0x40000000, None, 0),  # the x32 variants of every call
        *checks,
        (equal, prlimit64, 0, 2),
        (load, first_argument, 0, 0),
        (equal, 0, 0, None),
        (done, allow, 0, 0),
        (done, refuse, 0, 0),
    ]
    code = b""
    for index, (operation, value, *skips) in enumerate(program):
        to_refuse = len(program) - 2 - index
        skips = [to_refuse if skip is None else skip for skip in skips]
        code += struct.pack("HBBI", operation, *skips, value)
    buffer = ctypes.create_string_buffer(code, len(code))
    filter_program = struct.pack("@HP", len(program), ctypes.addressof(buffer))
    _check(_libc.prctl(_PR_SET_SECCOMP, _SECCOMP_MODE_FILTER, filter_program, 0, 0))


def confine(workdir: str) -> None:
    """Allow reading system files and full use of ``workdir``, nothing else."""
    rules = [(path, _READ_FILE | _READ_DIR | _EXECUTE) for path in _READABLE]
    rules += [(path, _READ_FILE) for path in _READABLE_FILES]
    rules += [(path, _READ_FILE | _WRITE_FILE) for path in _DEVICES]
    rules.append((workdir, _EVERY_RIGHT))
    _landlock(rules, _EVERY_RIGHT, _SCOPE_ABSTRACT_SOCKETS | _SCOPE_SIGNALS)
    _filter_system_calls()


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
        signal.pthread_sigmask(signal.SIG_UNBLOCK, _SIGNALS)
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


def _kill_all() -> None:
    """Kill every descendant at once, so that none can fork its way out.

    -1 means every process this one may signal: the supervisor's own signal scope limits
    that to its descendants. Orphans are waited for here because it is the subreaper.
    """
    try:
        os.kill(-1, signal.SIGKILL)
    except ProcessLookupError:
        pass
    while True:  # pragma: allowlist secret
        try:
            os.wait()
        except ChildProcessError:
            return


def main() -> None:
    workdir, argv = sys.argv[1], sys.argv[2:]
    if reason := unsupported_reason():
        sys.exit(reason)
    _check(_libc.prctl(_PR_SET_CHILD_SUBREAPER, 1, 0, 0, 0))
    # For _kill_all. Landlock forbids moving files between directories unless told otherwise.
    _landlock([("/", _MOVE)], _MOVE, _SCOPE_SIGNALS)
    # Blocked and waited for, not handled: a handler could interrupt the cleanup.
    signal.pthread_sigmask(signal.SIG_BLOCK, _SIGNALS)
    signal.alarm(MAX_SECONDS)
    received = signal.SIGCHLD
    try:
        server = os.fork()
        if server == 0:
            _start(workdir, argv)
        # The reader must see end-of-file as soon as the server is gone.
        os.close(0)
        os.close(1)
        while received == signal.SIGCHLD and os.waitpid(server, os.WNOHANG)[0] == 0:
            received = signal.sigwait(_SIGNALS)
    finally:
        _kill_all()
    if received != signal.SIGCHLD:
        sys.exit(128 + received)


if __name__ == "__main__":
    main()
