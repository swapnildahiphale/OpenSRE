"""Credential-resolver stub for Kind sandbox E2E.

Allows every ext_authz check, logging the sandbox named in the JWT, and forwards LLM calls with a key that only this
process holds, so sandboxes run with their placeholder key.
"""

import base64
import json
import os

import httpx
from fastapi import FastAPI, Request, Response
from fastapi.responses import StreamingResponse

ANTHROPIC_API_KEY = os.environ["ANTHROPIC_API_KEY"]
UPSTREAM = os.getenv("ANTHROPIC_UPSTREAM_URL", "https://api.anthropic.com")
FORWARDED_HEADERS = ("content-type", "accept", "anthropic-version", "anthropic-beta")

app = FastAPI()
client = httpx.AsyncClient(base_url=UPSTREAM, timeout=None)


@app.get("/health")
async def health():
    return {"status": "ok"}


@app.get("/api/integrations")
async def integrations():
    return {"integrations": []}


def _jwt_subject(token: str) -> str:
    """Tenant and sandbox a JWT names. The signature is not checked."""
    if not token:
        return "missing"
    body = token.split(".")[1]
    claims = json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))
    return f"{claims.get('tenant_id')}/{claims.get('sandbox_name')}"


@app.api_route("/extauthz/{path:path}", methods=["GET", "POST"])
async def ext_authz(path: str, request: Request):
    print(f"ext_authz jwt={_jwt_subject(request.headers.get('x-sandbox-jwt', ''))}")
    return Response(status_code=200)


@app.post("/v1/{path:path}")
async def llm_proxy(path: str, request: Request):
    headers = {k: request.headers[k] for k in FORWARDED_HEADERS if k in request.headers}
    headers["x-api-key"] = ANTHROPIC_API_KEY
    upstream = await client.send(
        client.build_request(
            "POST",
            f"/v1/{path}",
            params=request.query_params,
            content=await request.body(),
            headers=headers,
        ),
        stream=True,  # pragma: allowlist secret
    )

    async def body():
        try:
            async for chunk in upstream.aiter_bytes():
                yield chunk
        finally:
            await upstream.aclose()

    return StreamingResponse(
        body(),
        status_code=upstream.status_code,
        media_type=upstream.headers.get("content-type"),
    )
