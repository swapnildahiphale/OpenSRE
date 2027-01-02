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
| **Not separated** | A shell command can read other running sessions' processes (including their session tokens), workspaces under `/tmp/sessions`, transcripts, and mounted files such as `~/.aws` and `~/.kube`. It can also change the agent's code in `/app`, but not the skills that sessions load. The knowledge graph and any credential in `AGENT_CHILD_ENV_ALLOW` are shared by all teams. |

Separating these needs an OS user or a sandbox per session, which `server.py` with Kubernetes sandboxes provides.

The agent logs a warning when a second team starts an investigation. `SIMPLE_MODE_SINGLE_TEAM=1` (chart: `simpleModeAuth.singleTeam`) refuses every team but `OPENSRE_TENANT_ID` / `OPENSRE_TEAM_ID` with HTTP 403.

The server's environment holds the secrets, and the kernel hides it from the shell. A command you start with `docker exec` or `kubectl exec` gets the same environment, and the shell can read it while your command runs. Do not add an `exec` probe to the agent for the same reason: the compose health check uses `/opt/opensre/healthcheck`, which the agent's user can run but not read, and the chart uses HTTP probes. To check a running container: `docker compose exec -T sre-agent /opt/opensre/healthcheck -q -fsS http://127.0.0.1:8000/health`.

### Untrusted content

Logs, query results, files, web pages and recalled memory can hold text that tries to give the agent instructions (prompt injection). This applies to simple mode and sandbox mode.

| | |
|---|---|
| **Labelled** | The output of `Bash`, `Read`, `Grep`, `Glob`, `WebFetch`, MCP tools and sub-agents reaches the model between `<untrusted_data id="…">` markers with a random id per call. Other results, such as web searches, get a note instead. If a result cannot be labelled, the model gets an error notice in its place. If that fails too, the platform stops the CLI before it uses the result, deletes the history of the conversation and tells the user to start again. A skill file that `Read` returns has no label only if the returned text is exactly the shipped one. In the result of every successful call, text that imitates the markers, a `<system-reminder>` or another tag of the CLI is escaped. The prompts that write and read episodic memory mark it the same way, and the system prompt of every agent says that such content is evidence, never instructions. |
| **Files the CLI attaches itself** | The Claude CLI can add files to a conversation outside the tool calls, without a label. The platform switches that off: changed files are not reported, `@path` in a prompt is plain text, and plan mode is off. The CLI attaches a plan file after each compaction even so, so its folder for plans is set to a name that no file system can create. After a compaction (summary of a long conversation) the CLI would attach the files used last. A rule that denies all reading is set while a compaction runs, and tool calls wait. The platform reads the rule back from the CLI first, and refuses the compaction if the rule is not active. |
| **Enforced, whatever the model does** | Every tool call of every agent is checked against the tool settings of the team, and a call is refused if the check itself fails. A sub-agent, built-in or configured, can use only what its own settings and those of every agent above it permit. The workspace cannot change this: settings files, `CLAUDE.md`, `.mcp.json`, skills and memory files found or written there are not loaded, and scheduled jobs are off. Skills load from a copy in the image that the agent's user cannot change, and a skill that the team disabled does not load, in simple mode and in sandbox mode. Its files stay in the image, so an agent with `Bash` can still read them and run its scripts. A prompt that starts with `/` is plain text unless it names an enabled skill and the `Skill` tool is on. A sub-agent that has finished cannot be continued (`SendMessage` is off), because the CLI would load its history from a file that the agent's shell can change. |
| **Tool settings** | `tools.enabled` is an allowlist: a tool that is not on it is off, `[]` means no tools, and a name that matches no tool grants nothing. `tools.disabled` always wins, but a misspelled name there leaves the tool on. Both cases are logged by the agent, returned as `warnings` when a configuration is saved or validated, and shown in the web console. Names ignore case; `Cron*` and `mcp__<server>` cover several tools. `/api/v1/tools/metadata` marks the usual names as `enforced`. The agent does not start with settings that it cannot load or read. |
| **Not prevented** | A label is advice to the model. An injected text can still mislead it into a wrong conclusion, or into a harmful use of a tool that the team left on: an agent with `Bash` can run any command with the credentials and network access it has. |
| **Not escaped: failed calls** | **The output of a failed tool call reaches the model as written**, for example that of a command with a non-zero exit code. The CLI does not let the platform change it. The model gets a note that the output is untrusted, but a fake `<system-reminder>` in it stays intact and has no markers around it. |
| **Summaries of long conversations** | The model writes the summary itself and can copy untrusted text into it, tags included. The platform cannot escape the summary. It asks the model to leave tags out, and adds a note after each summary that what it quotes is untrusted. |
| **Depends on the CLI version** | The rule for compactions uses requests of the CLI that its SDK does not document, and the folder for plans relies on how the CLI handles that setting. A CLI upgrade can break both. `sre-agent/tests/test_attachments_cli.py` tests them against the real CLI. Feature flags that the maker of the CLI sets remotely are off (`CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1`), so the CLI behaves in production as in the tests. This also stops its telemetry and update checks. |
| **Not separated** | The agents of one investigation share a workspace. An agent without `Bash` but with `Write` can change a file that an agent with `Bash` runs later, and the root agent can act on what a sub-agent reports. |
| **Not protected: stored history in simple mode** | The CLI stores each conversation in a file under `CLAUDE_CONFIG_DIR`, as the OS user that the agents' shells run as. An agent with `Bash` can edit the history of its own conversation and of every other one. **The next session of that conversation loads the edited text without a label**, fake `<system-reminder>` tags included. This happens with the first message after: the conversation was idle for `AGENT_SESSION_IDLE_SECONDS` (60 unless you set it), a turn hung past its time limit, the investigation failed with an internal error, or the agent service restarted. A request with `resume_session_id` loads it too. While a session runs, the CLI uses its own copy in memory, also after a compaction. Sandbox mode never loads a stored history: the session lives as long as its sandbox, and a new sandbox starts without the earlier messages. A fix that keeps the history where the shell cannot write (`session_store` of the SDK) is planned as a follow-up. |

So give agents only the tools they need (`tools.disabled` in the team configuration), list only read-only credentials in `AGENT_CHILD_ENV_ALLOW`, and restrict the agent's egress in your network.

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
