"""MCP preview: who may run it, and what the started process can reach."""

import asyncio
import json
import os
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from src import mcp_preview, mcp_sandbox
from src.core.yaml_config import write_config_to_yaml
from tests.test_tenant_auth import bearer, ctx  # noqa: F401

URL = "/api/v1/team/mcp-servers/preview"
ROOT = str(Path(mcp_sandbox.__file__).parents[1])
SUPER = "unit-test-admin"  # pragma: allowlist secret
WRITE_BACK = "local"  # pragma: allowlist secret
SECRET_NAMES = ("ADMIN_TOKEN", "ENCRYPTION_KEY", "DATABASE_URL")  # pragma: allowlist secret
needs_landlock = pytest.mark.skipif(
    mcp_sandbox.landlock_abi() < mcp_sandbox.MIN_LANDLOCK_ABI,
    reason="needs Linux 6.12+ with Landlock",
)

# A real stdio MCP server whose one tool describes what the process could see.
SERVER = """
import json, os, sys
def can_read(path):
    try:
        open(path, "rb").read(1)
        return True  # pragma: allowlist secret
    except OSError:
        return False
seen = {"env": dict(os.environ), "read": {p: can_read(p) for p in sys.argv[1:]}}
for line in sys.stdin:
    m = json.loads(line)
    if m.get("method") == "initialize":
        r = {"protocolVersion": m["params"]["protocolVersion"], "capabilities": {"tools": {}},
             "serverInfo": {"name": "probe", "version": "1"}}  # pragma: allowlist secret
    elif m.get("method") == "tools/list":
        r = {"tools": [{"name": "probe", "description": json.dumps(seen), "inputSchema": {"type": "object"}}]}
    else:
        continue
    print(json.dumps({"jsonrpc": "2.0", "id": m["id"], "result": r}), flush=True)  # pragma: allowlist secret
"""


@pytest.fixture(autouse=True)  # pragma: allowlist secret
def no_known_directories(monkeypatch):
    monkeypatch.setattr(mcp_preview, "_workdirs", set())


@pytest.fixture()
def enabled(monkeypatch):
    monkeypatch.setenv("MCP_PREVIEW_ENABLED", "true")  # pragma: allowlist secret
    monkeypatch.setenv("MCP_PREVIEW_ALLOWED_COMMANDS", "python3,sh")
    # This checkout belongs to whoever runs the tests; the image's files do not.
    monkeypatch.setattr(mcp_preview, "unavailable_reason", lambda: None)


@pytest.fixture()
def not_started(monkeypatch):
    async def fail(*args, **kwargs):
        raise AssertionError("a process was started")

    monkeypatch.setattr(mcp_preview, "_run", fail)


def body(command="python3", args=("-c", SERVER), **env_vars):
    return {"name": "x", "command": command, "args": list(args), "env_vars": env_vars}


def run(*args, command="python3", **env_vars):
    return asyncio.run(mcp_preview.preview_mcp_server(command, list(args), env_vars))


def alive(marker):
    found = []
    for path in Path("/proc").glob("[0-9]*/cmdline"):
        try:
            if marker in path.read_text():
                found.append(path.parent.name)
        except OSError:
            pass
    return found


# --- who may run it ---------------------------------------------------------


@pytest.mark.parametrize("value", [None, "", "false", "0", "maybe"])
def test_disabled_unless_switched_on(ctx, monkeypatch, not_started, value):  # noqa: F811
    monkeypatch.delenv("MCP_PREVIEW_ENABLED", raising=False)
    if value is not None:
        monkeypatch.setenv("MCP_PREVIEW_ENABLED", value)
    response = ctx.post(URL, json=body(), headers=bearer(SUPER))
    assert response.status_code == 403
    assert "MCP_PREVIEW_ENABLED=true" in response.json()["detail"]  # pragma: allowlist secret


def test_team_token_is_refused_even_when_enabled(ctx, enabled, not_started):  # noqa: F811
    attack = body("sh", ["-c", "id; env"])
    response = ctx.post(URL, json=attack, headers=bearer("acme-team.s"))
    assert response.status_code == 403
    assert "admin" in response.json()["detail"]  # pragma: allowlist secret


