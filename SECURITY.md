# Security Policy

## Supported Versions

We release security updates for the following versions:

| Version | Supported          |
| ------- | ------------------ |
| main    | :white_check_mark: |
| Latest release | :white_check_mark: |
| Older releases | :x: |

We strongly recommend running the latest version of OpenSRE.

## Reporting a Vulnerability

**Please do not report security vulnerabilities through public GitHub issues.**

Instead, please report them via one of these methods:

### 1. GitHub Security Advisories (Preferred)

Report security vulnerabilities privately through GitHub:

1. Go to the [Security tab](https://github.com/swapnildahiphale/OpenSRE/security)
2. Click "Report a vulnerability"
3. Fill out the advisory form with details

### 2. Email

Send details to **swapnil@opensre.in** with:

- Type of vulnerability (RCE, injection, XSS, etc.)
- Affected component(s)
- Steps to reproduce
- Potential impact
- Suggested fix (if any)

### What to Expect

- **Acknowledgment**: Within 24 hours
- **Initial assessment**: Within 3 business days
- **Regular updates**: At least every 7 days until resolved
- **Disclosure timeline**: Coordinated disclosure after patch is available

We follow responsible disclosure practices and will credit reporters (unless you prefer to remain anonymous).

## Scope

### In Scope

Security issues in:

- **OpenSRE core** (agent, orchestrator, config-service)
- **Web console** (authentication, authorization, XSS, CSRF)
- **API endpoints** (injection, authentication bypass)
- **Slack bot** (command injection, unauthorized access)
- **Integrations** (credential leakage, SSRF)
- **Deployment configs** (Kubernetes, Docker)
- **Dependencies** (critical CVEs in direct dependencies)

### Out of Scope

- Social engineering attacks
- Physical attacks
- Attacks requiring MITM on local network
- DoS/DDoS attacks
- Issues in third-party services (Slack, AWS, etc.)
- Issues only exploitable with admin access
- Theoretical vulnerabilities without proof of concept
- Brute force attacks without additional vulnerability

## Simple-Mode / Local-Dev Security Posture

> **⚠️ Simple-mode is for local development only.**

`sre-agent/server_simple.py` (default via `make dev` / Docker image CMD) runs the agent in one container, without Kubernetes sandboxes, and with **no TLS and no request-body size caps** by design. This is intentional for a single-developer laptop workflow where the compose stack is not exposed beyond `localhost`. <!-- pragma: allowlist secret -->

### What this means

| Property | Simple-mode behaviour | Production expectation |
|---|---|---|
| Transport | Cleartext HTTP (port 8000) | TLS terminated at reverse proxy / ingress |
| Rate limiting | Per team and per process, in memory (`SIMPLE_MODE_*`); refused tokens per client address (a valid token is never blocked) | Also at the reverse proxy / ingress (e.g. nginx `limit_req`, Caddy, AWS ALB) |
| Request body cap | None | Reverse proxy `client_max_body_size` / ALB max payload |
| Concurrency | 10 running investigations per team (`SIMPLE_MODE_MAX_CONCURRENT_INVESTIGATIONS`) | Reverse proxy worker limits / API gateway throttling |
| Process isolation | One OS user for all sessions (no sandbox) | `server.py` + Kubernetes sandboxes |
| Tenancy | **One team per deployment** | `server.py` + Kubernetes sandboxes |

### One team per deployment

The LLM runs shell commands, and a prompt or a log line it reads can steer them. Simple mode limits what those commands reach, but every session runs as the same OS user, so do not let teams that must not see each other's data share a simple-mode deployment.

| | |
|---|---|
| **Enforced per team** | API access, threads (owner stored in config-service), workspaces, transcripts, episodic memory, rate limits. The identity comes from the verified login, never from the request. |
| **Kept from the agent's shell** | The LLM key, database passwords, service secrets and team tokens. The shell gets a token for its own session that works only from inside the container and only until the session ends: after a hung turn, or `AGENT_SESSION_IDLE_SECONDS` (60) without a message. Commands for remote clusters go through the agent server, which checks that the cluster belongs to the session's org. Integration credentials are withheld unless listed in `AGENT_CHILD_ENV_ALLOW`. |
| **Not separated** | A shell command can read other running sessions' processes (including their session tokens), workspaces under `/tmp/sessions`, transcripts, and mounted files such as `~/.aws` and `~/.kube`. It can also change the agent's code in `/app`. The knowledge graph and any credential in `AGENT_CHILD_ENV_ALLOW` are shared by all teams. |

Separating these needs an OS user or a sandbox per session, which `server.py` with Kubernetes sandboxes provides.

The agent logs a warning when a second team starts an investigation. `SIMPLE_MODE_SINGLE_TEAM=1` (chart: `simpleModeAuth.singleTeam`) refuses every team but `OPENSRE_TENANT_ID` / `OPENSRE_TEAM_ID` with HTTP 403.

The server's environment holds the secrets, and the kernel hides it from the shell. A command you start with `docker exec` or `kubectl exec` gets the same environment, and the shell can read it while your command runs. Do not add an `exec` probe to the agent for the same reason: the compose health check uses `/opt/opensre/healthcheck`, which the agent's user can run but not read, and the chart uses HTTP probes. To check a running container: `docker compose exec -T sre-agent /opt/opensre/healthcheck -q -fsS http://127.0.0.1:8000/health`.

### Recommended setup for self-hosters

If you expose OpenSRE on a network (VM, VPS, cloud instance), follow these steps:

1. **Keep the ports on loopback** — `docker-compose.yml` publishes every port on `127.0.0.1`. Do not override that with `"8001:8000"`, which listens on all interfaces; put a reverse proxy in front instead.

2. **Terminate TLS at a reverse proxy** (nginx, Caddy, Traefik, AWS ALB, GCP Load Balancer, etc.) — do **not** run simple-mode directly on a public port. Simple-mode has no built-in TLS support.

3. **Add body-size caps and per-IP rate limits at the proxy layer** — the built-in limits are per team and reset when the process restarts. See the [Hardening Checklist](#hardening-checklist) below.

4. **Prefer `server.py` (Kubernetes sandbox mode) for any shared / production deployment** — it provides process isolation that simple-mode intentionally omits.

---

## Hardening Checklist

Use this checklist before exposing any OpenSRE deployment beyond a personal laptop.

### TLS at the ingress

- [ ] A valid TLS certificate is provisioned (Let's Encrypt / cert-manager / ACM).
- [ ] HTTP → HTTPS redirect is enforced.
- [ ] TLS 1.2+ only; TLS 1.0 and 1.1 disabled.
- [ ] `Strict-Transport-Security` (HSTS) header set (min `max-age=31536000`).

### Rate limiting

- [ ] Per-IP request rate limited at the reverse proxy / API gateway (e.g. nginx `limit_req_zone`, Caddy `rate_limit`, AWS WAF rate-based rules).
- [ ] `/investigate` (POST) limited (built in per team: `SIMPLE_MODE_INVESTIGATE_RATE_LIMIT`) more aggressively than read endpoints, as each call triggers an LLM completion.
- [ ] Burst allowance tuned so legitimate interactive use is not impacted.

### Request body size caps

- [ ] Reverse proxy `client_max_body_size` (nginx) or equivalent set to a reasonable limit (e.g. 10 MB for file attachments), as simple-mode does not enforce in-app body size limits.

### Concurrency limits at the edge

- [ ] Maximum concurrent connections / workers configured at the proxy (e.g. nginx `worker_connections`, ALB target group connection limits).
- [ ] Gunicorn / Uvicorn worker count tuned to available CPU, not left at default.
- [ ] Long-running SSE streams accounted for in connection-limit calculations.

### Authentication & network controls

- [ ] **`INTERNAL_SERVICE_SECRET`** set on config-service and every caller of `/api/v1/internal/*` (`X-Internal-Service` header). Generate with `openssl rand -hex 32`.
- [ ] **`INVESTIGATE_AUTH_TOKEN`** set on sre-agent and callers of `/investigate` (orchestrator, slack-bot, teams-bot). Must match the agent value. In sandbox mode the agent and router refuse to start with fewer than 32 characters.
- [ ] **`INTERNAL_CREDENTIALS_REQUIRE_SIGNED_TOKEN=1`** set on config-service once every caller that reads integration credentials sends signed service tokens (see [Service-to-service auth](config_service/README.md#service-to-service-auth-apiv1internal)). Until then, anyone holding `INTERNAL_SERVICE_SECRET` can read any org's credentials.
- [ ] No secret is a value published in this repository or a `change-me` style placeholder. The services refuse them with HTTP 503. `make dev` generates secrets for the local stack. <!-- pragma: allowlist secret -->
- [ ] Sandbox mode only: **`SANDBOX_TOKEN_SECRET`** set on sre-agent and sandbox-router, 32+ characters and different from `INVESTIGATE_AUTH_TOKEN`. Neither value may be added to a sandbox pod; each sandbox gets its own derived credential.
- [ ] Sandbox mode only: a NetworkPolicy controller enforces the sandbox ingress policies, and `services.agent.sandbox.directK8s` stays `false`. When it is on, sandboxes get a Kubernetes token: give it no access to the sandbox namespace. Reading `secrets` there exposes every sandbox's JWT, team token and credentials (and the warm pool's `SANDBOX_TOKEN_SECRET`), and `pods/exec` or creating pods is equivalent.
- [ ] Sandbox mode only: the sandbox namespace holds one Secret per direct sandbox (label `component=sandbox-credentials`). Limit who can read Secrets there, and enable encryption at rest for them. Run agent-sandbox v0.1.1 or a later supported version: v0.1.0 leaves these Secrets behind when a sandbox expires.
- [ ] config-service is newer than `v1.2.8`, or the [MCP preview route is blocked](#mcp-server-preview).
- [ ] `MCP_PREVIEW_ENABLED` is unset or `false` on config-service, unless you need it and have read [MCP server preview](#mcp-server-preview).
- [ ] `OPENSRE_ALLOW_UNAUTH_LOCAL_DEV` is unset everywhere outside developer workstations. <!-- pragma: allowlist secret -->
- [ ] Sandbox mode with k8s-gateway: sandboxes never get `INTERNAL_SERVICE_SECRET`. They reach the gateway through sandbox-router with a token limited to their own org for 24 hours; deleting the sandbox does not revoke it. The gateway itself must check `X-Internal-Service` and that the `cluster_id` belongs to the org.
- [ ] Agent port (8001/8000) not published to `0.0.0.0`; all traffic enters via the proxy.
- [ ] Firewall / security group allows only the proxy's IP range to reach the agent.
- [ ] SSO / OIDC enabled for multi-user deployments (see [docs/SSO_SETUP.md](docs/SSO_SETUP.md)).

### Monitoring

- [ ] Access logs from the proxy shipped to a SIEM or log aggregator.
- [ ] Anomalous request rates / 4xx spikes trigger an alert.
- [ ] Agent audit logs (all tool calls) reviewed periodically.

---

## Security Best Practices

When deploying OpenSRE:

### Secrets Management

- **Never commit secrets** to version control
- Use **secrets proxy** in production (see [deployment guide](docs/DEPLOYMENT.md))
- Rotate credentials regularly
- Use separate credentials for dev/staging/prod

### Network Security

- Deploy behind a firewall
- Use TLS for all external communications
- Restrict API access to authorized networks
- Enable audit logging

### Authentication & Authorization

- Enable SSO/OIDC for production deployments
- Use role-based access control (RBAC)
- Review team permissions regularly
- Enable approval workflows for critical changes

### Agent Sandboxing

- Use **Claude Sandbox** in production (isolated Kubernetes namespaces)
- Limit agent permissions to minimum required
- Monitor agent actions via audit logs
- Review tool usage patterns

### Updates & Monitoring

- Subscribe to security announcements (watch this repo)
- Update OpenSRE regularly
- Monitor dependency vulnerabilities (Dependabot enabled)
- Review audit logs for suspicious activity

## Known Security Considerations

### Agent Tool Execution

OpenSRE agents execute commands against your infrastructure (kubectl, AWS CLI, etc.). This is by design for incident response.

**Mitigations:**
- Tools run in isolated sandboxes
- Secrets never touch the agent (injected by proxy)
- Approval workflows for critical operations
- Full audit trail of all actions

### MCP server preview

"Preview Tools" in the web console (`POST /api/v1/team/mcp-servers/preview`) starts an MCP server inside config-service and lists its tools. The caller chooses the command, so **whoever may use it can run code in that container**.

**The controls below need a config-service release newer than `v1.2.8`** (one that contains `config_service/src/mcp_sandbox.py`). `v1.2.8` and older have none of them: preview is always on, `MCP_PREVIEW_ENABLED` is ignored, and any team token can run commands and read config-service's secrets. If you run one of these, upgrade or [block the route](docs/SELF_HOSTED_SIMPLE_INSTALL.md#mcp-server-preview-optional) now.

| Control | Behaviour |
|---|---|
| Off by default | HTTP 403 until `MCP_PREVIEW_ENABLED=true` (Helm: `services.configService.mcpPreview.enabled`) |  <!-- pragma: allowlist secret -->
| Who | `ADMIN_TOKEN`, an org admin token, or an OIDC admin. A team login gets 403, and the console says so |  <!-- pragma: allowlist secret -->
| Command | A bare name from `MCP_PREVIEW_ALLOWED_COMMANDS` (default `npx,uvx`), looked up in the system directories. No shell |  <!-- pragma: allowlist secret -->
| Environment | `PATH`, `HOME`, `TMPDIR`, `LANG` and the variables in the request. Nothing from config-service |
| Reading and writing files | Landlock: read system directories (`/usr`, `/etc`, `/lib`, ...) and a few machine-wide `/proc` files, write one temporary directory that is deleted afterwards, or at the next start if config-service was killed. The contents of `/repo/.env`, `/app` and Kubernetes service account tokens cannot be read or changed |
| Permissions, owners and times of files | Landlock does not cover `chmod`, `chown` and `utime`, so file ownership does: only the owner can change permissions, owners or set a chosen time. Setting the current time (plain `touch`) needs only write permission, so on directories that every user can write to, such as `/tmp` and `/scratch`, it works and changes the timestamp of the directory, nothing else. The service user (`appuser`) owns nothing in the image, not even its home directory, where the PostgreSQL client looks for certificates. Docker Compose mounts the repo and `config_service/config` read-only while preview is on. Before each preview, config-service checks every writable mount. If the service user owns anything there, outside the directory for temporary files, preview answers 501 and names the path |
| Other processes | Landlock signal scope and a seccomp filter: no signals to config-service, to other previews or to the process that enforces the limits, and no change to their limits or priority. Their environment and arguments cannot be read |
| Shared memory, semaphores, message queues, kernel keyrings | Refused by the seccomp filter (System V, POSIX queues, `keyctl`), because they would stay after the server is killed. POSIX shared memory is a file in `/dev/shm`, which Landlock refuses |
| Limits | 30 seconds to list the tools, 1 MB of output, 60 seconds of CPU per process, 256 MB per file, 2 previews at a time. Then every process the server started is killed, also one that detached itself |
| Number of processes | Docker Compose: 512, shared with config-service (`pids_limit`). Kubernetes: a pod cannot set this, so set `podPidsLimit` in the kubelet configuration |

What `appuser` can still write to in the image, apart from `/proc`, `/sys` and devices:

| Path | Why a preview cannot misuse it |
|---|---|
| `/scratch` (`TMPDIR`) | Temporary files only; nothing is configured or loaded from it. Owned by root, so its permissions are fixed. Each preview can write only its own directory. `appuser` may not list `/scratch`, so a preview cannot find the directory of another one |
| `/tmp`, `/var/tmp`, `/run/lock`, `/dev/shm`, `/dev/mqueue` | Writable for every user, owned by root and empty; config-service does not use them. Landlock refuses writing to them, the seccomp filter refuses message queues, and only root can change their permissions. A preview can update the timestamp of these directories and of `/scratch` |

It needs **Linux 6.12 or later with Landlock enabled** (Landlock ABI 6), on x86-64 or arm64. On older kernels a server could stop the process that enforces the limits and keep running. There, nothing is started: preview answers 501 and names the kernel it needs and the one it found.

**The command allowlist is not a sandbox.** `npx` and `uvx` download and run any package, and `npx -c` runs shell code. The list keeps out tools you did not intend; Landlock and the clean environment are what protect the secrets. Adding `python3`, `node` or `sh` saves the download step for someone with an admin login, and allows servers that are already installed.  <!-- pragma: allowlist secret -->

**What it does not stop:** the process has config-service's network access, so it can reach the internet, other services in the cluster and, where nothing blocks it, the cloud metadata address. Memory and total disk use are limited only by the container, and Docker Compose sets no limit for either. A server that uses up the processes or memory of the container disturbs config-service until the preview ends. Deleting a very large number of files can keep the request open beyond the 30 seconds. Restrict egress with a NetworkPolicy, or keep preview off and add servers without it: the console saves them without a tool list.

**Pass API keys as environment variables, not as arguments.** Previews cannot see each other's arguments, but anyone who can list processes on the host or in the container can.

**Docker Compose with `CONFIG_MODE` set:** console edits to integrations, prompts, skills and the model are normally written back to `.env` and `config_service/config/`. While preview is on, those mounts are read-only. The edits work until config-service restarts and are then lost; the log says the file `is read-only, so this change is only in the database`.

The Preview Tools button is on a team page, which an `ADMIN_TOKEN` or org admin token login cannot open. Those admins call the API; see [config_service/README.md](config_service/README.md#mcp-server-preview).  <!-- pragma: allowlist secret -->

Saved MCP servers are configuration only. No OpenSRE service starts them.

### LLM Prompt Injection

Like all LLM-powered tools, OpenSRE may be susceptible to prompt injection attacks.

**Mitigations:**
- Input validation and sanitization
- Separate system and user contexts
- Tool-specific safety checks
- Human approval for destructive operations

### Data Privacy

Agents may access sensitive data (logs, metrics, code).

**Mitigations:**
- On-premise deployment option (full data control)
- Configurable data retention policies
- Audit logs for data access
- RBAC for sensitive integrations

## Security Features

OpenSRE includes security features for production:

- **SOC 2 compliant** infrastructure (managed deployments)
- **End-to-end encryption** for data in transit
- **Secrets proxy** (credentials never touch agents)
- **Audit logging** (all actions tracked)
- **RBAC** (role-based access control)
- **SSO/OIDC** support
- **Approval workflows** for critical changes
- **Isolated sandboxes** (Kubernetes namespaces per agent)

See [Enterprise Ready](README.md#enterprise-ready) for details.

## Vulnerability Disclosure Policy

When we receive a security report:

1. **Confirmation**: We confirm the vulnerability
2. **Patch development**: We develop and test a fix
3. **Coordinated disclosure**: We coordinate with the reporter on disclosure timeline
4. **Release**: We release a patch and security advisory
5. **Public disclosure**: We publicly disclose the issue (typically 90 days after patch)

We credit security researchers in:
- Security advisories
- Release notes
- Public acknowledgments (if desired)

## Security Hall of Fame

We recognize security researchers who help keep OpenSRE secure:

<!-- This section will be updated as we receive security reports -->

*No security issues reported yet. Be the first!*

## Contact

- **Security issues**: swapnil@opensre.in
- **General questions**: swapnil@opensre.in
- **Community**: [Slack](https://join.slack.com/t/opensre/shared_invite/zt-3ojlxvs46-xuEJEplqBHPlymxtzQi8KQ) | [Discussions](https://github.com/swapnildahiphale/OpenSRE/discussions)

## Learn More

- [Deployment Guide](docs/DEPLOYMENT.md) — production deployment best practices
- [Architecture](docs/ARCHITECTURE.md) — system design and security architecture
- [Enterprise Ready](README.md#enterprise-ready) — advanced security features
