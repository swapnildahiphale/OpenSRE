# credential-resolver stub (Kind / CI only)

Not a production credential-proxy. Use it to exercise sandbox mode in a test cluster
without the full `credential-resolver` image, which is not built from this repo.

- `GET /api/integrations`: empty list
- `/extauthz/*`: HTTP 200 (Envoy ext_authz allow; the sandbox JWT is **not** checked)
- `POST /v1/*`: forwarded to Anthropic with a key only the stub holds

## Sandbox E2E on Kind

Needs a Kind cluster named `opensre` with the agent-sandbox controller and router
(`sre-agent/k8s/setup-kind.sh`), and `ANTHROPIC_API_KEY` exported. Run from the repo root:

```bash
docker build -t opensre-agent:kind sre-agent
docker build -t opensre/sandbox-router:kind -f sre-agent/sandbox-router/Dockerfile sre-agent
docker build -t opensre/credential-resolver-stub:dev test-infra/kind/credential-resolver-stub
docker build -t opensre/config-service-stub:dev test-infra/kind/config-service-stub
kind load docker-image --name opensre opensre-agent:kind opensre/sandbox-router:kind \
  opensre/credential-resolver-stub:dev opensre/config-service-stub:dev

kubectl create namespace opensre
kubectl -n opensre create secret generic opensre-sre-agent-env \
  --from-literal=JWT_SECRET="$(openssl rand -hex 32)" \
  --from-literal=INVESTIGATE_AUTH_TOKEN="$(openssl rand -hex 32)" \
  --from-literal=SANDBOX_TOKEN_SECRET="$(openssl rand -hex 32)"
kubectl -n opensre create secret generic opensre-config-service-env \
  --from-literal=INTERNAL_SERVICE_SECRET="$(openssl rand -hex 32)"
kubectl -n opensre create secret generic credential-resolver-stub \
  --from-literal=ANTHROPIC_API_KEY="$ANTHROPIC_API_KEY"

# Certificate the sandbox's Envoy sidecar mounts for GitHub CLI traffic
openssl req -x509 -newkey rsa:2048 -nodes -days 30 -subj "/CN=sandbox-e2e" \
  -keyout /tmp/credential-resolver.key -out /tmp/credential-resolver.crt
kubectl -n opensre create configmap envoy-gh-tls-cert \
  --from-file=/tmp/credential-resolver.crt --from-file=/tmp/credential-resolver.key

kubectl apply -f test-infra/kind/stubs.yaml -f test-infra/kind/sandbox-router-headless.yaml
kubectl apply -f sre-agent/k8s/service-patcher.yaml
helm upgrade --install opensre charts/opensre -n opensre \
  -f test-infra/kind/values-sandbox-e2e.yaml
```

Then `POST /investigate` on the agent with `Authorization: Bearer <INVESTIGATE_AUTH_TOKEN>`.
