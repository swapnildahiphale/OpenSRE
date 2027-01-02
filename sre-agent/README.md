# OpenSRE - AI SRE Agent

AI-powered SRE agent for automated incident investigation using the Claude Agent SDK.

## Quick Start

```bash
cd sre-agent

# Setup
uv venv && source .venv/bin/activate
uv pip install -e .

# Configure
cp env.example .env
# Set ANTHROPIC_API_KEY in .env — no LiteLLM or OpenRouter required

# Run server (simple mode — Claude Agent SDK engine)
python server_simple.py
```

### Docker Compose (POC bring-up)

```bash
# From repo root
docker compose -f docker-compose.yml -f docker-compose.override.yml up sre-agent
```

## Agent Configuration

The agent supports rich configuration via config_service for team-specific behavior:

### Agent Config Fields

Each agent in your team config supports:

- **`enabled`** (bool): Whether this agent is active
- **`description`** (str): Routing hint the SDK uses to select this sub-agent
- **`prompt.system`** (str): Agent's system prompt defining its role and behavior
- **`tools.enabled`** (list): The only tools the agent may use (default `["*"]`, all; `[]` means none). Names ignore case and can end in `*`; `mcp__<server>` covers a whole server. Unknown names grant nothing and are logged <!-- pragma: allowlist secret -->
- **`tools.disabled`** (list): Tools the agent may not use, even if `enabled` lists them
- **`tools.<name>`** (bool): Short form of the two lists, which the web console writes. With only `false` entries, every other tool stays on
- **`model.name`** (str): Model to use for this agent, or `"inherit"` for the root model
- **`max_turns`** (int): Maximum conversation turns (prevents infinite loops)
- **`sub_agents`** (object): Allowed child agents `{agent_name: bool}` for routing enforcement
- **`skills`** (object): Per-agent skill enable/disable overrides

Tool settings are enforced on every call. A sub-agent, including the built-in ones
such as `general-purpose`, can use only the tools that its own settings and those of
every agent above it permit, so the root agent needs every tool that its sub-agents
need. A team-level `tools` map (`{"Bash": false}`) switches a tool off for all agents.

Only `model.name` is expressible through the Claude Agent SDK — sampling
parameters (`temperature`, `top_p`) and response limits (`max_tokens`) have
no SDK equivalent and are not configurable.

### Example Configuration

```json
{
  "agents": {
    "planner": {
      "enabled": true,
      "model": { "name": "inherit" },
      "max_turns": 50,
      "prompt": {
        "system": "You are an SRE investigator specialized in incident analysis..."
      },
      "tools": {
        "enabled": ["*"],
        "disabled": ["Write", "Edit"]
      },
      "sub_agents": { "kubernetes": true, "aws": true }
    },
    "kubernetes": {
      "enabled": true,
      "max_turns": 30,
      "description": "Use for pod crashes, deployments, resource issues",
      "prompt": {
        "system": "You are a Kubernetes specialist..."
      }
    },
    "log_analysis": {
      "enabled": true,
      "max_turns": 20,
      "description": "Use for analyzing application logs and error patterns",
      "prompt": {
        "system": "You are a log analysis specialist..."
      }
    }
  }
}
```

### Execution Limits

- **`max_turns`**: Prevents runaway sessions by capping tool-use turns (each thought+tool pair = 1 turn)
- When exceeded, investigation returns partial results with status="incomplete"
- Set per root agent in **Admin → Configuration → Agents** (config-service hierarchical merge; planner default is 50)
- **Not** an `.env` variable — `sre-agent` reads `max_turns` only from team config
- Wall-clock timeout: `AGENT_TIMEOUT_SECONDS` and simple-mode backstop `AGENT_TURN_TIMEOUT_GRACE_SECONDS` (`docker-compose.yml`, Helm `investigationTimeout`)

## API

### Authentication (simple mode)

`server_simple.py` requires credentials on all routes except `/health` and `/proxy/files/*`.

