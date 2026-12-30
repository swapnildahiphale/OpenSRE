"""Minimal credential-resolver stub for Kind sandbox E2E (empty credentials, ext_authz OK)."""

from fastapi import FastAPI, Request, Response

app = FastAPI()


@app.get("/health")
async def health():
    return {"status": "ok"}


@app.get("/api/integrations")
async def integrations():
    return {"integrations": []}


@app.api_route("/check", methods=["GET", "POST"])
@app.api_route("/extauthz", methods=["GET", "POST"])
@app.api_route("/extauthz/{path:path}", methods=["GET", "POST"])
async def ext_authz(request: Request):
    """Envoy ext_authz: allow with optional upstream headers from env (set at deploy)."""
    return Response(
        status_code=200,
        headers={
            "x-api-key": request.headers.get("x-stub-api-key", ""),
        },
    )