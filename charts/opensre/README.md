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
    - `INTERNAL_SERVICE_SECRET` — authenticates callers of `config-service` `/api/v1/internal/*` (agent, orchestrator, slack-bot, k8s-gateway, cleanup CronJob)
    - `INVESTIGATE_AUTH_TOKEN` — bearer token for `sre-agent` `/investigate` (shared with orchestrator, slack-bot, teams-bot)
    - `JWT_SECRET` — sandbox credential injection (unchanged)
    - `SANDBOX_TOKEN_SECRET` — sandbox mode only; key for per-sandbox credentials (agent and sandbox-router)

Self-hosted (`externalSecrets.enabled: false`): put `INTERNAL_SERVICE_SECRET` and `ENCRYPTION_KEY` in `opensre-config-service-env`, and `INVESTIGATE_AUTH_TOKEN` in `opensre-sre-agent-env` (see `docs/SELF_HOSTED_SIMPLE_INSTALL.md`). Every pod that needs one of them reads it from there.

Generate values with `openssl rand -hex 32`. Placeholders such as `change-me` are treated as unset.

The render fails when a pod would reference a secret that has no source:

| `externalSecrets.enabled` | Source | Fails when |
|---|---|---|
| `true` | `externalSecrets.contract.jwtSecret` and `.encryptionKey` | A contract is disabled or its remote key is empty. `ENCRYPTION_KEY` may instead come from your own Secret named in `services.configService.encryptionKey` | <!-- pragma: allowlist secret -->
| `false` | Secrets named under `secrets.*` (`contract.*` is ignored) | `secrets.configServiceEnv` or `secrets.sreAgentEnv` is empty |

`helm lint` does not report these; use `helm template`.

`services.configService.requireSignedCredentialReads: true` makes config-service refuse the raw shared secret on credential reads; turn it on once every caller sends signed service tokens (`config_service/README.md`). <!-- pragma: allowlist secret -->

