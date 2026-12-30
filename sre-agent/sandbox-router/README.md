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
   `HMAC-SHA256(SANDBOX_TOKEN_SECRET, namespace/sandbox-id/sandbox-uid)`. The agent sends
   the Sandbox object's UID in `X-Sandbox-UID`, so a recreated sandbox with the same name
   gets a new credential.
3. It proxies to the sandbox's Service in `SANDBOX_NAMESPACE` on port 8888, where
   `sandbox_server.py` accepts only that credential.

A sandbox therefore never sees `INVESTIGATE_AUTH_TOKEN` or `SANDBOX_TOKEN_SECRET`, and
its own credential is rejected by the router, the agent API and other sandboxes.

A sandbox credential has no expiry: it is valid for as long as the sandbox exists, or
until `SANDBOX_TOKEN_SECRET` changes.

### Remote clusters (k8s-gateway)

Sandboxes cannot call k8s-gateway themselves, because it needs `INTERNAL_SERVICE_SECRET`.
They call `/gateway/internal/execute` and `/gateway/internal/clusters` on the router with a
second token, signed with `SANDBOX_TOKEN_SECRET` and naming the sandbox's org and an expiry
(24 hours). The router refuses any other `org_id` and adds the internal secret. That token
opens no other route, and stays valid until it expires even if the sandbox is deleted.

The router logs the sandbox, org and `cluster_id` of each request, never the token. It does
not know which clusters an org owns: k8s-gateway must check that. See "Remote clusters" in
`charts/opensre/README.md` before enabling it.

`/healthz` on the router stays unauthenticated for Kubernetes probes.

### Warm-pool pods

A warm pod starts before its sandbox name is known, so it has no credential yet. An
init container, the only container in the pod given `SANDBOX_TOKEN_SECRET`, writes a
claim token bound to the pod's name. The agent looks up the bound pod, sends that token
once to `/claim` in `X-Sandbox-Claim-Token`, and the pod adopts the per-sandbox
credential that the router presented. Until then every other route returns 403.

The credential is kept in memory. If the container restarts, the pod answers "Sandbox has
not been claimed" and the agent replaces the sandbox on the next message.

- The template needs an image that contains `sandbox_tokens.py`; `v1.2.8` and older do not.
- The pool's namespace needs a Secret `opensre-jwt-secret` with `SANDBOX_TOKEN_SECRET`.
- Claims, pool, template, the agent's `SANDBOX_NAMESPACE` and
  `WARMPOOL_TEMPLATE_NAMESPACE` must all use the same namespace.
- Claims go through the router. `SANDBOX_CLAIM_DIRECT=1` on the agent calls the pod
  IP instead; the bundled NetworkPolicy blocks that path.

## Configuration

| Variable | Required | Description |
|----------|----------|-------------|
| `INVESTIGATE_AUTH_TOKEN` | Yes | Shared with the agent. Authenticates the agent to the router. 32+ characters |
| `SANDBOX_TOKEN_SECRET` | Yes | Shared with the agent. 32+ characters and different from `INVESTIGATE_AUTH_TOKEN` |
| `SANDBOX_NAMESPACE` | Yes | Namespace where sandbox pods run (not taken from clients). `sandbox_router.yaml` sets it to the router's own namespace |
| `K8S_GATEWAY_URL` | No | Enables the `/gateway` routes |
| `INTERNAL_SERVICE_SECRET` | With `K8S_GATEWAY_URL` | Presented to k8s-gateway in `X-Internal-Service` |
| `OPENSRE_ALLOW_UNAUTH_LOCAL_DEV` | No | `1` lets the router start without `INVESTIGATE_AUTH_TOKEN` and accept **unauthenticated** requests. Workstations only <!-- pragma: allowlist secret --> |

The process exits at startup with a clear error if a required value is missing, too short,
or a value published in this repository. Generate
secrets with `openssl rand -hex 32`. Changing `SANDBOX_TOKEN_SECRET` invalidates running
sandboxes, so roll the agent and router together and recreate sandboxes.

## Building the Docker Image

Build from the **`sre-agent`** directory (includes shared `service_auth.py`, `sandbox_tokens.py` and `runtime_secrets.py`):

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