# Self-Hosted OpenSRE — Simple Mode on Kubernetes

Deploy OpenSRE in **simple mode** (`server_simple.py`) using the umbrella Helm chart and `values.self-hosted-simple.yaml`.

## Prerequisites

- `kubectl`, Helm 3
- Cluster with a default StorageClass (EBS CSI on EKS)
- Optional: Ingress controller (nginx, Apisix, or ALB)
- Container registry with pull access for your chosen image references (public Docker Hub defaults work out of the box)

Simple-mode image defaults (tag **v1.2.8**):

- `swapnildahiphale/opensre-sre-agent:v1.2.8`
- `swapnildahiphale/opensre-config-service:v1.2.8`
- `swapnildahiphale/opensre-web-ui:v1.2.8`
- `swapnildahiphale/opensre-teams-bot:v1.2.8` (chart service off unless you enable `teamsBot`)

Override only in a local `my-site.yaml` if you use a private registry.

## Sandbox router and isolation

This install profile runs **simple mode** (`server_simple.py`) with
`sandboxRouter.enabled: false` and `agent.sandbox.enabled: false`. Investigations
run in the agent pod, not in gVisor sandboxes, so no sandbox NetworkPolicy or
`SANDBOX_TOKEN_SECRET` is needed. `INVESTIGATE_AUTH_TOKEN` is still **required**: it
protects the agent API (see "Required secrets" below).

For isolated sandboxes, use a custom values overlay: enable `services.agent.sandbox`,
`services.sandboxRouter`, add `SANDBOX_TOKEN_SECRET` next to `INVESTIGATE_AUTH_TOKEN`
(in `opensre-sre-agent-env` for this profile, or the JWT secret with External Secrets),
and set `services.sandboxRouter.networkPolicy.enabled` only if your cluster supports
NetworkPolicy. Both secrets need 32+ characters. The `v1.2.8` images do **not** support
sandbox mode or the warm pool; use a newer release. See `charts/opensre/README.md`
(Sandbox mode).

## Quick install (generic)

```bash
helm dependency update charts/opensre

kubectl create namespace opensre

# Create secrets — see "Required secrets" table below for keys.
# Generate once: openssl rand -hex 32
INTERNAL_SECRET="$(openssl rand -hex 32)"
INVESTIGATE_TOKEN="$(openssl rand -hex 32)"
ENCRYPTION_KEY="$(python3 -c 'from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())')"

kubectl create secret generic opensre-config-service-env -n opensre \
  --from-literal=DATABASE_URL='postgresql://opensre:YOUR_PASSWORD@opensre-postgresql:5432/opensre' \
  --from-literal=TOKEN_PEPPER="$(openssl rand -hex 32)" \
  --from-literal=IMPERSONATION_JWT_SECRET="$(openssl rand -hex 32)" \
  --from-literal=ENCRYPTION_KEY="${ENCRYPTION_KEY}" \
  --from-literal=INTERNAL_SERVICE_SECRET="${INTERNAL_SECRET}" \
  --from-literal=ADMIN_AUTH_MODE=token \
  --from-literal=TEAM_AUTH_MODE=token \
  --from-literal=ADMIN_TOKEN="$(openssl rand -hex 32)"  # pragma: allowlist secret
kubectl create secret generic opensre-sre-agent-env -n opensre \
  --from-literal=ANTHROPIC_API_KEY='sk-ant-...' \
  --from-literal=INVESTIGATE_AUTH_TOKEN="${INVESTIGATE_TOKEN}" \
  --from-literal=OPENSRE_TENANT_ID='pilot' \
  --from-literal=OPENSRE_TEAM_ID='pilot' \
  --from-literal=NEO4J_URI='bolt://opensre-neo4j:7687' \
  --from-literal=NEO4J_PASSWORD='YOUR_NEO4J_PASSWORD'  # pragma: allowlist secret
# opensre-web-ui-env is optional; the chart sets in-cluster service URLs by default.

helm upgrade --install opensre charts/opensre \
  -n opensre --create-namespace \
  -f charts/opensre/values.self-hosted-simple.yaml
```

Read the console sign-in token back with: <!-- pragma: allowlist secret -->

```bash
kubectl get secret opensre-config-service-env -n opensre -o jsonpath='{.data.ADMIN_TOKEN}' | base64 -d  # pragma: allowlist secret
```

## Required secrets

Placeholder values such as `change-me`, and values published in this repository, are treated as unset.