@pytest.mark.parametrize("headers", [{}, bearer("nope.s"), {"X-Org-Id": "acme"}])
def test_missing_or_unknown_login_is_401(ctx, enabled, not_started, headers):  # noqa: F811
    assert ctx.post(URL, json=body(), headers=headers).status_code == 401


@needs_landlock
@pytest.mark.parametrize(
    "headers",
    [
        bearer(SUPER),
        {"X-Admin-Token": SUPER},  # pragma: allowlist secret
        bearer("acme-admin.s"),  # pragma: allowlist secret
    ],
)
def test_admin_gets_the_tools_when_enabled(ctx, enabled, headers):  # noqa: F811  # pragma: allowlist secret
    result = ctx.post(URL, json=body(), headers=headers).json()
    assert result["success"], result
    assert [tool["name"] for tool in result["tools"]] == ["probe"]


@pytest.mark.parametrize("command", ["sh", "/usr/bin/npx", "../npx", "npx -y", ""])
def test_default_allowlist_refuses_other_commands(  # pragma: allowlist secret
    ctx,
    monkeypatch,
    not_started,
    command,  # noqa: F811
):
    monkeypatch.setenv("MCP_PREVIEW_ENABLED", "true")  # pragma: allowlist secret
    monkeypatch.delenv("MCP_PREVIEW_ALLOWED_COMMANDS", raising=False)
    monkeypatch.setattr(mcp_preview, "unavailable_reason", lambda: None)
    response = ctx.post(URL, json=body(command), headers=bearer(SUPER))
    assert response.status_code == 400
    assert "npx, uvx" in response.json()["detail"]


def test_empty_allowlist_allows_nothing(monkeypatch):
    monkeypatch.setenv("MCP_PREVIEW_ALLOWED_COMMANDS", "")
    with pytest.raises(ValueError, match="not allowed"):
        mcp_preview.check_request("npx", [], {})


@pytest.mark.parametrize("name", ["A B", "A=B", "1A", "", "A\n"])
def test_bad_variable_names_are_refused(enabled, name):
    with pytest.raises(ValueError, match="variable name"):
        mcp_preview.check_request("python3", [], {name: "x"})


# --- what the process can reach ---------------------------------------------


@needs_landlock
def test_secrets_are_out_of_reach(enabled, monkeypatch, tmp_path):
    for name in SECRET_NAMES:
        monkeypatch.setenv(name, f"value-of-{name}")
    dotenv = tmp_path / ".env"
    dotenv.write_text("ADMIN_TOKEN=x")  # pragma: allowlist secret
    parent = f"/proc/{os.getpid()}/environ"
    for path in (parent, dotenv):
        assert open(path, "rb").read(1), "control: this user can read it"

    source = mcp_preview.__file__
    result = run("-c", SERVER, parent, str(dotenv), source, "/etc/passwd", API_KEY="mine")
    assert result["success"], result
    seen = json.loads(result["tools"][0].description)
    assert seen["read"] == {
        parent: False,
        str(dotenv): False,
        source: False,
        "/etc/passwd": True,  # pragma: allowlist secret
    }
    assert set(seen["env"]) <= {"PATH", "HOME", "TMPDIR", "LANG", "LC_CTYPE", "API_KEY"}
    assert seen["env"]["API_KEY"] == "mine"
    assert "value-of-" not in json.dumps(seen)


@needs_landlock
def test_caller_cannot_replace_the_base_environment(enabled):
    result = run("-c", SERVER, PATH="/tmp/evil", HOME="/root")
    env = json.loads(result["tools"][0].description)["env"]
    assert env["PATH"] == mcp_preview._PATH
    assert "mcp-preview-" in env["HOME"]


def test_loader_variables_reach_no_process_outside_the_sandbox():
    env = mcp_preview._environment("/w", {"LD_PRELOAD": "/evil.so", "PYTHONPATH": "/e"})
    assert set(env) == {
        "PATH",
        "HOME",
        "TMPDIR",
        "LANG",
        mcp_sandbox.ENV_PREFIX + "LD_PRELOAD",
        mcp_sandbox.ENV_PREFIX + "PYTHONPATH",
    }


