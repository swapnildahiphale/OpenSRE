# OpenSRE Config Service

Hierarchical configuration management for OpenSRE agents and teams.

## What this service does

- **Stores config** at any node in an org tree (org → team → sub-team), in **PostgreSQL (AWS RDS)**.
- **Resolves effective team config** by **N-level inheritance** (root → … → team), using deep-merge rules.
- Provides:
  - **Team API + UI** (view effective config, edit team overrides)
  - **Admin API + UI** (manage org tree, patch node configs, audit, rollback, tokens)

## Service-to-service auth (`/api/v1/internal/*`)

Internal routes require a shared secret configured as **`INTERNAL_SERVICE_SECRET`** on the config-service process. Callers send it in the **`X-Internal-Service`** header (the secret value, not a service name). Verification is constant-time and fail-closed: if the secret is unset, routes return **503** and startup logs an error.

Decrypted integration credentials (`GET /api/v1/internal/credentials/{org_id}/{integration_id}`) also require **`X-Org-Id`** to match `{org_id}` in the path and a configured **`ENCRYPTION_KEY`** (Fernet). When `ENCRYPTION_KEY` is unset, or is not the key the data was written with, credential reads return **503** with a clear message. A credential saved with an old key can be saved again: see [After an `ENCRYPTION_KEY` change](../docs/SELF_HOSTED_SIMPLE_INSTALL.md#after-an-encryption_key-change).

### Signed service tokens

`X-Org-Id` is chosen by the caller, so on its own it does not limit the shared secret to one org. Callers should send a short-lived signed token in `X-Internal-Service` instead of the secret:

| | |
|---|---|
| Format | JWT, HS256, signed with `INTERNAL_SERVICE_SECRET` |
| Claims | `iss` = service name, `aud` = `opensre-config-service-internal`, `org_id`, `iat`, `exp` (at most 300 seconds after `iat`) |
| Accepted on | `/internal/credentials/*` and `/internal/team-tokens`, for the token's org only. Other internal routes answer 403 to an org-bound token |

Set `INTERNAL_CREDENTIALS_REQUIRE_SIGNED_TOKEN=1` to refuse the raw secret on the credentials route. sre-agent already sends signed tokens. The key is shared by all services, so a service that holds it can still sign for any org.

`POST /api/v1/internal/team-tokens` exchanges a signed service token for a short-lived, read-only team token, which is what sre-agent uses to load a team's config. Every team route refuses a write with it (403).

### Tenant identity

Org and team come only from a verified credential (team token, admin token, or signed service token). `X-Org-Id` and `X-Team-Node-Id` never authenticate a request. `X-Org-Id` only selects the org for callers that are not bound to one (the shared secret and the super-admin token). <!-- pragma: allowlist secret -->

Secrets that match a value published in this repository, or a `change-me` style placeholder, count as unset.

Generate `INTERNAL_SERVICE_SECRET` with `openssl rand -hex 32`. Generate `ENCRYPTION_KEY` with `python3 scripts/generate-encryption-key.py`. Docker Compose and Helm wire these — see repo root `.env.example` and `charts/opensre/README.md`.

## MCP server preview

`POST /api/v1/team/mcp-servers/preview` starts the MCP server in the request and lists its tools. It is off by default and for admins only.  <!-- pragma: allowlist secret -->

| Variable | If unset | |
|---|---|---|
| `MCP_PREVIEW_ENABLED` | `false` | `true` turns it on. Until then the route answers 403 |  <!-- pragma: allowlist secret -->
| `MCP_PREVIEW_ALLOWED_COMMANDS` | `npx,uvx` | Commands it may start, comma separated, names only. Empty allows none |

| Answer | Meaning |
|---|---|
| 401 | No valid login |
| 403 | A team login, or preview is disabled. `detail` says which |
| 400 | The command or a variable name is not allowed |
| 501 | This deployment cannot run previews safely: the kernel is older than Linux 6.12, or the service user owns a file on a writable mount. `detail` names the kernel or the file |
| 200, `success: false` | No tools were listed. Either the server was not started (the command is not installed, or two previews are already running), or it was started and failed, timed out or wrote too much. `error` says which, and `error_details` ends with the server's error output if there is any |

```bash
AUTH="Authorization: Bearer $ADMIN_TOKEN"  # pragma: allowlist secret
curl -X POST "$CONFIG_SERVICE_URL/api/v1/team/mcp-servers/preview" \
  -H "$AUTH" -H "Content-Type: application/json" \
  -d '{"name": "time", "command": "uvx", "args": ["mcp-server-time"]}'
```

`MCP_PREVIEW_ENABLED` accepts `true`, `yes`, `on` and `1`; anything else is off. Docker Compose also reads it, and accepts only `true`/`false`, `yes`/`no` and `on`/`off`. `make` and `scripts/dev-secrets.py` translate `1` and `0`, and name the variable if the value is neither on nor off.  <!-- pragma: allowlist secret -->

The service user must not own any file on a writable mount, or preview is refused (501). In the image it owns nothing. Mount your own files, such as certificates in `/home/appuser/.postgresql`, read-only or owned by root. Temporary files belong in `/scratch` (`TMPDIR`).

Pass API keys in `env_vars`, not in `args`: arguments show up in process lists.

The process runs in `src/mcp_sandbox.py`. It needs Linux 6.12 or later with Landlock. Limits and remaining risks: [SECURITY.md](../SECURITY.md#mcp-server-preview).

## Key behaviors

- **Merge semantics**: dicts merge recursively, lists replace entirely, scalars replace.
- **Writes are PATCH-like**:
  - `PUT /api/v1/config/me` deep-merges payload into existing team overrides.
  - `PUT /api/v1/admin/.../config` deep-merges payload into node config.
- **Immutables**: some fields (e.g. `team_name`) are server-enforced immutable.
- **Audit**: every node/team config write creates an audit row with diff + full snapshot.

## Quickstart (local dev against AWS RDS)

### Prereqs

- Python 3.9+
- AWS CLI authenticated (`AWS_PROFILE=playground`, `AWS_REGION=us-west-2`)
- Terraform installed (for tunnels/deploy)

Optional:
- If you prefer, use the provided `Makefile` (run `make help`).

### 1) Install deps

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

`requirements.txt` includes `requirements.runtime.txt` (used by the production Docker image) plus local dev/CLI tools.

### 2) Pull DB secret to `.env`

```bash
../database/scripts/pull_rds_secret_to_env.sh
```

### 3) Start the RDS tunnel (SSM)

```bash
../database/scripts/rds_tunnel.sh
```

### 4) Migrate + seed demo data

```bash
./scripts/db_migrate.sh
python3 scripts/seed_demo_data.py
```

### 5) Run the server

```bash
set -a
source .env
set +a
uvicorn src.api.main:app --reload --port 8080
```

Open:
- Team UI: `http://localhost:8080/`
- Admin UI: `http://localhost:8080/admin`

### 6) Issue a team token (demo) + call API

```bash
python3 scripts/issue_team_token.py --org-id org1 --team-node-id teamA
curl -H "Authorization: Bearer <TOKEN>" http://localhost:8080/api/v1/config/me/effective
```

## Deploy to AWS (internal-only)

This stack is **private** (no public endpoint):
- ECS Fargate in private subnets
- Internal ALB
- Access via SSM port-forward

### 1) Configure terraform vars (local file)

```bash
cp ../database/infra/terraform/app/terraform.tfvars.example ../database/infra/terraform/app/terraform.tfvars
```

### 2) Deploy

```bash
./scripts/deploy_app_ecs.sh
```

### 3) Tunnel to the internal ALB (UI)

```bash
LOCAL_PORT=8081 ./scripts/ui_tunnel_aws.sh
```

Open:
- `http://localhost:8081/`
- `http://localhost:8081/admin`

## API overview

### Team API

- `GET /api/v1/config/me/effective` - Get resolved team config with inheritance
- `GET /api/v1/config/me/raw` - Get raw team overrides only
- `PUT /api/v1/config/me` - Update team config (PATCH semantics; immutable fields rejected)
- `GET /api/v1/config/me/org-settings` - Get organization telemetry settings
- `PUT /api/v1/config/me/org-settings` - Update organization telemetry settings (admin-level preference)

### Admin API

- Org graph:
  - `GET /api/v1/admin/orgs/{org_id}/nodes`
  - `POST /api/v1/admin/orgs/{org_id}/nodes`
  - `PATCH /api/v1/admin/orgs/{org_id}/nodes/{node_id}`
- Node config:
  - `GET /api/v1/admin/orgs/{org_id}/nodes/{node_id}/config`
  - `PUT /api/v1/admin/orgs/{org_id}/nodes/{node_id}/config`
  - `POST /api/v1/admin/orgs/{org_id}/nodes/{node_id}/config/rollback`
  - `GET /api/v1/admin/orgs/{org_id}/nodes/{node_id}/audit`
- Org-wide audit:
  - `GET /api/v1/admin/orgs/{org_id}/audit`
  - `GET /api/v1/admin/orgs/{org_id}/audit/export?format=csv|json`
- Team tokens:
  - `POST /api/v1/admin/orgs/{org_id}/teams/{team_node_id}/tokens`
  - `POST /api/v1/admin/orgs/{org_id}/teams/{team_node_id}/tokens/{token_id}/revoke`
  - `GET /api/v1/admin/orgs/{org_id}/teams/{team_node_id}/tokens`

## Organization Settings (Telemetry)

**New in 2026-01-11:** Organizations can now control telemetry preferences at the org level.

### Database Schema

```sql
CREATE TABLE org_settings (
    org_id VARCHAR(64) PRIMARY KEY,
    telemetry_enabled BOOLEAN NOT NULL DEFAULT TRUE,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT NOW(),
    updated_by VARCHAR(128)
);
```

### API Endpoints

#### GET `/api/v1/config/me/org-settings`

Get current organization settings (telemetry preference).

**Authentication:** Team token

**Response:**
```json
{
  "org_id": "extend",
  "telemetry_enabled": true,
  "updated_at": "2026-01-11T19:05:21.133463Z",
  "updated_by": "team_abc123"
}
```

**Note:** If no settings exist for the org, returns default: `telemetry_enabled: true`

#### PUT `/api/v1/config/me/org-settings`

Update organization settings (currently only telemetry preference).

**Authentication:** Team token (any team in the org can update org-level settings)

**Request:**
```json
{
  "telemetry_enabled": false
}
```

**Response:**
```json
{
  "org_id": "extend",
  "telemetry_enabled": false,
  "updated_at": "2026-01-11T19:10:30.456789Z",
  "updated_by": "team_abc123"
}
```

**Implementation Notes:**
- Creates or updates the `org_settings` record
- Records which team made the change in `updated_by` field
- Changes take effect immediately for telemetry collection (within 5 minutes)
- See `../docs/TELEMETRY_SYSTEM.md` for complete telemetry documentation

## Configuration / env

See `config/env.example`.

Notable vars:
- `TOKEN_PEPPER`: required (hashing for opaque team tokens, including SSO sessions). Changing it invalidates every issued token
- `ADMIN_TOKEN`: required if admin auth mode uses token
- `SSO_CLIENT_SECRET`: Entra/OIDC client secret for web-console SSO (env only — not stored in DB)
- `CONFIG_CACHE_BACKEND`: `memory` (default), `redis`, or `none`
- `REDIS_URL`: required if `CONFIG_CACHE_BACKEND=redis`
- `SSO_DEFAULT_TEAM_NODE_ID`: team node SSO sessions attach to (default `default`)

Web console Entra login is **Admin → SSO** (`sso_configs`), not `OIDC_ENABLED`. See `docs/SSO_SETUP.md`.

### OIDC (recommended for enterprise)

Enable OIDC for admin and/or team auth:
- `OIDC_ENABLED=1`
- `OIDC_ISSUER`, `OIDC_AUDIENCE`
- `OIDC_JWKS_URL` (recommended) or `OIDC_JWKS_JSON` (dev)
- `OIDC_GROUPS_CLAIM` (default: `groups`)
- `OIDC_ADMIN_GROUP` (default: `opensre-config-admin`)

Admin auth modes:
- `ADMIN_AUTH_MODE=token|oidc|both`

Team auth modes:
- `TEAM_AUTH_MODE=token|oidc|both`

### Admin RBAC (OIDC group → permissions)

`GET /api/v1/auth/me` returns `permissions[]` for admins.

Env:
- `ADMIN_PERMISSIONS_DEFAULT` (default: `admin:*`)
- `ADMIN_GROUP_PERMISSIONS_JSON` (JSON dict mapping group → permissions list)

Example:

```bash
export ADMIN_PERMISSIONS_DEFAULT="admin:read"
export ADMIN_GROUP_PERMISSIONS_JSON='{"opensre-admins":["admin:*"],"opensre-ops":["admin:agent:run"]}'
```

## Observability

- Health: `GET /health`
- Metrics: `GET /metrics`
  - includes `config_service_config_cache_events_total` for cache hit/miss/set

## Troubleshooting

- **RDS connection timeout**: ensure `./scripts/rds_tunnel.sh` is running (DB is private)
- **RDS SSL error**: tunnel DSN must use `sslmode=require`
- **Admin UI “Invalid admin token”**: ensure you’re using the correct base URL (AWS tunnel vs local)
- **ECS unhealthy**: confirm target group health check is `/health` and secrets/env are present

## Docs

- `docs/TECH_SPEC.md`: detailed design and schema notes
- `docs/USING_CONFIG_SERVICE.md`: how other services should call `/api/v1/config/me/*` (mock data + Python example)