| Secret | Keys (representative) |
|--------|------------------------|
| `opensre-config-service-env` | `DATABASE_URL`, `ADMIN_TOKEN`, `TOKEN_PEPPER`, **`ENCRYPTION_KEY`**, **`INTERNAL_SERVICE_SECRET`**, `IMPERSONATION_JWT_SECRET`, `ADMIN_AUTH_MODE=token`, `TEAM_AUTH_MODE=token` (see example above) |
| `opensre-sre-agent-env` | `ANTHROPIC_API_KEY`, **`INVESTIGATE_AUTH_TOKEN`** (required), `OPENSRE_TENANT_ID`, `OPENSRE_TEAM_ID`, graph bolt URI and password, `CLAUDE_CONFIG_DIR`, integration vars from `.env` |
| `opensre-teams-bot-env` | If `teamsBot` is enabled: the `TEAMS_*` app credentials. `INVESTIGATE_AUTH_TOKEN` comes from `opensre-sre-agent-env` (or `secrets.investigateAuth`), not from this Secret |
| `opensre-web-ui-env` | Optional; chart sets in-cluster service URLs |

Embedded Postgres password: set `postgresql.auth.password` in site overlay and use the same value in `DATABASE_URL`.

Embedded graph DB: set password in the site overlay; use the in-cluster bolt service from the chart.

## Database migrations (embedded Postgres)

`values.self-hosted-simple.yaml` sets `services.configService.migrations.hookEnabled: false` because Helm **hook Jobs** run before the Bitnami Postgres subchart is ready. Migrations instead run as an **initContainer** on config-service (`migrations.enabled: true`, the default).

For external RDS, use chart defaults (`hookEnabled: true`) — see the Migrations section in `charts/opensre/README.md`.

## Simple-mode API authentication

`server_simple.py` protects every route except `/health` and public file proxy paths.

| Caller | Credential |
|--------|------------|
| **Web UI** | Team token in `opensre_session_token` cookie (paste at Settings or `POST /api/session/login`). BFF forwards `Authorization: Bearer` to the agent. |
| **Slack / Teams bots** | `INVESTIGATE_AUTH_TOKEN`; the chart reads it from the same Secret as the agent. |
| **Scripts / curl** | `INVESTIGATE_AUTH_TOKEN` **or** a team token from config-service. |