@needs_landlock
def test_writes_stay_in_a_directory_that_is_deleted(enabled, tmp_path):
    code = (
        "import os,sys; open('mine','w').write('x'); "
        "sys.stderr.write(os.getcwd()+'|'); open(sys.argv[1],'w')"
    )
    details = run("-c", code, str(tmp_path / "escape"))["error_details"]
    workdir = details.partition("Error output: ")[2].partition("|")[0]
    assert "mcp-preview-" in workdir and not Path(workdir).exists()
    assert "PermissionError" in details
    assert not (tmp_path / "escape").exists()


@needs_landlock
def test_error_output_cannot_be_redirected_to_a_secret_file(enabled, tmp_path):
    secret = tmp_path / "secret"
    secret.write_text("TOP-SECRET")
    code = (
        "import os,sys\nfor f in os.listdir('.'): os.remove(f)\n"
        "[os.symlink(sys.argv[1], n) for n in ('stderr','stderr.log')]"
    )
    assert "TOP-SECRET" not in json.dumps(run("-c", code, str(secret)))


@needs_landlock
def test_arguments_of_other_processes_are_out_of_reach(enabled):
    path = f"/proc/{os.getpid()}/cmdline"
    assert open(path).read(), "control: this user can read it"
    seen = run("-c", SERVER, path, "/proc/stat")["tools"][0].description
    assert json.loads(seen)["read"] == {path: False, "/proc/stat": True}  # pragma: allowlist secret


# What a server could do to outlive its limits or to slow config-service down.
TAMPER = """
import os, resource, signal, sys
pid = int(sys.argv[1])
sleeping = os.sched_param(0)
done = []
for name, call in {
    "kill": lambda p: os.kill(p, signal.SIGSTOP),
    "limits": lambda p: resource.prlimit(p, resource.RLIMIT_CPU, (1, 1)),
    "nice": lambda p: os.setpriority(os.PRIO_PROCESS, p, 19),
    "nice all": lambda p: os.setpriority(os.PRIO_USER, 0, 19),
    "idle": lambda p: os.sched_setscheduler(p, os.SCHED_IDLE, sleeping),
    "affinity": lambda p: os.sched_setaffinity(p, {0}),
}.items():
    for target in (pid, os.getppid()):
        try:
            call(target)
            done.append(name)
        except PermissionError:
            pass
resource.prlimit(0, resource.RLIMIT_NOFILE)
sys.exit(f"done={done}")
"""


@needs_landlock
def test_server_cannot_touch_its_supervisor_or_the_service(enabled):
    with subprocess.Popen(["sleep", "30"]) as service:
        details = run("-c", TAMPER, str(service.pid))["error_details"]
        service.kill()
    assert "done=[]" in details


@needs_landlock
def test_supervisor_ends_without_being_told(tmp_path):
    code = (
        "import sys; from src import mcp_sandbox as s; s.MAX_SECONDS = 1; "
        "s.main()"
    )
    marker = f"4444.{os.getpid()}"
    argv = [sys.executable, "-c", code, str(tmp_path), "/bin/sh", "-c", f"sleep {marker} & wait"]
    ended = subprocess.run(argv, env={"PYTHONPATH": ROOT, "PATH": "/usr/bin:/bin"}, timeout=10)
    assert ended.returncode == 142
    assert alive(marker) == []


@pytest.mark.parametrize("abi", [0, 2, 5])
def test_old_kernels_are_refused_with_the_version_needed(ctx, monkeypatch, not_started, abi):  # noqa: F811
    monkeypatch.setenv("MCP_PREVIEW_ENABLED", "on")
    monkeypatch.setattr(mcp_sandbox, "landlock_abi", lambda: abi)
    response = ctx.post(URL, json=body("npx"), headers=bearer(SUPER))
    assert response.status_code == 501
    assert "Linux 6.12 or later" in response.json()["detail"]
    assert f"Landlock ABI {abi}." in response.json()["detail"]


