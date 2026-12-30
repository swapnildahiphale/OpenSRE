# Sandbox Router

The Sandbox Router is a lightweight, asynchronous reverse proxy that provides
dynamic access to ephemeral agent sandboxes in Kubernetes. It is the only
supported ingress path from the agent server to sandbox pods when NetworkPolicy
is enabled.

## Architecture

1. The agent server sends requests to `sandbox-router-svc` with `Authorization:
   Bearer <INVESTIGATE_AUTH_TOKEN>` and `X-Sandbox-ID` (plus optional routing
   headers).
2. The router validates the token and sandbox id/port. It drops the caller's
   `Authorization` header and replaces it with the target's own credential,
   `HMAC-SHA256(SANDBOX_TOKEN_SECRET, namespace/sandbox-id)`.
3. It proxies to the sandbox's Service in `SANDBOX_NAMESPACE` on port 8888, where
   `sandbox_server.py` accepts only that credential.

A sandbox therefore never sees `INVESTIGATE_AUTH_TOKEN` or `SANDBOX_TOKEN_SECRET`, and
its own credential is rejected by the router, the agent API and other sandboxes.

`/healthz` on the router stays unauthenticated for Kubernetes probes.

### Warm-pool pods

A warm pod starts before its sandbox name is known, so it has no credential yet. An
init container, the only container in the pod given `SANDBOX_TOKEN_SECRET`, writes a
claim token bound to the pod's name. The agent looks up the bound pod, sends that token
once to `/claim` in `X-Sandbox-Claim-Token`, and the pod adopts the per-sandbox
credential that the router presented. Until then every other route returns 403.

- The pool's namespace needs a Secret `opensre-jwt-secret` with `SANDBOX_TOKEN_SECRET`.
- Claims, pool, template, the agent's `SANDBOX_NAMESPACE` and
  `WARMPOOL_TEMPLATE_NAMESPACE` must all use the same namespace.
- Claims go through the router. `SANDBOX_CLAIM_DIRECT=1` on the agent calls the pod
  IP instead; the bundled NetworkPolicy blocks that path.

## Configuration

| Variable | Required | Description |
|----------|----------|-------------|
| `INVESTIGATE_AUTH_TOKEN` | Yes | Shared with the agent. Authenticates the agent to the router |
| `SANDBOX_TOKEN_SECRET` | Yes | Shared with the agent. 32+ characters and different from `INVESTIGATE_AUTH_TOKEN` |
| `SANDBOX_NAMESPACE` | Yes | Namespace where sandbox pods run (not taken from clients). `sandbox_router.yaml` sets it to the router's own namespace |
| `OPENSRE_ALLOW_UNAUTH_LOCAL_DEV` | No | `1` lets the router start without `INVESTIGATE_AUTH_TOKEN` and accept **unauthenticated** requests. Workstations only <!-- pragma: allowlist secret --> |

The process exits at startup with a clear error if a required value is missing. Generate
secrets with `openssl rand -hex 32`. Changing `SANDBOX_TOKEN_SECRET` invalidates running
sandboxes, so roll the agent and router together and recreate sandboxes.

## Building the Docker Image

Build from the **`sre-agent`** directory (includes shared `service_auth.py` and `sandbox_tokens.py`):

```bash
export SANDBOX_ROUTER_IMG=your_registry/sandbox-router:latest
docker build -f sandbox-router/Dockerfile -t "${SANDBOX_ROUTER_IMG}" .
docker push "${SANDBOX_ROUTER_IMG}"
```

## Kubernetes manifests

- `sandbox_router.yaml` — Deployment and Service (set image and env secrets).
- `k8s/sandbox-networkpolicy.yaml` — optional ingress policies (agent → router
  → sandboxes). Set its `namespaceSelector` to the router's namespace. Helm
  equivalent: `services.sandboxRouter.networkPolicy.enabled`.

Clusters without a NetworkPolicy controller should set
`services.sandboxRouter.networkPolicy.enabled: false` in Helm values.

## Gateway mode (optional)

See `gateway.yaml` for GKE-style Gateway API routing to `sandbox-router-svc`.