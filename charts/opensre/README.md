# `charts/opensre/` — OpenSRE on Kubernetes (EKS)

This is the **umbrella Helm chart** for deploying OpenSRE services into an AWS EKS cluster.

## Assumptions (AWS + EKS)

- Ingress: **AWS Load Balancer Controller (ALB)**
- Secrets: **External Secrets Operator (ESO)** syncing from **AWS Secrets Manager**
- Database: external **Postgres** (typically RDS). Apps read `DATABASE_URL` from a Kubernetes Secret.

## Secrets contract (required)

This chart expects these Kubernetes Secrets (typically created by ESO):

- **Database URL**
  - Secret: `opensre-database-url`
  - Key: `DATABASE_URL`
- **Config service**
  - Secret: `opensre-config-service`
  - Keys: `ADMIN_TOKEN`, `TOKEN_PEPPER`, `IMPERSONATION_JWT_SECRET`
- **Column encryption** (integration credentials at rest)
  - Secret: `opensre-config-encryption` (synced via `externalSecrets.contract.encryptionKey`)
  - Key: `ENCRYPTION_KEY` — Fernet key from `config_service/scripts/generate-encryption-key.py`
- **Agent**
  - Secret: `opensre-openai`
  - Key: `api_key`
- **Service-to-service auth** (required)
  - Secret: `opensre-jwt-secret` (synced via `externalSecrets.contract.jwtSecret`)
  - Keys:
    - `INTERNAL_SERVICE_SECRET` — sent as `X-Internal-Service` on `config-service` `/api/v1/internal/*`
    - `INVESTIGATE_AUTH_TOKEN` — bearer token for `sre-agent` `/investigate` (shared with orchestrator, slack-bot, teams-bot)
    - `JWT_SECRET` — sandbox credential injection (unchanged)

Self-hosted (`externalSecrets.enabled: false`): put `INTERNAL_SERVICE_SECRET` and `ENCRYPTION_KEY` in `opensre-config-service-env`, and both `INTERNAL_SERVICE_SECRET` + `INVESTIGATE_AUTH_TOKEN` in `opensre-sre-agent-env` (see `docs/SELF_HOSTED_SIMPLE_INSTALL.md`). The agent-runs cleanup CronJob reads `INTERNAL_SERVICE_SECRET` from `opensre-config-service-env` in that profile.

Generate values with `openssl rand -hex 32`. Credential reads on internal routes also require `X-Org-Id` to match the path org.

Optional (single-tenant/dev):
- **Agent team token**
  - Set `services.agent.staticTeamToken.enabled=true` and point it at a K8s Secret containing `OPENSRE_TEAM_TOKEN`.

### Simple-mode agent authentication (`server_simple.py`)

Required for the self-hosted-simple profile and any deploy whose agent command is `server_simple.py`:

| Env | Where | Notes |
|-----|--------|------|
| `INVESTIGATE_AUTH_TOKEN` | Agent (**required**), slack-bot, teams-bot, orchestrator (if enabled) | Same value everywhere. ESO: `externalSecrets.contract.jwtSecret` (+ optional `investigateAuthTokenRemoteRefKey`). Self-hosted: key on `opensre-sre-agent-env`. |
| `SIMPLE_MODE_*_RATE_LIMIT` | Agent only | From `services.agent.simpleModeAuth.rateLimits` in values (rendered by the chart). |
| `AGENT_TIMEOUT_SECONDS` | Agent | Wall-clock turn cap (`services.agent.simpleModeAuth.investigationTimeout.agentTimeoutSeconds`, [REDACTED] 600). |
| `AGENT_TURN_TIMEOUT_GRACE_SECONDS` | Agent | Extra simple-mode backstop after that cap so hung streams finalize the run (`investigationTimeout.turnTimeoutGraceSeconds`, [REDACTED] 30). |
| Team token | Web UI session | Issued by config-service; not stored in Helm values. |

If `INVESTIGATE_AUTH_TOKEN` is missing on the agent, startup logs an error and clients get **HTTP 503** (`Service authentication is not configured`).

Configure the AWS Secrets Manager keys under `externalSecrets.contract.*` in `values.yaml`.

## Web UI / Agent runs

For enterprise safety, the recommended flow is:
- `web_ui` calls `orchestrator` (admin-authenticated)
- `orchestrator` mints a **short-lived team impersonation token** server-side (JWT)
- `orchestrator` calls the `agent` with `X-OpenSRE-Team-Token`

