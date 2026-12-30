# Sandbox Router

The Sandbox Router is a lightweight, asynchronous reverse proxy that provides
dynamic access to ephemeral agent sandboxes in Kubernetes. It is the only
supported ingress path from the agent server to sandbox pods when NetworkPolicy
is enabled.

## Architecture

1. The agent server sends requests to `sandbox-router-svc` with `Authorization:
   Bearer <INVESTIGATE_AUTH_TOKEN>` and `X-Sandbox-ID` (plus optional routing
   headers).
2. The router validates the token and sandbox id/port, then proxies to
   `{sandbox-id}.{SANDBOX_NAMESPACE}.svc.cluster.local:8888`.
3. The sandbox runtime (`sandbox_server.py`) validates the same Bearer token on
   `/execute`, `/claim`, and related routes.

`/healthz` on the router stays unauthenticated for Kubernetes probes.

## Configuration

| Variable | Required | Description |
|----------|----------|-------------|
| `INVESTIGATE_AUTH_TOKEN` | Yes (production) | Shared secret with the agent and sandboxes |
| `SANDBOX_NAMESPACE` | Yes | Namespace where sandbox pods run (not taken from clients) |
| `OPENSRE_ALLOW_UNAUTH_LOCAL_DEV` | No | Set to `1` only on developer workstations to allow startup without a token |

If neither `INVESTIGATE_AUTH_TOKEN` nor `OPENSRE_ALLOW_UNAUTH_LOCAL_DEV=1` is set,
the process exits immediately with a clear error.

## Building the Docker Image

Build from the **`sre-agent`** directory (includes shared `service_auth.py`):

```bash
export SANDBOX_ROUTER_IMG=your_registry/sandbox-router:latest
docker build -f sandbox-router/Dockerfile -t "${SANDBOX_ROUTER_IMG}" .
docker push "${SANDBOX_ROUTER_IMG}"
```

## Kubernetes manifests

- `sandbox_router.yaml` — Deployment and Service (set image and env secrets).
- `k8s/sandbox-networkpolicy.yaml` — optional ingress policies (agent → router
  → sandboxes). Helm equivalent: `services.sandboxRouter.networkPolicy.enabled`.

Clusters without a NetworkPolicy controller should set
`services.sandboxRouter.networkPolicy.enabled: false` in Helm values.

## Gateway mode (optional)

See `gateway.yaml` for GKE-style Gateway API routing to `sandbox-router-svc`.