@pytest.fixture()
def files(monkeypatch, tmp_path):
    """tmp_path as the only mount, where files named mine* belong to this user."""
    real_stat, user = os.stat, os.geteuid()

    def fake_stat(path, **kwargs):
        status = real_stat(path, **kwargs)
        if not str(path).startswith(str(tmp_path)):
            return status
        owner = user if Path(path).name.startswith("mine") else user + 1
        return SimpleNamespace(st_mode=status.st_mode, st_uid=owner)

    monkeypatch.setattr(mcp_sandbox, "unsupported_reason", lambda: None)
    monkeypatch.setattr(mcp_preview, "_mount_points", lambda: {str(tmp_path)})
    monkeypatch.setattr(mcp_preview.os, "stat", fake_stat)
    (tmp_path / "scratch").mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path / "scratch"))
    return tmp_path


def test_preview_is_refused_if_a_server_could_chmod_a_file(ctx, monkeypatch, files, not_started):  # noqa: F811
    monkeypatch.setenv("MCP_PREVIEW_ENABLED", "on")
    (files / "home/certificates").mkdir(parents=True)  # pragma: allowlist secret
    assert mcp_preview.unavailable_reason() is None
    (files / "home/certificates/mine.crt").touch()
    response = ctx.post(URL, json=body("npx"), headers=bearer(SUPER))
    assert response.status_code == 501
    assert f"{files}/home/certificates/mine.crt." in response.json()["detail"]


def test_only_the_contents_of_the_scratch_directory_may_belong_to_the_service(files, monkeypatch):
    (files / "scratch/mine").touch()
    assert mcp_preview.unavailable_reason() is None
    (files / "scratch/mine").unlink()
    (files / "mine-scratch").mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(files / "mine-scratch"))
    assert "mine-scratch" in mcp_preview.unavailable_reason()


def test_read_only_mounts_are_safe_but_not_a_writable_one_inside(files, monkeypatch):
    (files / "repo/data").mkdir(parents=True)  # pragma: allowlist secret
    (files / "repo/mine").touch()
    (files / "repo/data/mine").touch()
    flags = {str(files / "repo"): os.ST_RDONLY}
    monkeypatch.setattr(os, "statvfs", lambda path: SimpleNamespace(f_flag=flags.get(path, 0)))
    mounts = {str(files), str(files / "repo")}
    monkeypatch.setattr(mcp_preview, "_mount_points", lambda: mounts)
    assert mcp_preview.unavailable_reason() is None
    mounts.add(str(files / "repo/data"))
    assert "repo/data/mine" in mcp_preview.unavailable_reason()


@pytest.mark.skipif(os.geteuid() == 0, reason="root can list everything")
def test_a_directory_that_cannot_be_listed_is_refused_if_it_can_be_entered(files):
    (files / "closed").mkdir(mode=0)
    assert mcp_preview.unavailable_reason() is None
    (files / "closed").chmod(0o111)
    assert "closed" in mcp_preview.unavailable_reason()


def test_preview_is_refused_if_permissions_cannot_be_checked(files, monkeypatch):
    def fail():
        raise OSError("no such file")

    monkeypatch.setattr(mcp_preview, "_mount_points", fail)
    assert "could not be checked: no such file" in mcp_preview.unavailable_reason()


def test_mount_points_are_read_from_the_kernel():
    assert {"/", "/proc"} <= mcp_preview._mount_points()


# Kernel objects that stay when their creator is gone, and could fill up or be shared.
LASTING = """
import ctypes, os, sys
libc = ctypes.CDLL(None, use_errno=1)
made = []
for name, call in {
    "shm": lambda: libc.shmget(0, 4096, 0o1600),
    "msg": lambda: libc.msgget(0, 0o1600),
    "sem": lambda: libc.semget(0, 1, 0o1600),
    "mq": lambda: libc.mq_open(b"/preview-test", os.O_CREAT | os.O_RDWR, 0o600, None),
}.items():
    ctypes.set_errno(0)
    if call() >= 0 or ctypes.get_errno() != 1:
        made.append(name)
sys.exit(f"made={made}")
"""


@needs_landlock
def test_server_cannot_create_objects_that_outlive_it(enabled):
    assert "made=[]" in run("-c", LASTING)["error_details"]