This avoids exposing team tokens to browsers.

The web-ui Deployment sets `OPENSRE_VERSION` from the chart `appVersion` (shown on Settings → About); if you override the image tag without updating `appVersion`, About will still display the chart version.

## Admin auth (OIDC-first) + RBAC

OpenSRE supports **OIDC JWTs** for admin auth (recommended for enterprise). The `config_service` is the source of truth for admin permissions via `GET /api/v1/auth/me`.

### Configure OIDC for config_service

Set these in `values.yaml`:

- `services.configService.adminAuthMode`: `oidc` or `both`
- `services.configService.oidc.enabled`: `true`
- `services.configService.oidc.issuer`, `audience`, `jwksUrl` (or `jwksJson` for dev)
- `services.configService.oidc.adminGroup`: the group that qualifies as an admin

### Configure admin RBAC (group → permissions)

`config_service` returns a `permissions[]` list for admins. Orchestrator enforces **endpoint-scoped permissions** (and can optionally require `admin:*`).

- **Defaults**:
  - `services.configService.adminPermissionsDefault: "admin:*"` (backwards-compatible superuser)
  - `services.configService.adminGroupPermissionsJson: "{}"`

Example:

```yaml
services:
  configService:
    adminAuthMode: oidc
    oidc:
      enabled: true
      issuer: "https://your-issuer/"
      audience: "opensre"
      jwksUrl: "https://your-issuer/.well-known/jwks.json"
      adminGroup: "opensre-admins"
    adminPermissionsDefault: "admin:read"
    adminGroupPermissionsJson: >
      {"opensre-admins":["admin:*"],
       "opensre-provisioners":["admin:provision","admin:provision:read"],
       "opensre-operators":["admin:agent:run"]}

  orchestrator:
    requireAdminStar: false
    requiredPermissions:
      provisionTeam: admin:provision
      provisionRead: admin:provision:read
      agentRun: admin:agent:run
```

### Web UI OIDC login (PKCE — optional)

The `web_ui` also supports an **OIDC Authorization Code + PKCE** login flow. That path is **not** Microsoft Entra confidential-Web SSO.

For Entra **Web** apps (client secret, no PKCE), use **Admin → SSO** instead and keep `services.webUi.oidc.enabled: false`. See `docs/SSO_SETUP.md`.

If you do use the PKCE path:

- `services.webUi.cookieSecure: true` (when served over HTTPS)
- `services.webUi.oidc.enabled: true`
- `services.webUi.oidc.publicBaseUrl`: external https URL for the UI (used to compute callback URL)
- `services.webUi.oidc.authorizationEndpoint`, `tokenEndpoint`, `clientId`
- `services.webUi.oidc.clientSecret.secretName/secretKey`: points to a K8s Secret (recommended via ESO)

### Web console Entra SSO (Admin form)

Self-hosted Entra login for the team console:

- Chart already sets `WEB_UI_SSO_ORG_ID` from `global.configService.orgId` and `WEB_UI_PUBLIC_BASE_URL` from `ingress.host` (or `oidc.publicBaseUrl` if you set one) on **web-ui**, **teams-bot** (Teams “View in OpenSRE” run links), and **sre-agent** (Jira investigation links)
- Paste tenant / client id in **Admin → SSO**. Do not put them in values files
- Put `SSO_CLIENT_SECRET` and `TOKEN_PEPPER` in the config-service secret
- Keep `services.webUi.oidc.enabled: false`

Full steps: `docs/SSO_SETUP.md`.

### Impersonation JWT hardening knobs

`config_service` mints short-lived impersonation JWTs and (by default) validates them by signature + expiry.

- **Audience**: the chart sets `IMPERSONATION_JWT_AUDIENCE=opensre-agent-runtime` to scope these tokens to the agent runtime.
- **Optional DB allowlist**: you can enable DB-backed JTI tracking / allowlist by setting:
  - `IMPERSONATION_JTI_DB_LOGGING=1` (record `jti` rows at mint-time)
  - `IMPERSONATION_JTI_DB_REQUIRE=1` (require that `jti` exists during verification)

## Migrations

Config-service schema migrations can run in two ways (controlled by `services.configService.migrations`):

