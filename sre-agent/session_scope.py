"""What one simple-mode session may use: its workspace, environment and session token.

Every path and every variable of a session is derived from the org and team that the
server verified. The Claude CLI and the LLM's shell get no credential of the platform:
they reach the LLM, episodic memory and the knowledge graph through ``session_api``
with a token that dies with the session.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import secrets
import shutil
import signal
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, Optional

from runtime_secrets import (
    PLATFORM_SECRETS,
    forget_session_secret,
    register_session_secret,
)
from tool_policy import CLI_SETTINGS

logger = logging.getLogger(__name__)

SESSIONS_ROOT = Path("/tmp/sessions")
AGENT_PORT = 8000
SESSION_API_PREFIX = "/session"
_IMAGE_CLI_WRAPPER = Path("/opt/opensre/agent_cli.py")
_REPO_CLI_WRAPPER = Path(__file__).resolve().parent / "agent_cli.py"

# "/", "." and "%" would let two spellings name one workspace.
_THREAD_ID = re.compile(r"[A-Za-z0-9_-]{1,128}")
THREAD_ID_RULE = "thread_id must be 1-128 characters from A-Z, a-z, 0-9, '_' and '-'"

_ALLOWED_NAMES = frozenset(
    """
    PATH HOME USER LOGNAME SHELL LANG TZ TMPDIR TERM HOSTNAME VIRTUAL_ENV
    PYTHONPATH PYTHONUNBUFFERED PYTHONDONTWRITEBYTECODE
    SSL_CERT_FILE SSL_CERT_DIR REQUESTS_CA_BUNDLE CURL_CA_BUNDLE NODE_EXTRA_CA_CERTS
    HTTP_PROXY HTTPS_PROXY ALL_PROXY http_proxy https_proxy all_proxy
    API_TIMEOUT_MS MAX_THINKING_TOKENS CLAUDE_CODE_MAX_OUTPUT_TOKENS
    ENVIRONMENT CONFIG_SERVICE_URL WEB_UI_PUBLIC_BASE_URL K8S_GATEWAY_URL KUBECONFIG
    KUBERNETES_SERVICE_HOST KUBERNETES_SERVICE_PORT
    CREDENTIAL_PROXY_URL CREDENTIAL_RESOLVER_URL FLAGD_KEY RAPTOR_URL
    GH_HOST GOOGLE_APPLICATION_CREDENTIALS
    """.split()
)
# Settings of the skills (hosts, regions, project names). Credentials with these
# prefixes are withheld by _SECRET_LOOKING.
_ALLOWED_PREFIXES = tuple(
    """
    LC_ XDG_ CLAUDE_CODE_ BASH_ ANTHROPIC_
    AMPLITUDE_ ARGOCD_ AWS_ AZURE_ BIGQUERY_ BKT_ BLAMELESS_ CLICKUP_ CONFLUENCE_
    CORALOGIX_ DATADOG_ ELASTICSEARCH_ ES_ FIREHYDRANT_ FLAGD_ GCP_ GITHUB_ GITLAB_
    GOOGLE_ GRAFANA_ HONEYCOMB_ INCIDENTIO_ JAEGER_ JENKINS_ JIRA_ KAFKA_ LINEAR_ LOKI_
    MYSQL_ NEWRELIC_ NOTION_ OPSGENIE_ PAGERDUTY_ POSTGRES_ PROMETHEUS_ SENTRY_ SLACK_
    SNOWFLAKE_ SOURCEGRAPH_ SPLUNK_ VERCEL_ VICTORIALOGS_ VICTORIAMETRICS_
    """.split()
)
_SECRET_LOOKING = re.compile(
    r"SECRET|TOKEN|PASSW|PWD|PEPPER|CREDENTIAL|KEY|PRIVATE|WEBHOOK|DSN|COOKIE|HEADERS"
    r"|CONN(ECTION)?_?STR|_PAT$|_AUTH$|_PASS$",
    re.IGNORECASE,
)
# https://token@host, https://user:password@host, "…;AccountKey=…"
_CREDENTIAL_IN_VALUE = re.compile(
    r"://[^/?#\s]*@|(account_?key|access_?key|password|pwd|token|sig)=", re.IGNORECASE
)


def is_valid_thread_id(thread_id: str) -> bool:
    return _THREAD_ID.fullmatch(thread_id or "") is not None


def _tenant_dir_name(org_id: str, team_node_id: str) -> str:
    # A digest, because org and team IDs may contain "/" or "..".
    return hashlib.sha256(json.dumps([org_id, team_node_id]).encode()).hexdigest()[:32]


def workspace_path(org_id: str, team_node_id: str, thread_id: str) -> Path:
    if not is_valid_thread_id(thread_id):
        raise ValueError(THREAD_ID_RULE)
    return SESSIONS_ROOT / _tenant_dir_name(org_id, team_node_id) / thread_id


def _operator_allowed() -> frozenset[str]:
    """Integration credentials the operator hands to the agent's shell."""
    names = {
        name.strip()
        for name in os.getenv("AGENT_CHILD_ENV_ALLOW", "").split(",")
        if name.strip()
    }
    refused = names & PLATFORM_SECRETS
    if refused:
        logger.error(
            "AGENT_CHILD_ENV_ALLOW cannot expose platform secrets; ignored: %s",
            ", ".join(sorted(refused)),
        )
    return frozenset(names - PLATFORM_SECRETS)