**MCP server preview** is off, if the config-service image is newer than `v1.2.8`. **`v1.2.8` and older ignore the settings below and let any team token run commands in the pod**: upgrade, or [block the route](../../docs/SELF_HOSTED_SIMPLE_INSTALL.md#mcp-server-preview-optional) now. `services.configService.mcpPreview.enabled: true` lets admins start MCP servers inside the config-service pod; `mcpPreview.allowedCommands` (default `npx,uvx`) limits which commands. It needs no secret, so External Secrets does not change. The chart always sets `MCP_PREVIEW_ENABLED` and `MCP_PREVIEW_ALLOWED_COMMANDS`, so the same keys in `opensre-config-service-env` have no effect. Nodes need Linux 6.12 or later with Landlock; on older nodes preview answers 501 and starts nothing. It does the same if user 1000 owns a file on a writable volume you add to the pod, so mount extra files read-only. A pod cannot limit its own number of processes, so set `podPidsLimit` in the kubelet configuration. Read [MCP server preview](../../SECURITY.md#mcp-server-preview) first.  <!-- pragma: allowlist secret -->

**k8s-gateway**: `/api/v1/internal/k8s-clusters/*` now requires `X-Internal-Service`. The chart passes `INTERNAL_SERVICE_SECRET` to the gateway, but the gateway image must be a version that sends it.

Optional (single-tenant/dev):
- **Agent team token**
  - Set `services.agent.staticTeamToken.enabled=true` and point it at a K8s Secret containing `OPENSRE_TEAM_TOKEN`.

### Simple-mode agent authentication (`server_simple.py`)

Required for the self-hosted-simple profile and any deploy whose agent command is `server_simple.py`:

| Env | Where | Notes |
|-----|--------|------|
| `INVESTIGATE_AUTH_TOKEN` | Agent (**required**), slack-bot, teams-bot, orchestrator (if enabled) | Same value everywhere. ESO: `externalSecrets.contract.jwtSecret` (+ optional `investigateAuthTokenRemoteRefKey`). Self-hosted: key on `opensre-sre-agent-env`. |
| `SIMPLE_MODE_*` limits | Agent only | From `services.agent.simpleModeAuth.rateLimits` in values, per team. |
| `AGENT_CHILD_ENV_ALLOW` | Agent only | From `simpleModeAuth.shellEnvAllow`: integration credentials the agent's shell may read. **Empty by default**, so list the ones your skills need (e.g. `DATADOG_API_KEY`, `VERCEL_TOKEN`). | <!-- pragma: allowlist secret -->
| `SIMPLE_MODE_SINGLE_TEAM` | Agent only | From `simpleModeAuth.singleTeam` (default `false`): refuse every team but `OPENSRE_TENANT_ID` / `OPENSRE_TEAM_ID`. | <!-- pragma: allowlist secret -->
| `AGENT_SESSION_IDLE_SECONDS` | Agent only | From `simpleModeAuth.sessionIdleSeconds` (default 60): an idle session's process and token end; the next message resumes it. | <!-- pragma: allowlist secret -->
| `K8S_GATEWAY_URL` | Agent | Set when `services.k8sGateway.enabled`. The agent server calls the gateway for a session, so the shell never holds `INTERNAL_SERVICE_SECRET`. |
| `ALLOWED_DOWNLOAD_HOSTS` | Agent only | From `simpleModeAuth.allowedDownloadHosts`: attachment hosts besides Slack's. |
| `AGENT_TIMEOUT_SECONDS` | Agent | Wall-clock turn cap (`services.agent.simpleModeAuth.investigationTimeout.agentTimeoutSeconds`, [REDACTED] 600). |
| `AGENT_TURN_TIMEOUT_GRACE_SECONDS` | Agent | Extra simple-mode backstop after that cap so hung streams finalize the run (`investigationTimeout.turnTimeoutGraceSeconds`, [REDACTED] 30). |
| Team token | Web UI session | Issued by config-service; not stored in Helm values. |

Simple mode supports **one team per deployment**: see [SECURITY.md](../../SECURITY.md#one-team-per-deployment).

If `INVESTIGATE_AUTH_TOKEN` is missing on the agent, startup logs an error and clients get **HTTP 503** (`INVESTIGATE_AUTH_TOKEN is not set; generate one with: openssl rand -hex 32`).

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
provide two secrets, each from `openssl rand -hex 32`:

| Secret key | Held by | Purpose |
|------------|---------|---------|
| `INVESTIGATE_AUTH_TOKEN` | Agent, router, agent callers | Authenticates callers to the agent, and the agent to the router |
| `SANDBOX_TOKEN_SECRET` | Agent, router | Derives a different credential for each sandbox. 32+ characters, must differ from `INVESTIGATE_AUTH_TOKEN` |

Neither value is passed to a sandbox. Both are read from `opensre-jwt-secret` with
External Secrets, or from `opensre-sre-agent-env` when `externalSecrets.enabled=false`.
In that profile `JWT_SECRET` also belongs in `opensre-sre-agent-env`. With External Secrets,
`externalSecrets.contract.jwtSecret.enabled` must stay on; rendering fails otherwise. Both
values need 32+ characters and must not be published in this repository. Otherwise the router
exits at startup, and the agent exits or answers 503.

Each directly created sandbox gets its own Secret (label `component=sandbox-credentials`)
holding its Envoy config, with its JWT, and its tokens. The Sandbox owns it, so Kubernetes
deletes it with the sandbox. The agent may create Secrets in the sandbox namespace but not
read them.

| Value | Purpose |
|-------|---------|
| `services.sandboxRouter.enabled` | Deploy `sandbox-router-svc` |
| `services.sandboxRouter.networkPolicy.enabled` | Ingress policies: agent → router → sandboxes, across namespaces. Rendered only when the router is enabled. Set `false` if the cluster has no NetworkPolicy controller; per-sandbox credentials and the loopback-only Envoy sidecar still separate sandboxes |
| `services.agent.sandbox.namespace` | Namespace for sandbox pods and the agent's sandbox Role (the release namespace if unset). Must already exist |
| `externalSecrets.contract.jwtSecret.{investigateAuthTokenKey,sandboxTokenSecretKey}` | Secret keys with External Secrets |
| `secrets.investigateAuth`, `secrets.sandboxToken` | Secret name and key without External Secrets |

The agent always receives `INVESTIGATE_AUTH_TOKEN`; the router receives it whenever it is
enabled. `SANDBOX_TOKEN_SECRET` is added only in sandbox mode. Render check:

```bash
helm template opensre charts/opensre \
  -f charts/opensre/values.examples/sandbox-router-test.yaml \
  --set global.configService.url=http://opensre-config-service:8080 \
  --set externalSecrets.enabled=true
```

#### agent-sandbox version

The chart does not install the agent-sandbox controller. Use **v0.1.1** (what
`sre-agent/k8s/setup-kind.sh` installs); it is the oldest release that honours
`shutdownPolicy: Delete`.

| Version | Direct sandboxes | Warm pool |
|---------|------------------|-----------|
| v0.1.0 | Work, but after the TTL the Sandbox and its credentials Secret **stay behind**; only the pod goes | Works, but claims ignore the TTL and never expire |
| v0.1.1 | Work, cleaned up after the TTL | Works, cleaned up after the TTL |
| v0.4.6 | Work, cleaned up after the TTL | **Does not bind:** each new conversation waits 60 s, then gets a direct sandbox |
| v1.0 and later | Not supported: the `v1alpha1` API used here is no longer served | Not supported |

Versions in between are untested. On v0.1.0, delete expired Sandboxes yourself; their
Secrets go with them.

#### Warm pool

`services.agent.warmPool.enabled` only configures the agent. The pool itself comes from
`sre-agent/k8s/`: `envoy-warmpool-configmap.yaml`, `sandbox-template-warmpool.yaml` and
`sandbox-warmpool.yaml`. Before applying them:

- **Image:** replace `IMAGE_PLACEHOLDER` in the template with the image the agent runs. It
  must be a release that contains `sandbox_tokens.py`. **`v1.2.8` and older do not**, so do
  not enable the warm pool until a newer image is published.
- **Secret:** create `opensre-jwt-secret` with the key `SANDBOX_TOKEN_SECRET` in the
  **sandbox namespace**, with the same value the agent and router use. The chart and
  External Secrets only create it in the release namespace. An init container uses it; the
  container that runs investigations never sees it.
- **Namespaces:** the manifests say `opensre-prod`. Change it to the sandbox namespace, and
  in `CONFIG_SERVICE_URL` and the Envoy config to the release namespace.

If a claimed pod's container restarts, it loses its credential. The agent then replaces the
sandbox on the next message; that conversation's in-sandbox state is lost.

#### Remote clusters (k8s-gateway)

With `services.k8sGateway.enabled`, sandboxes reach the gateway through sandbox-router's
`/gateway` routes. Each sandbox gets a token limited to its own org for 24 hours; the router
checks it and adds `INTERNAL_SERVICE_SECRET`, which sandboxes never receive. The router's
NetworkPolicy then also admits sandbox pods.

**Before enabling remote clusters**, confirm that your k8s-gateway image does both of
these. It is not built from this repository, and the router cannot do them for it:

1. It rejects requests whose `X-Internal-Service` does not match `INTERNAL_SERVICE_SECRET`,
   which the chart passes to it.
2. It rejects a `cluster_id` that does not belong to the request's `org_id`. The router
   checks the org but does not know which clusters an org owns, so without this check a
   sandbox could run commands on another org's cluster.

Gateway tokens stay valid for 24 hours after they are issued, even if the sandbox is
deleted earlier. To revoke them sooner, change `SANDBOX_TOKEN_SECRET`, which also
invalidates every running sandbox. The router logs the sandbox, org and `cluster_id` of
each gateway request, never the token.

#### Upgrading to per-sandbox credentials (breaking for sandbox mode)

1. Publish agent and sandbox-router images built from this version, and set
   `services.agent.image`, `services.sandboxRouter.image` and the warm-pool template to them.
   Older images do not work with this chart version in sandbox mode.
2. Upgrade the agent-sandbox controller to v0.1.1 if it is v0.1.0; see "agent-sandbox
   version" above.
3. Add `SANDBOX_TOKEN_SECRET` (and `INVESTIGATE_AUTH_TOKEN` if missing) to the secret
   store. With External Secrets, create `opensre/prod/sandbox_token_secret`, or your
   `sandboxTokenSecretRemoteRefKey`, **before** upgrading: a missing remote key stops the
   whole `opensre-jwt-secret` from syncing.
4. If `INVESTIGATE_AUTH_TOKEN` has fewer than 32 characters, replace it on the agent, router
   and all callers. In sandbox mode the agent and router now exit instead of warning.
5. Roll the agent, router and sandbox images together. Old and new versions reject each
   other's requests with 400 or 403.
6. Delete sandboxes and warm-pool pods created by the old version; they cannot be
   reached after the upgrade.
7. Delete the old per-sandbox ConfigMaps, which contain JWTs:
   `kubectl -n <sandbox namespace> delete configmap -l component=envoy-config`
8. Raw-manifest users: re-apply `sandbox_router.yaml`, the warm-pool template and Envoy
   ConfigMap, and `k8s/sandbox-networkpolicy.yaml`. The agent's Role needs `create` on
   `secrets` in the sandbox namespace; it no longer needs access to `configmaps`.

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


