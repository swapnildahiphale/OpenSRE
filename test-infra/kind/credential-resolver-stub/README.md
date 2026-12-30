# credential-resolver stub (Kind / CI only)

Not a production credential-proxy. Deploy in a test cluster when exercising sandbox
mode without the full `credential-resolver` image (which is not built from this repo).

- `GET /api/integrations` → empty list
- `POST /check` / `/extauthz` → HTTP 200 (Envoy ext_authz allow)

Build: `docker build -t opensre/credential-resolver-stub:dev .`

For router-focused E2E, set `OPENSRE_SANDBOX_SIMPLE_POD=1` on the agent instead of Envoy.