| Knob | Default | What it does |
|------|---------|----------------|
| `hookEnabled` | `true` | Pre-install/pre-upgrade **Helm hook Job** (`opensre-config-service-migrate` in `templates/migrations.yaml`) |
| `enabled` | `true` | **initContainer** on the config-service Deployment (`alembic upgrade head` before the app starts) |

**External database (RDS, etc.):** keep defaults — the hook Job runs before deploy; the initContainer is redundant but harmless (idempotent).

**Embedded Postgres** (`postgresql.enabled: true`, e.g. `values.self-hosted-simple.yaml`): set `hookEnabled: false`. Hook Jobs run before subchart pods exist, so migrations would fail; the initContainer runs when config-service starts, after Postgres is up.

Other migration hook Jobs (when those services are enabled):

- `opensre-orchestrator-migrate`: `python -m opensre_orchestrator.db_migrate`
- `opensre-ai-pipeline-migrate`: `python scripts/db_migrate.py`

All migration steps are **idempotent** and safe to re-run.

## Install

```bash
helm upgrade --install opensre charts/opensre \
  -n opensre --create-namespace \
  -f charts/opensre/values.self-hosted-simple.yaml
```

### Self-hosted profile (recommended)

See `charts/opensre/values.self-hosted-simple.yaml` for the supported public self-hosted profile (simple mode with embedded Postgres/Neo4j; Docker Hub image pins for v1.2.8). Full walkthrough: `docs/SELF_HOSTED_SIMPLE_INSTALL.md`.

### Site overlay (hosts, TLS, private registry)

Copy `charts/opensre/values.examples/site-overlay.yaml.example` and merge with the self-hosted profile:

```bash
cp charts/opensre/values.examples/site-overlay.yaml.example my-site.yaml
# edit my-site.yaml — do not commit secrets to a public fork

helm upgrade --install opensre charts/opensre \
  -n opensre --create-namespace \
  -f charts/opensre/values.self-hosted-simple.yaml \
  -f my-site.yaml
```

## Sandbox mode (gVisor / agent-sandbox)

When `services.agent.sandbox.enabled: true`, the agent creates isolated sandbox
pods and talks to them through the **sandbox router**. Enable the router and
wire the shared service token:

| Value | Purpose |
|-------|---------|
| `services.sandboxRouter.enabled` | Deploy `sandbox-router-svc` |
| `services.sandboxRouter.networkPolicy.enabled` | Ingress policies: agent → router → sandboxes. Set `false` if the cluster has no NetworkPolicy controller |
| `services.agent.sandbox.namespace` | Namespace for sandbox pods (router `SANDBOX_NAMESPACE` defaults to this) |
| `externalSecrets.contract.jwtSecret.investigateAuthTokenKey` | K8s secret key for `INVESTIGATE_AUTH_TOKEN` (sync via ESO or create manually) |

The agent Deployment receives `INVESTIGATE_AUTH_TOKEN` when
`externalSecrets.enabled` and sandbox mode are on (same secret as orchestrator /
slack-bot). Render check:

```bash
helm template opensre charts/opensre \
  -f charts/opensre/values.examples/sandbox-router-test.yaml \
  --set global.configService.url=http://opensre-config-service:8080 \
  --set externalSecrets.enabled=true
```

Self-hosted **simple mode** (`values.self-hosted-simple.yaml`) keeps
`sandboxRouter.enabled: false` and `agent.sandbox.enabled: false` — no router or
NetworkPolicy resources are rendered.

**Credential resolver and credential proxy** are required for full sandbox pods
(Envoy sidecar, per-integration credentials). Those container images and Helm
templates are not shipped in this repository today. The chart and examples still
reference them when sandbox mode is enabled; you must supply your own builds or
registry images before production use. Until then, treat sandbox mode as
opt-in only — base chart values and self-hosted simple mode leave the router
and agent sandbox flags off unless you turn them on.

For in-cluster Kind tests without a real credential stack, see `test-infra/kind/`
(stub services and overlay values; not a supported production layout).

## Production hardening knobs

This chart supports:
- **resources**: per-service CPU/memory requests+limits under `services.<svc>.resources`
- **livenessProbe**: per-service liveness probes under `services.<svc>.livenessProbe`
- **PDB**: per-service PodDisruptionBudget under `services.<svc>.pdb`
- **HPA**: per-service HorizontalPodAutoscaler under `services.<svc>.hpa`