def inherited_env_names() -> list[str]:
    """Server variables that a session's processes may see."""
    operator_allowed = _operator_allowed()

    def allowed(name: str, value: str) -> bool:
        if name in PLATFORM_SECRETS:
            return False
        if name in operator_allowed:
            return True  # pragma: allowlist secret
        if _CREDENTIAL_IN_VALUE.search(value):
            return False
        if name in _ALLOWED_NAMES:
            return True  # pragma: allowlist secret
        # A path to a mounted credential file is not the credential.
        looks_secret = _SECRET_LOOKING.search(name) and not os.path.isfile(value)
        return name.startswith(_ALLOWED_PREFIXES) and not looks_secret

    return sorted(name for name, value in os.environ.items() if allowed(name, value))


def log_withheld_credentials() -> None:
    """Tell the operator which integration credentials the agent will not have."""
    passed = frozenset(inherited_env_names())
    withheld = sorted(
        name
        for name, value in os.environ.items()
        if value
        and name.startswith(_ALLOWED_PREFIXES)
        and name not in passed | PLATFORM_SECRETS
    )
    if withheld:
        logger.warning(
            "Not passed to the agent's shell: %s. To give one to every team's "
            "investigations, list it in AGENT_CHILD_ENV_ALLOW",
            ", ".join(withheld),
        )


def cli_wrapper() -> Path:
    # /app is writable by the agent's shell; the image's own copy is not.
    return _IMAGE_CLI_WRAPPER if _IMAGE_CLI_WRAPPER.is_file() else _REPO_CLI_WRAPPER


def _find_claude_cli() -> str:
    import claude_agent_sdk

    bundled = Path(claude_agent_sdk.__file__).parent / "_bundled" / "claude"
    if bundled.is_file():
        return str(bundled)
    return shutil.which("claude") or ""


@dataclass(frozen=True)  # pragma: allowlist secret
class SessionScope:
    org_id: str
    team_node_id: str
    thread_id: str
    # Server-side only: used for config-service calls on behalf of this session.
    team_token: Optional[str] = field(default=None, repr=False)  # pragma: allowlist secret
    session_token: str = field(
        default_factory=lambda: secrets.token_urlsafe(32), repr=False  # pragma: allowlist secret
    )

    @property
    def workspace(self) -> Path:
        return workspace_path(self.org_id, self.team_node_id, self.thread_id)

    @property
    def claude_config_dir(self) -> Path:
        """Transcripts per team, so a session ID of another team resumes nothing."""
        root = os.getenv("CLAUDE_CONFIG_DIR", "/data/agent-sessions")
        return Path(root) / "teams" / _tenant_dir_name(self.org_id, self.team_node_id)

    def cli_env(self) -> Dict[str, str]:
        """What the SDK merges over the server's environment to start ``agent_cli.py``.

        The merge cannot remove a variable, so the ones the session may not have are
        blanked here and dropped by the wrapper. Any process of this user can read the
        wrapper's environment, so their values must not reach it.
        """
        base_url = f"http://127.0.0.1:{AGENT_PORT}{SESSION_API_PREFIX}"
        no_proxy = [
            os.getenv("NO_PROXY") or os.getenv("no_proxy") or "",
            "127.0.0.1",
            "localhost",  # pragma: allowlist secret
        ]
        env = {
            "OPENSRE_TENANT_ID": self.org_id,
            "OPENSRE_TEAM_ID": self.team_node_id,
            "TENANT_ID": self.org_id,
            "TEAM_ID": self.team_node_id,
            "OPENSRE_CORRELATION_ID": self.thread_id,
            "OPENSRE_SESSION_URL": base_url,
            "OPENSRE_SESSION_TOKEN": self.session_token,
            "ANTHROPIC_BASE_URL": f"{base_url}/llm",
            "ANTHROPIC_API_KEY": self.session_token,
            "CLAUDE_CONFIG_DIR": str(self.claude_config_dir),
            **CLI_SETTINGS,
            "NO_PROXY": ",".join(filter(None, no_proxy)),
        }
        env["no_proxy"] = env["NO_PROXY"]
        names = sorted(set(inherited_env_names()) | set(env))
        return {
            **{name: "" for name in os.environ if name not in names},
            **env,
            "OPENSRE_CHILD_ENV_NAMES": json.dumps(names),
            "OPENSRE_CLAUDE_CLI": _find_claude_cli(),
        }


_open_sessions: Dict[str, SessionScope] = {}


def open_session(scope: SessionScope) -> SessionScope:
    _open_sessions[scope.session_token] = scope
    register_session_secret(scope.session_token)
    if scope.team_token:
        register_session_secret(scope.team_token)
    return scope


def close_session(scope: SessionScope) -> None:
    _open_sessions.pop(scope.session_token, None)
    forget_session_secret(scope.session_token)
    still_used = {s.team_token for s in _open_sessions.values()}
    if scope.team_token and scope.team_token not in still_used:
        forget_session_secret(scope.team_token)


def kill_session_processes(session_token: str) -> None:
    """Kill what a closed session left running, for example with ``nohup``."""
    pids = set()
    for process in Path("/proc").glob("[0-9]*"):
        try:
            if session_token.encode() in (process / "environ").read_bytes():
                os.kill(int(process.name), signal.SIGKILL)
                pids.add(int(process.name))
        except OSError:
            continue
    # In the container this server is PID 1, so it has to reap them.
    deadline = time.monotonic() + 2
    while pids and time.monotonic() < deadline:
        for pid in list(pids):
            try:
                gone = os.waitpid(pid, os.WNOHANG)[0] == pid
            except ChildProcessError:
                gone = not Path(f"/proc/{pid}").exists()
            if gone:
                pids.discard(pid)
        time.sleep(0.01)


def find_session(session_token: str) -> Optional[SessionScope]:
    return _open_sessions.get(session_token)