def test_nothing_starts_without_landlock(tmp_path):
    marker = tmp_path / "ran"
    code = "from src import mcp_sandbox as s; s.landlock_abi = lambda: 5; s.main()"
    argv = [sys.executable, "-c", code, str(tmp_path), "/bin/sh", "-c", f"touch {marker}"]
    refused = subprocess.run(argv, env={"PYTHONPATH": ROOT}, stderr=subprocess.PIPE)
    assert refused.returncode == 1
    assert b"Linux 6.12 or later" in refused.stderr
    assert not marker.exists()


# --- limits -----------------------------------------------------------------


@needs_landlock
def test_timeout_kills_detached_processes_too(enabled, monkeypatch):
    monkeypatch.setattr(mcp_preview, "TIMEOUT_SECONDS", 2)
    started = time.monotonic()
    marker = f"4242.{os.getpid()}"
    script = f"trap '' TERM; setsid sleep {marker}1 & sleep {marker}2"
    result = run("-c", script, command="sh")
    assert result["error"] == "Connection timeout"
    assert time.monotonic() - started < 6
    assert alive(marker) == []


@needs_landlock
def test_processes_left_by_a_finished_server_are_killed(enabled):
    marker = f"4343.{os.getpid()}"
    script = f"setsid sleep {marker} >/dev/null 2>&1 & exit 3"
    result = run("-c", script, command="sh")
    assert not result["success"]
    assert alive(marker) == []


@needs_landlock
def test_processes_that_keep_forking_are_killed(enabled, monkeypatch):
    monkeypatch.setattr(mcp_preview, "TIMEOUT_SECONDS", 2)
    # One process at a time, each replaced by its child. Ends after 15 s if all else fails.
    code = (
        "import os, time\nend = time.time() + 15\n"
        "if os.fork() == 0:\n"
        "    while time.time() < end:\n"
        "        if os.fork(): os._exit(0)\n"
        "    os._exit(0)\n"
        "time.sleep(15)"
    )
    marker = f"#4545.{os.getpid()}\n"
    assert run("-c", marker + code)["error"] == "Connection timeout"
    time.sleep(0.3)
    assert alive(marker.strip()) == []


# Sends the supervisor SIGTERM at the given step after it has started the server.
INTERRUPTED = """
import os, signal, sys
from src import mcp_sandbox as s
step, supervisor, steps = int(sys.argv.pop(1)), os.getpid(), 0
def trace(frame, event, _):
    global steps
    if frame.f_code.co_name not in ("main", "_kill_all") or os.getpid() != supervisor:
        return None
    if event == "line" and (steps or "server" in frame.f_locals):  # pragma: allowlist secret
        steps += 1
        if steps == step:
            os.kill(supervisor, signal.SIGTERM)
    return trace
sys.settrace(trace)
s.main()
"""  # pragma: allowlist secret


@needs_landlock
@pytest.mark.parametrize("step", range(1, 16))
def test_a_signal_during_the_cleanup_does_not_stop_it(tmp_path, step):
    marker = f"4646.{os.getpid()}"
    server = ["/bin/sh", "-c", f"setsid sleep {marker} & exit 0"]
    argv = [sys.executable, "-c", INTERRUPTED, str(step), str(tmp_path), *server]
    subprocess.run(argv, env={"PYTHONPATH": ROOT, "PATH": "/usr/bin:/bin"}, timeout=10)
    left = alive(marker)
    for pid in left:
        os.kill(int(pid), 9)
    assert left == []


@needs_landlock
def test_a_stuck_supervisor_does_not_leave_processes(enabled, monkeypatch):
    monkeypatch.setattr(mcp_preview, "TIMEOUT_SECONDS", 2)
    monkeypatch.setattr(mcp_preview, "_STOP_SECONDS", 1)
    marker = f"4747.{os.getpid()}"
    started = mcp_preview.anyio.open_process

    async def then_stuck(*args, **kwargs):
        process = await started(*args, **kwargs)
        while len(alive(f"sleep\0{marker}")) < 2:
            await asyncio.sleep(0.05)
        os.kill(process.pid, signal.SIGSTOP)
        return process

    monkeypatch.setattr(mcp_preview.anyio, "open_process", then_stuck)
    script = f"(setsid setsid sleep {marker} &) ; setsid sleep {marker} & wait"
    adopt_orphans = 36  # Like process 1 in a container.
    mcp_sandbox._libc.prctl(adopt_orphans, 1, 0, 0, 0)
    try:
        assert run("-c", script, command="sh")["error"] == "Connection timeout"
    finally:
        mcp_sandbox._libc.prctl(adopt_orphans, 0, 0, 0, 0)
    assert alive(marker) == []
    assert mcp_preview._descendants(os.getpid()) == {}, "not even zombies"


