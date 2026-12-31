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
  --from-literal=ADMIN_TOKEN='change-me' \
  --from-literal=TOKEN_PEPPER='change-me' \
  --from-literal=IMPERSONATION_JWT_SECRET='change-me' \
  --from-literal=ENCRYPTION_KEY="${ENCRYPTION_KEY}" \
  --from-literal=INTERNAL_SERVICE_SECRET="${INTERNAL_SECRET}" \
  --from-literal=ADMIN_AUTH_MODE=token \
  --from-literal=TEAM_AUTH_MODE=token
kubectl create secret generic opensre-sre-agent-env -n opensre \
  --from-literal=ANTHROPIC_API_KEY='sk-ant-...' \
  --from-literal=CONFIG_SERVICE_URL='http://opensre-config-service:8080' \
  --from-literal=INTERNAL_SERVICE_SECRET="${INTERNAL_SECRET}" \
  --from-literal=INVESTIGATE_AUTH_TOKEN="${INVESTIGATE_TOKEN}" \
  --from-literal=OPENSRE_TENANT_ID='pilot' \
  --from-literal=OPENSRE_TEAM_ID='pilot' \
  --from-literal=NEO4J_URI='bolt://opensre-neo4j:7687' \
  --from-literal=NEO4J_PASSWORD='change-me'
# opensre-web-ui-env is optional; the chart sets in-cluster service URLs by default.

helm upgrade --install opensre charts/opensre \
  -n opensre --create-namespace \
  -f charts/opensre/values.self-hosted-simple.yaml
```

## Required secrets

| Secret | Keys (representative) |
|--------|------------------------|
| `opensre-config-service-env` | `DATABASE_URL`, `ADMIN_TOKEN`, `TOKEN_PEPPER`, **`ENCRYPTION_KEY`**, **`INTERNAL_SERVICE_SECRET`**, `IMPERSONATION_JWT_SECRET`, `ADMIN_AUTH_MODE=token`, `TEAM_AUTH_MODE=token` (see example above) |
| `opensre-sre-agent-env` | `ANTHROPIC_API_KEY`, `CONFIG_SERVICE_URL`, **`INTERNAL_SERVICE_SECRET`**, **`INVESTIGATE_AUTH_TOKEN`** (required), `OPENSRE_TENANT_ID`, `OPENSRE_TEAM_ID`, graph bolt URI and password, `CLAUDE_CONFIG_DIR`, integration vars from `.env` |
| `opensre-teams-bot-env` | If `teamsBot` is enabled: same **`INVESTIGATE_AUTH_TOKEN`** and **`INTERNAL_SERVICE_SECRET`** as the agent |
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
| **Slack / Teams bots** | `INVESTIGATE_AUTH_TOKEN` on the bot Deployment (must match the agent). |
| **Scripts / curl** | `INVESTIGATE_AUTH_TOKEN` **or** a team token from config-service. |

Optional rate limits (chart values `services.agent.simpleModeAuth.rateLimits`, or env `SIMPLE_MODE_*`) apply to `POST /investigate` and `POST /memory/search`.

Investigation wall-clock limits (chart `services.agent.simpleModeAuth.investigationTimeout`, or env on the agent): **`AGENT_TIMEOUT_SECONDS`** ([REDACTED] 600) and **`AGENT_TURN_TIMEOUT_GRACE_SECONDS`** ([REDACTED] 30). The grace period is a simple-mode backstop: if a turn hangs past the primary timeout, the agent finalizes the config-service run as `timeout` and streams an error instead of leaving status `running`.

### Upgrading from an unauthenticated simple-mode build

Before upgrading the agent image or chart:

1. Add **`INVESTIGATE_AUTH_TOKEN`** to `opensre-sre-agent-env` (and to bot secrets if used).
2. Restart the agent. If the variable is missing, the process logs an error at startup and API callers receive **HTTP 503** with `"Service authentication is not configured"` (not an opaque 500).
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

## Upgrading / breaking change (internal service auth)

Before upgrading to a release that includes fail-closed internal auth:

1. Generate `INTERNAL_SERVICE_SECRET` and `INVESTIGATE_AUTH_TOKEN` (`openssl rand -hex 32`).
2. Add `INTERNAL_SERVICE_SECRET` to **config-service** and every caller (sre-agent, orchestrator, slack-bot, teams-bot env secrets, agent-runs cleanup CronJob source secret).
3. Add matching `INVESTIGATE_AUTH_TOKEN` to sre-agent and every component that calls `/investigate`.
4. Roll pods. If secrets are missing, **config-service** logs `INTERNAL_SERVICE_SECRET is not set` at startup and internal routes return **503**; **sre-agent** logs missing tokens and returns **503** on protected routes.

Internal credential reads require `X-Internal-Service` (the secret value) and `X-Org-Id` matching the path org.

## Neo4j backups (optional)

Community Neo4j has no online backup. The chart can run a nightly offline dump to S3 (`neo4j.backup.enabled`). The database is scaled to 0 for a few minutes. See `charts/opensre/values.examples/site-overlay.yaml.example` for the knobs. Restore is `neo4j-admin database load` against the data PVC using the same image; keep that procedure in the site runbook, not in public examples with real bucket names.