| Variable | Required | Purpose |
|----------|----------|---------|
| `INVESTIGATE_AUTH_TOKEN` | **Yes** | Shared service secret; bots and scripts use `Authorization: Bearer`. If unset, startup logs an error and protected routes return **503**. |
| Team token | UI / per-team API | Validated via config-service `/api/v1/auth/me`; scopes threads and memory. |
| `OPENSRE_TENANT_ID` / `OPENSRE_TEAM_ID` | Service token callers | Tenant fallback when using `INVESTIGATE_AUTH_TOKEN`. |

Optional: `SIMPLE_MODE_INVESTIGATE_RATE_LIMIT`, `SIMPLE_MODE_MEMORY_SEARCH_RATE_LIMIT`, `SIMPLE_MODE_MESSAGE_RATE_LIMIT`, `SIMPLE_MODE_RATE_LIMIT_WINDOW_SECONDS`, `SIMPLE_MODE_MAX_CONCURRENT_INVESTIGATIONS` (all per team), `SIMPLE_MODE_SINGLE_TEAM` (refuse every team but `OPENSRE_TENANT_ID` / `OPENSRE_TEAM_ID`), `AGENT_SESSION_IDLE_SECONDS` (end an idle session after this time, default 60), `ALLOWED_DOWNLOAD_HOSTS` (attachment hosts besides Slack's), `AGENT_TIMEOUT_SECONDS`, `AGENT_TURN_TIMEOUT_GRACE_SECONDS` (Helm `services.agent.simpleModeAuth.investigationTimeout`). <!-- pragma: allowlist secret -->

```bash
python ../config_service/scripts/issue_team_token.py --org-id pilot --team-node-id pilot
```

`thread_id` is 1-128 characters from `A-Z a-z 0-9 _ -`. The first team that uses one owns it, also after a restart.

### What the agent's shell can use

Each session has its own workspace (`/tmp/sessions/{team hash}/{thread_id}`) and environment (`session_scope.py`). The shell gets no credentials: the Claude CLI and the memory, knowledge-graph and remote-cluster skills call `session_api.py` on loopback with a token for that session. Integration credentials reach the shell only when listed in `AGENT_CHILD_ENV_ALLOW`, for example:

```bash
AGENT_CHILD_ENV_ALLOW=DATADOG_API_KEY,DATADOG_APP_KEY
```

All sessions share one OS user, so simple mode supports one team per deployment. See [SECURITY.md](../SECURITY.md#one-team-per-deployment).

### Untrusted content

Tool output, files and recalled memory reach the model labelled as untrusted data (`untrusted_content.py`), and `tool_policy.py` refuses the tools that the settings of the team, the agent or an agent above it switch off. The session loads its skills from the shipped copy (`skill_files.py`) and ignores `CLAUDE.md`, `.claude/settings.json`, `.mcp.json` and skills in the workspace. See [SECURITY.md](../SECURITY.md#untrusted-content) for what this does and does not prevent.

A new skill script needs no extra work: everything it prints is labelled. Code that puts stored or fetched text into a prompt itself must use `wrap_untrusted()`.

The CLI's own file attachments are off, including `@path` in prompts (`compaction_guard.py`, `escape_mentions()`) and plan files (`CLI_SETTINGS_FILE`). A prompt that starts with `/` is plain text unless it names an enabled skill (`escape_commands()`). `SendMessage` is off, because it reloads the history of a sub-agent from a file that the shell can change. Run `tests/test_attachments_cli.py` after every upgrade of `claude-agent-sdk`: it checks this with the real CLI.

### Simple Investigation

```bash
export TOKEN='team-token-or-INVESTIGATE_AUTH_TOKEN'
curl -X POST http://localhost:8001/investigate \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"prompt": "What files are in this directory?"}' \
  --no-buffer
```

Returns SSE stream of agent output.

## Architecture

### Local Development (simple mode)
```
Request → server_simple.py:8001 → agent.py (Claude Agent SDK) → Stream Results
                                        ↓
                               InteractiveAgentSession
                               (direct Anthropic API, ANTHROPIC_API_KEY)
```

The agent runs in-process via the Claude Agent SDK (`claude-agent-sdk`). LLM calls go directly to Anthropic — no LiteLLM proxy, no OpenRouter required.

### Sandbox mode (Kubernetes)

When `server.py` runs with sandbox isolation, investigations execute inside
ephemeral pods, reached only through the **sandbox router**. The agent and router
share two secrets that no sandbox ever receives:

| Secret | Used for |
|--------|----------|
| `INVESTIGATE_AUTH_TOKEN` | Callers → agent, and agent → router (32+ characters) |
| `SANDBOX_TOKEN_SECRET` | Deriving a separate credential for each sandbox (32+ characters) |

```mermaid
sequenceDiagram
    participant A as server.py
    participant R as sandbox-router
    participant S as sandbox_server.py :8888
    A->>R: Bearer INVESTIGATE_AUTH_TOKEN, X-Sandbox-ID, X-Sandbox-UID
    Note over R: check token, drop it, derive HMAC(namespace/sandbox/uid)
    R->>S: Bearer per-sandbox token
```

A sandbox's own token opens that sandbox only. The router, the agent API and every
other sandbox reject it with **403**. Its Envoy sidecar listens on loopback only.

Remote-cluster commands go through the router too, with a second token limited to the
sandbox's org. The warm pool has extra requirements, including a newer image than
`v1.2.8`: see "Warm pool" in `charts/opensre/README.md`.

See `sandbox-router/README.md`, `k8s/sandbox-networkpolicy.yaml`, and
`charts/opensre` values under `services.sandboxRouter`. For local router
hacking, set `ROUTER_LOCAL_PORT` so `SandboxManager` talks to a port-forwarded
router.

**When configuration is missing:**

- If `INVESTIGATE_AUTH_TOKEN` or `SANDBOX_TOKEN_SECRET` has fewer than 32 characters, both exit at startup.
- Without `SANDBOX_TOKEN_SECRET`, the agent (`server.py`) and router exit at startup.
- Without `INVESTIGATE_AUTH_TOKEN`, the router exits at startup and the agent API returns **503**.
- `OPENSRE_ALLOW_UNAUTH_LOCAL_DEV=1` lets the router start without <!-- pragma: allowlist secret -->
  `INVESTIGATE_AUTH_TOKEN` and then **accepts every request unauthenticated**. It has
  no effect on the agent API or on sandboxes. Never set it outside a workstation.

## Integrations

Integrations are implemented via **skills with Python scripts**, not MCP tools. This keeps the agent's context clean and enables progressive disclosure of knowledge.

### Available Integrations

| Integration | What It Provides | Environment Variables |
|-------------|------------------|----------------------|
| **Kubernetes** | Pod inspection, logs, events, resource status | `KUBECONFIG` (auto-detected) |
| **Coralogix** | Logs, metrics, traces, alerts (DataPrime queries) | `CORALOGIX_API_KEY`, `CORALOGIX_DOMAIN` |
| **AWS** | EC2, CloudWatch, ECS (planned) | `AWS_REGION`, `AWS_ACCESS_KEY_ID` |
| **Git** | Commit history, deployment correlation | Always available (uses local git) |

### How Integrations Work

Each integration is a skill containing:
- **SKILL.md** — methodology and reference documentation
- **scripts/** — Python scripts that call the actual APIs (Kubernetes, Coralogix, etc.)

When the agent needs to use an integration:
1. Reads the skill metadata (progressive disclosure)
2. Executes relevant Python scripts via Bash
3. Gets structured output without bloating context with tool descriptions

See `env.example` for all available integrations. In simple mode, also list the credentials in `AGENT_CHILD_ENV_ALLOW`.

## Skills

**52 skills** organized by category provide on-demand methodology and best practices:

| Category | Skills |
|----------|--------|
| **Observability** | Coralogix, Grafana, Elasticsearch, Datadog, Splunk, New Relic, Honeycomb, Jaeger, Sentry, Loki, VictoriaLogs, VictoriaMetrics, Amplitude |
| **Incidents & Alerts** | PagerDuty, Incident.io, Opsgenie, Blameless, FireHydrant |
| **Infrastructure** | Kubernetes, AWS, Docker, GCP, Azure, Neo4j |
| **Databases** | PostgreSQL, MySQL, Snowflake, BigQuery |
| **Streaming** | Kafka |
| **Platform** | Vercel, flagd (OpenFeature) |
| **Project & Docs** | GitLab, Jira, Linear, Notion, ClickUp, Sourcegraph, Google Docs |
| **Investigation** | Root cause analysis, observability methodology, metrics analysis, remediation, knowledge base (RAPTOR), incident comms |

Skills are automatically invoked when relevant to the task. Located in `.claude/skills/` directory. Skills can be filtered per-agent via config-service (see `docs/SKILLS_FILTERING.md`).

## Episodic Memory

The agent has episodic memory that stores and retrieves past investigation episodes:

- **During an investigation**: The agent searches past episodes and strategies with the `memory-search` skill. They are unverified hints: the agent confirms them with live evidence
- **Post-investigation**: LLM extracts structured episode metadata (summary, root cause, services, severity)
- **Strategy generation**: After 2+ similar episodes, LLM generates reusable investigation strategies

Memory is stored in PostgreSQL via config-service. See `docs/MEMORY_SYSTEM.md`.

Key files:
- `memory/integration.py` — memory enhancement and episode storage
- `memory/strategy_generator.py` — LLM-based strategy generation from episode patterns
- `memory/models.py` — episode data models
- `memory_service.py` — HTTP client for config-service memory API

## Service-to-service authentication

- **`INTERNAL_SERVICE_SECRET`** — required for config-service `/api/v1/internal/*` calls from `server_simple.py`. For one org's credentials the agent signs a short-lived token for that org with it (`internal_http.py`). Unset secrets log an error at startup and calls raise at runtime.
- **`INVESTIGATE_AUTH_TOKEN`** — required for `/investigate` and related routes on `server.py` / `server_simple.py`. Callers (teams-bot, orchestrator, slack-bot) must send `Authorization: Bearer <token>`. Unset token → **503** on those routes.
- **`SANDBOX_TOKEN_SECRET`** — required by `server.py` (sandbox mode) and sandbox-router; not used by `server_simple.py`.

The server removes both values, and the other platform secrets, from its own environment at startup (`runtime_secrets.py`), so commands the agent runs cannot read them, and it redacts their values from every event it streams. Code in this process reads them with `runtime_secrets.get_secret(name)`, not `os.environ`.

Generate with `openssl rand -hex 32`. Published defaults and `change-me` style values count as unset. See repo root `.env.example` and Helm `charts/opensre/README.md`. <!-- pragma: allowlist secret -->

## Agent Run Recording

Every investigation is recorded with full tool call traces:

- Run metadata (start time, prompt, agent config, status) stored in config-service
- Tool calls captured with input/output for each invocation
- TraceViewer in web UI shows expandable tool call timeline

## Key Files

- **agent.py** — `InteractiveAgentSession` — Claude Agent SDK engine
- **server_simple.py** — FastAPI server (port 8001), SSE streaming, simple mode entry point
- **server.py** — full server (multi-tenant, config-service integration)
- **config.py** — config-service client, skills filtering logic
- **memory/** — episodic memory system (integration, strategy generator, models)
- **memory_service.py** — HTTP client for config-service memory/episode API
- **tools/** — Neo4j semantic layer
- **pyproject.toml** — Python dependencies
- **Dockerfile** — container image
- **.claude/skills/** — 52 skills with methodology docs and scripts

## Features

- **Claude Agent SDK** — direct Anthropic API, no proxy layer required
- **Skills + Scripts Architecture** — context-efficient integrations via Python scripts
- **Episodic Memory** — learn from past investigations, strategy generation
- **Skills Filtering** — per-agent skill access control
- **Agent Run Recording** — full tool call traces for observability
- **Neo4j Knowledge Graph** — service topology and blast radius analysis
- **Laminar Tracing** — full observability and debugging