Simple mode supports **one team per deployment**; [SECURITY.md](../SECURITY.md#one-team-per-deployment) lists what is and is not separated between teams. Set `services.agent.simpleModeAuth.singleTeam: true` to refuse every team but the one in `OPENSRE_TENANT_ID` / `OPENSRE_TEAM_ID` with **HTTP 403**. <!-- pragma: allowlist secret -->

Limits per team (chart values `services.agent.simpleModeAuth.rateLimits`, or env `SIMPLE_MODE_*`) apply to new and follow-up investigations, memory search and re-extraction, messages to a running investigation and answers, and to the number of running investigations. A refused request gets **HTTP 429** with `Retry-After`.

### Integration credentials

The agent's shell gets no credentials by default. List the variables your skills need in `services.agent.simpleModeAuth.shellEnvAllow` (env `AGENT_CHILD_ENV_ALLOW`); the agent logs the names it withholds at startup. Hosts, regions and project names are passed without listing. <!-- pragma: allowlist secret -->

### Upgrading to per-team isolation

1. Upgrade config-service first: it adds the `agent_threads` table. A new agent with an old config-service answers **HTTP 503** to investigations.
2. Set `shellEnvAllow`, then upgrade the agent. It re-keys episodes in Neo4j per team at startup. <!-- pragma: allowlist secret -->
3. Upgrade the Teams bot and the web UI. An older Teams bot gets **HTTP 400** for conversations whose ID is longer than 128 characters.

Threads keep their owner and their memory. A conversation from before the upgrade continues without the agent's earlier context.

Investigation wall-clock limits (chart `services.agent.simpleModeAuth.investigationTimeout`, or env on the agent): **`AGENT_TIMEOUT_SECONDS`** ([REDACTED] 600) and **`AGENT_TURN_TIMEOUT_GRACE_SECONDS`** ([REDACTED] 30). The grace period is a simple-mode backstop: if a turn hangs past the primary timeout, the agent finalizes the config-service run as `timeout` and streams an error instead of leaving status `running`.

### Upgrading to labelled untrusted content

No new setting or secret. Check these before you upgrade the agent:

1. **Tool settings are now enforced**, for every tool and every agent. Look at each `tools` setting in the team configuration:
   - `tools.enabled` is an allowlist. Add what the agent needs besides the obvious: `Skill` and `Bash` to use skills, `Agent` to start sub-agents.
   - A name that matches no tool, such as `docker_ps`, grants nothing. It used to switch every tool on, so **an agent whose list has only such names loses its tools**. The agent logs these names, and the web console shows them when you save. An empty list means no tools.
   - A misspelled name in `tools.disabled` leaves that tool on. Save the configuration once and read the warnings.
   - A sub-agent cannot use a tool that the agent above it may not use. A root agent that only delegates needs the tools of its sub-agents in its own list.
   - The tool switches on the configuration page of the web console now work. Look for tools that someone switched off there.
   - Teams that applied a template before this release have the old names in their configuration. Load the new templates into the database, which no service does by itself, and apply the template again, or remove `tools` from its agents:

     ```bash
     docker compose exec config-service python scripts/seed_templates.py --no-cleanup
     # Kubernetes
     kubectl exec deploy/opensre-config-service -- python scripts/seed_templates.py --no-cleanup
     ```

     Without `--no-cleanup` the script also deletes every template that is not in `config_service/templates`.
2. **The agent needs its configuration.** If config-service is down, or a `tools` setting has the wrong type, the investigation stops with an error instead of running with every tool on.
3. **Workspace settings no longer load.** If your image adds `CLAUDE.md`, `.claude/settings.json` or `.mcp.json`, move the instructions to the agent's prompt in the team configuration. Add your own skills to the image under both `/opt/opensre/.claude/skills` and `/app/.claude/skills`. The agent logs a warning about skills that are only in `/app`, because they do not load.
4. **Sub-agents run in the foreground**, and workflows, background commands and scheduled prompts are off. A message sent during an investigation is read after the running sub-agents finish. The agent cannot continue a sub-agent that has finished (`SendMessage` is off) and starts a new one instead.
5. **`@path` in a prompt no longer attaches the file.** Ask the agent to read the file instead. Plan mode is off too.
6. **Long tool output is shortened**, with a note after it: `Bash` at 29,000 characters, `Grep` at 19,000, others except `Read` at 49,000. Tool calls wait while a long conversation is summarized.
7. **A prompt that starts with `/` is plain text**, for example `/health returns 500`, which the CLI used to answer with "Unknown command". Only an enabled skill still works as a command (`/opensre:<skill>` or `/<skill>`), and only if the `Skill` tool is on. `/compact` and `/clear` no longer work: long conversations are summarized automatically, and a new conversation starts empty.
8. **A conversation can be reset.** If the agent can neither label nor withhold the output of a tool, it stops with "The output of a tool could not be marked as untrusted", and the next message starts without the earlier ones. The log of the agent shows the cause (`Could not withhold the output of …`).
9. **The Claude CLI sends no telemetry** and does not get remote feature flags or check for updates. The agent sets `CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC=1` itself, and a value in `.env` or the chart does not change it.
10. **Disabled skills are now off in sandbox mode too.** Check `skills.enabled` and `skills.disabled` of your teams: sandboxes ignored them before. `ENABLED_SKILLS` applies only where it is set, and sandboxes do not get it from the server.

### Upgrading from an unauthenticated simple-mode build

Before upgrading the agent image or chart:

1. Add **`INVESTIGATE_AUTH_TOKEN`** to `opensre-sre-agent-env`. The bots read it from there too.
2. Restart the agent. If the key is missing from the Secret, the pod does not start (`CreateContainerConfigError`). If it is a placeholder, the agent starts and answers **HTTP 503**.
3. Issue team tokens for the web UI (below) if operators still use token login.

## Seed org / team (first install)

```bash
kubectl -n opensre exec deploy/opensre-config-service -- \
  env SEED_ORG_ID=pilot SEED_TEAM_NODE_ID=default SEED_TEAM_NAME=Pilot \
  python scripts/seed_demo_data.py
```

Issue a team token (admin API):

```bash
curl -s -X POST "http://localhost:8080/api/v1/admin/orgs/pilot/teams/default/tokens" \
  -H "Authorization: Bearer $ADMIN_TOKEN" -H "Content-Type: application/json" \
  -d '{"label":"pilot"}'
```

(Port-forward config-service first if needed.)

## RBAC smoke test

```bash
kubectl auth can-i list pods \
  --as=system:serviceaccount:opensre:opensre-agent \
  -n otel-demo
```

## Port-forward (no DNS)

```bash
kubectl port-forward -n opensre svc/opensre-web-ui 3002:3000
# http://localhost:3002 — log in with team token via /api/session/login
```

## Enable Entra SSO (optional)

Keep `services.webUi.oidc.enabled: false`. The chart sets `WEB_UI_SSO_ORG_ID` from `global.configService.orgId` and `WEB_UI_PUBLIC_BASE_URL` from `ingress.host`.

1. Create a confidential **Web** Entra app with redirect `https://<ingress.host>/api/auth/callback` — see [`docs/SSO_SETUP.md`](SSO_SETUP.md).
2. Put `SSO_CLIENT_SECRET` in `opensre-config-service-env` (alongside `TOKEN_PEPPER`).
3. Sign in with the admin token → **Admin → SSO** → paste tenant / client id → allowed domains → enable.
4. Incognito: Continue with Microsoft Entra ID → `/team`. Token login remains.

Do not put the Entra client secret in the site overlay YAML.

## Site overlay

Copy the example overlay and fill in your registry, host, and namespace:

```bash
cp charts/opensre/values.examples/site-overlay.yaml.example my-site.yaml
# edit my-site.yaml — do not commit secrets to a public fork
```

```bash
helm upgrade --install opensre charts/opensre \
  -n opensre --create-namespace \
  -f charts/opensre/values.self-hosted-simple.yaml \
  -f my-site.yaml
```

Company-specific overlays (hosts, IRSA, extra skills images) belong in a private overlay repo, not in this tree.

## Upgrading / breaking change (service and tenant auth)

Before upgrading, check the two Secrets. Changing one key with `kubectl patch` keeps the rest.

| Key | Secret | Notes |
|-----|--------|-------|
| `INTERNAL_SERVICE_SECRET` | `opensre-config-service-env` | `openssl rand -hex 32`. The chart gives this value to the agent and the other callers |
| `INVESTIGATE_AUTH_TOKEN` | `opensre-sre-agent-env` | `openssl rand -hex 32`. The bots read it from here |
| `ENCRYPTION_KEY` | `opensre-config-service-env` | Fernet key. **Keep the current one if you have it**: credentials saved with another key can no longer be read until you save them again; see [After an `ENCRYPTION_KEY` change](#after-an-encryption_key-change) |
| `ADMIN_TOKEN`, `TOKEN_PEPPER`, `IMPERSONATION_JWT_SECRET` | `opensre-config-service-env` | Replace them if they are still `change-me`, as an earlier version of this page showed. A new `TOKEN_PEPPER` invalidates every team and org token, so issue new ones | <!-- pragma: allowlist secret -->

1. Update the Secrets.
2. Upgrade config-service first, then the agent and web UI, then anything else that calls config-service. Use images built from the same release: an older agent identifies its team with headers only, which config-service now refuses with 401.
3. Check the pods.

What a missing value looks like:

| Problem | Result |
|---------|--------|
| `INTERNAL_SERVICE_SECRET` or `INVESTIGATE_AUTH_TOKEN` key missing from its Secret | Pods that reference it stay in `CreateContainerConfigError`. config-service itself starts, and its internal routes return **503** |
| Value is a placeholder | The pod starts, logs which secret to replace, and the affected routes return **503** |
| `ENCRYPTION_KEY` missing or not a Fernet key | config-service starts. Reading or saving an encrypted credential returns **503** |
| `ENCRYPTION_KEY` changed | Credentials saved with the old key cannot be read; see below |
| External Secrets on, but no contract provides a secret | `helm template` / `helm upgrade` fails with the name of the secret |

### After an `ENCRYPTION_KEY` change

There is no re-encryption tool. Restore the old key, or enter each credential again:

| Credential | Until then | Enter it again with |
|------------|------------|---------------------|
| Integration | Reading it returns **503**. The integration list and the org health page show `error` | `PUT /api/v1/admin/orgs/{org_id}/integrations/{id}` with the full `config` | <!-- pragma: allowlist secret -->
| Slack app (`client_id`, `client_secret`, `signing_secret`) | Reading the app returns **503**. The app list names the lost values in `unreadable` | `PATCH /api/v1/internal/slack/apps/{slug}` with all three |
| Slack workspace (bot and user token) | Finding the installation returns **503**. So does the config of a team in a `slack-<workspace>` org that has no bot token of its own | Reinstall the Slack app in the workspace, or `POST /api/v1/internal/slack/installations` |
| GitHub installation (webhook secret) | Everything else about the installation still works; no route returns the secret | `POST /api/v1/internal/github/installations` with `webhook_secret` |

Integration values in a team's config (the config editor) are not encrypted with this key and are not affected.

Callers read one org's credentials with a signed, short-lived token (see `config_service/README.md`). Set `services.configService.requireSignedCredentialReads: true` to refuse the raw shared secret there. The agent supports this; leave it off while a caller that sends the raw secret still reads credentials. <!-- pragma: allowlist secret -->

## Neo4j backups (optional)

Community Neo4j has no online backup. The chart can run a nightly offline dump to S3 (`neo4j.backup.enabled`). The database is scaled to 0 for a few minutes. See `charts/opensre/values.examples/site-overlay.yaml.example` for the knobs. Restore is `neo4j-admin database load` against the data PVC using the same image; keep that procedure in the site runbook, not in public examples with real bucket names.