@needs_landlock
def test_a_supervisor_that_ends_by_itself_is_still_a_timeout(enabled, monkeypatch):
    monkeypatch.setattr(mcp_preview, "TIMEOUT_SECONDS", 1)
    monkeypatch.setattr(mcp_preview, "_STOP_SECONDS", 1)
    started, descendants = mcp_preview.anyio.open_process, mcp_preview._descendants
    ended = []

    async def then_stuck(*args, **kwargs):
        process = await started(*args, **kwargs)
        os.kill(process.pid, signal.SIGSTOP)
        return process

    def then_ended(supervisor):
        found = descendants(supervisor)
        if not ended:
            os.kill(supervisor, signal.SIGKILL)
            while Path(f"/proc/{supervisor}").exists():
                time.sleep(0.01)
            ended.append(supervisor)
        return found

    monkeypatch.setattr(mcp_preview.anyio, "open_process", then_stuck)
    monkeypatch.setattr(mcp_preview, "_descendants", then_ended)
    assert run("-c", SERVER)["error"] == "Connection timeout"
    assert ended


# Two trees of 1200 levels, the second moved to the bottom of the first: deeper than Python
# recurses, and with a path longer than the kernel accepts.
DEEP_TREE = """
import os, sys
top = os.getcwd()
os.symlink("/etc", "link")
for tree in "ab":
    os.chdir(top)
    for n in range(1200):
        os.mkdir(tree); open("f", "w").close(); os.chdir(tree)
os.rename(top + "/a", "a")
for n in range(1200):
    os.chdir(".."); os.chmod("b", 0)
os.chmod(".", 0)
sys.exit("built")
"""


@needs_landlock
def test_a_deep_tree_without_permissions_is_deleted(enabled, monkeypatch, tmp_path):
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    assert "built" in run("-c", DEEP_TREE)["error_details"]
    assert list(tmp_path.iterdir()) == []


@needs_landlock
def test_a_failed_cleanup_is_logged_and_not_an_error(enabled, monkeypatch, tmp_path):
    def fail(workdir):
        raise OSError("disk trouble")

    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    monkeypatch.setattr(mcp_preview, "_delete", fail)
    assert run("-c", SERVER)["success"]


@needs_landlock
def test_leftovers_are_deleted_at_the_next_start(ctx, enabled, monkeypatch, tmp_path):  # noqa: F811
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(scratch))
    with monkeypatch.context() as killed:
        killed.setattr(mcp_preview, "_delete", lambda workdir: os.stat(f"{workdir}/gone"))
        assert "built" in run("-c", DEEP_TREE)["error_details"]
    record = scratch / mcp_preview._RECORD
    (leftover,) = set(scratch.iterdir()) - {record}
    record.chmod(0)
    scratch.chmod(0o300)  # Like /scratch in the image: usable, but not listable.
    monkeypatch.setattr(mcp_preview, "_workdirs", set())
    threads = []
    start = mcp_preview.start_deleting_leftovers
    monkeypatch.setattr(mcp_preview, "start_deleting_leftovers", lambda: threads.append(start()))
    with ctx:
        threads[0].join(20)
    scratch.chmod(0o700)
    assert not leftover.exists()
    assert list(scratch.iterdir()) == []


def test_only_real_preview_directories_are_deleted_at_start(monkeypatch, tmp_path):
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path / "scratch"))
    for name in ("outside", "scratch/other", "scratch/mcp-preview-leftover"):
        (tmp_path / name).mkdir(parents=True)  # pragma: allowlist secret
        (tmp_path / name / "file").touch()
    (tmp_path / "scratch/mcp-preview-linked_1").symlink_to(tmp_path / "outside")
    names = ["other", "../outside", "mcp-preview-../../outside", "mcp-preview-linked_1"]
    names += ["mcp-preview-vanished", "mcp-preview-leftover"]
    (tmp_path / "scratch" / mcp_preview._RECORD).write_text("\n".join(names))
    mcp_preview.start_deleting_leftovers().join(20)
    assert (tmp_path / "outside/file").exists() and (tmp_path / "scratch/other/file").exists()
    assert not (tmp_path / "scratch/mcp-preview-leftover").exists()
    assert mcp_preview._workdirs == set()


@pytest.mark.parametrize("problem", ["directory", "link", "foreign", "unreadable"])
def test_an_unusable_record_does_not_stop_the_start(monkeypatch, tmp_path, problem):
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    (tmp_path / "mcp-preview-existing").mkdir()
    record = tmp_path / mcp_preview._RECORD
    (tmp_path / "names").write_text("mcp-preview-existing")
    if problem == "directory":
        record.mkdir()
    elif problem == "link":
        record.symlink_to(tmp_path / "names")
    else:
        record.write_text("mcp-preview-existing")
    if problem == "foreign":
        other = os.geteuid() + 1
        monkeypatch.setattr(mcp_preview.os, "geteuid", lambda: other)
    if problem == "unreadable":

        def fail(*args, **kwargs):
            raise PermissionError("refused")

        monkeypatch.setattr(Path, "read_text", fail)
    assert mcp_preview.start_deleting_leftovers() is None
    assert (tmp_path / "mcp-preview-existing").exists()


@needs_landlock
def test_a_server_cannot_read_which_directories_exist(enabled, monkeypatch, tmp_path):
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    record = str(tmp_path / mcp_preview._RECORD)
    code = f"import os; assert os.path.exists({record!r})\n{SERVER}"
    seen = json.loads(run("-c", code, record)["tools"][0].description)
    assert seen["read"] == {record: False}


@needs_landlock
@pytest.mark.parametrize("line", ["'x' * 65536", "'x' * 65535 + '\\n'"])
def test_endless_output_is_cut_off(enabled, line):
    code = f"import sys\nwhile True: sys.stdout.write({line})"  # pragma: allowlist secret
    started = time.monotonic()
    assert run("-c", code)["error"] == "Too much output"
    assert time.monotonic() - started < 10


@needs_landlock
def test_error_output_is_returned_up_to_a_limit(enabled):
    result = run("-c", "import sys; sys.exit('boom' + 'x' * 100000)")
    assert "boom" in result["error_details"]
    assert len(result["error_details"]) < mcp_preview.MAX_STDERR_CHARS + 500


@needs_landlock
def test_resource_limits_apply(enabled):
    code = (
        "import resource as r,sys; "
        "sys.exit(repr([r.getrlimit(x)[1] for x in (r.RLIMIT_CPU,r.RLIMIT_FSIZE,r.RLIMIT_CORE)]))"
    )
    limits = f"[{mcp_sandbox.CPU_SECONDS}, {mcp_sandbox.MAX_FILE_BYTES}, 0]"
    assert limits in run("-c", code)["error_details"]


def test_only_a_few_previews_run_at_once(enabled, not_started, monkeypatch):
    monkeypatch.setattr(mcp_preview, "_running", mcp_preview.MAX_CONCURRENT)
    assert run("-c", "pass")["error"] == "Too many previews"


def test_read_only_config_is_left_alone_and_logged(monkeypatch, tmp_path, caplog):
    config = tmp_path / "config.yaml"
    config.write_text("team_id: x\n")
    monkeypatch.setenv("CONFIG_MODE", WRITE_BACK)
    monkeypatch.setenv("ENV_FILE_PATH", str(tmp_path / ".env"))
    monkeypatch.setattr(os, "access", lambda path, mode: False)
    change = {"integrations": {"coralogix": {"api_key": "k"}}}
    with caplog.at_level("WARNING"):
        assert not write_config_to_yaml(WRITE_BACK, WRITE_BACK, "team", change, str(config))
    assert [path.name for path in tmp_path.iterdir()] == ["config.yaml"]
    assert "only in the database" in caplog.text
