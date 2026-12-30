# Copyright 2025 The Kubernetes Authors.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

import asyncio
import json
import os
import re
from typing import Annotated

import httpx
from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, Field, field_validator
from sandbox_tokens import load_token_secret, sandbox_token, verify_gateway_token
from service_auth import assert_startup_auth_config, bearer_token, verify_service_auth

# Initialize the FastAPI application
app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)

assert_startup_auth_config("sandbox-router")
_TOKEN_SECRET = load_token_secret("sandbox-router")

# Configuration — upstream target is derived only from env + validated sandbox id.
DEFAULT_SANDBOX_PORT = 8888
ALLOWED_SANDBOX_PORTS = frozenset({DEFAULT_SANDBOX_PORT})  # pragma: allowlist secret
SANDBOX_NAMESPACE = os.getenv("SANDBOX_NAMESPACE", "").strip()
if not SANDBOX_NAMESPACE or not SANDBOX_NAMESPACE.replace("-", "").isalnum():
    raise SystemExit("sandbox-router: SANDBOX_NAMESPACE must be set to a valid DNS label")

# Optional k8s-gateway, reachable from sandboxes only through /gateway below.
K8S_GATEWAY_URL = os.getenv("K8S_GATEWAY_URL", "").strip().rstrip("/")
_INTERNAL_SERVICE_SECRET = os.getenv("INTERNAL_SERVICE_SECRET", "").strip()
if K8S_GATEWAY_URL and not _INTERNAL_SERVICE_SECRET:
    raise SystemExit(
        "sandbox-router: INTERNAL_SERVICE_SECRET is required when K8S_GATEWAY_URL is set"
    )

_SANDBOX_ID_RE = re.compile(r"^[a-z0-9][a-z0-9\-]{0,61}[a-z0-9]$")
_ALLOWED_SANDBOX_PREFIXES = ("investigation-", "claim-")

_HOP_BY_HOP_HEADERS = frozenset(
    {
        "connection",
        "keep-alive",
        "proxy-authenticate",
        "proxy-authorization",
        "te",
        "trailers",
        "transfer-encoding",
        "upgrade",
        "host",
    }
)
_ROUTER_CONTROL_HEADERS = frozenset(
    {
        "x-sandbox-id",
        "x-sandbox-uid",
        "x-sandbox-port",
        "x-sandbox-namespace",
    }
)

# Retry configuration for handling DNS propagation delays and pod startup
RETRY_COUNT = 8
RETRY_BASE_DELAY = 1.0  # seconds, with exponential backoff capped at 4s
client = httpx.AsyncClient(
    timeout=httpx.Timeout(connect=30.0, read=None, write=None, pool=None)
)


def _validate_routing_headers(request: Request) -> tuple[str, str, int]:
    sandbox_id = request.headers.get("X-Sandbox-ID", "").strip()
    if not sandbox_id:
        raise HTTPException(status_code=400, detail="X-Sandbox-ID header is required.")

    if not _SANDBOX_ID_RE.match(sandbox_id):
        raise HTTPException(status_code=400, detail="Invalid sandbox ID format.")

    if not sandbox_id.startswith(_ALLOWED_SANDBOX_PREFIXES):
        raise HTTPException(
            status_code=403,
            detail="Sandbox ID is not an allowed investigation target.",
        )

    namespace_header = request.headers.get("X-Sandbox-Namespace")
    if namespace_header is not None and namespace_header.strip() != SANDBOX_NAMESPACE:
        raise HTTPException(status_code=403, detail="Invalid sandbox namespace.")

    try:
        port = int(request.headers.get("X-Sandbox-Port", DEFAULT_SANDBOX_PORT))
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid port format.")

    if port not in ALLOWED_SANDBOX_PORTS:
        raise HTTPException(status_code=400, detail="Sandbox port is not allowed.")

    sandbox_uid = request.headers.get("X-Sandbox-UID", "").strip()
    if not sandbox_uid:
        raise HTTPException(status_code=400, detail="X-Sandbox-UID header is required.")

    return sandbox_id, sandbox_uid, port


def _upstream_headers(request: Request, sandbox_id: str, sandbox_uid: str) -> dict[str, str]:
    """Copy end-to-end headers, replacing the caller's credential.

    The caller's Authorization is the shared service token, which must never
    reach a sandbox. The sandbox only accepts the token derived for its name.
    """
    connection_named = {
        name.strip().lower()
        for value in request.headers.getlist("connection")
        for name in value.split(",")
    }
    dropped = (
        _HOP_BY_HOP_HEADERS
        | _ROUTER_CONTROL_HEADERS
        | connection_named
        | {"authorization"}
    )
    headers = {k: v for k, v in request.headers.items() if k.lower() not in dropped}
    token = sandbox_token(_TOKEN_SECRET, SANDBOX_NAMESPACE, sandbox_id, sandbox_uid)
    headers["Authorization"] = f"Bearer {token}"
    return headers


@app.get("/healthz")
async def health_check():
    """A simple health check endpoint that always returns 200 OK."""
    return {"status": "ok"}


class GatewayCommand(BaseModel):
    """Body of k8s-gateway's POST /internal/execute."""

    cluster_id: str
    org_id: str
    command: str
    params: dict = {}
    timeout: Annotated[float, Field(gt=0, le=300)] = 30.0

    @field_validator("params")
    @classmethod
    def _params_are_valid_json(cls, params: dict) -> dict:
        json.dumps(params, allow_nan=False)
        return params


@app.exception_handler(RequestValidationError)
async def invalid_request(_request: Request, exc: RequestValidationError) -> JSONResponse:
    """Answer 422 without echoing the input: NaN and Infinity cannot be encoded."""
    errors = [{key: error[key] for key in ("type", "loc", "msg")} for error in exc.errors()]
    return JSONResponse(status_code=422, content={"detail": errors})


def _gateway_claims(request: Request) -> dict:
    """Return the claims of a sandbox's gateway token: its sandbox and org."""
    claims = verify_gateway_token(_TOKEN_SECRET, SANDBOX_NAMESPACE, bearer_token(request))
    if claims is None:
        raise HTTPException(status_code=403, detail="Invalid or expired sandbox gateway token")
    return claims


async def _call_gateway(
    method: str,
    path: str,
    claims: dict,
    requested_org: str,
    timeout: float,
    cluster_id: str = "",
    **kwargs,
) -> Response:
    """Forward to k8s-gateway with the internal secret, which sandboxes never see."""
    # !r keeps caller-supplied values on one line
    print(
        f"Gateway request {path}: sandbox={claims['sandbox']!r} org={claims['org']!r} "
        f"requested_org={requested_org[:128]!r} cluster_id={cluster_id[:128]!r}"
    )
    if requested_org != claims["org"]:
        raise HTTPException(
            status_code=403, detail="Sandbox is not authorized for this organization"
        )
    if not K8S_GATEWAY_URL:
        raise HTTPException(status_code=503, detail="k8s-gateway is not configured")
    try:
        upstream = await client.request(
            method,
            f"{K8S_GATEWAY_URL}{path}",
            headers={"X-Internal-Service": _INTERNAL_SERVICE_SECRET},
            timeout=timeout,
            **kwargs,
        )
    except httpx.TimeoutException:
        raise HTTPException(status_code=504, detail="k8s-gateway timed out")
    except httpx.HTTPError as e:
        print(f"ERROR: cannot reach k8s-gateway: {e}")
        raise HTTPException(status_code=502, detail="Cannot reach k8s-gateway")
    return Response(
        content=upstream.content,
        status_code=upstream.status_code,
        media_type=upstream.headers.get("content-type"),
    )


@app.post("/gateway/internal/execute")
async def gateway_execute(body: GatewayCommand, claims: dict = Depends(_gateway_claims)):
    """Run a command on a remote cluster for the calling sandbox's org."""
    return await _call_gateway(
        "POST",
        "/internal/execute",
        claims,
        body.org_id,
        body.timeout + 5,
        body.cluster_id,
        json=body.model_dump(),
    )


@app.get("/gateway/internal/clusters")
async def gateway_clusters(org_id: str = "", claims: dict = Depends(_gateway_claims)):
    """List the remote clusters of the calling sandbox's org."""
    return await _call_gateway(
        "GET", "/internal/clusters", claims, org_id, 10, params={"org_id": claims["org"]}
    )


@app.api_route(
    "/{full_path:path}",
    methods=["GET", "POST", "PUT", "DELETE", "PATCH"],
    dependencies=[Depends(verify_service_auth)],
)
async def proxy_request(request: Request, full_path: str):
    """
    Authenticated proxy to a validated sandbox pod in the configured namespace.
    """
    sandbox_id, sandbox_uid, port = _validate_routing_headers(request)

    target_url = httpx.URL(
        scheme="http",
        host=f"{sandbox_id}.{SANDBOX_NAMESPACE}.svc.cluster.local",  # pragma: allowlist secret
        port=port,
        path=f"/{full_path}",
    )
    print(f"Proxying request for sandbox '{sandbox_id}' to URL: {target_url}")

    request_body = await request.body()
    headers = _upstream_headers(request, sandbox_id, sandbox_uid)
    upstream_url = target_url.copy_with(query=request.url.query.encode() or None)

    for attempt in range(RETRY_COUNT):
        try:
            req = client.build_request(
                method=request.method,
                url=upstream_url,
                headers=headers,
                content=request_body,
            )

            resp = await client.send(req, stream=True)

            return StreamingResponse(
                content=resp.aiter_bytes(),
                status_code=resp.status_code,
                headers=resp.headers,
            )
        except httpx.ConnectError as e:
            if attempt < RETRY_COUNT - 1:
                delay = min(RETRY_BASE_DELAY * (2**attempt), 4.0)
                print(
                    f"Connection to sandbox '{sandbox_id}' failed (attempt {attempt + 1}/{RETRY_COUNT}), "
                    f"retrying in {delay}s... Error: {e}"
                )
                await asyncio.sleep(delay)
            else:
                print(
                    f"ERROR: All {RETRY_COUNT} connection attempts to sandbox at {target_url} failed. "
                    f"Error: {e}"
                )
        except Exception as e:
            print(f"An unexpected error occurred: {e}")
            raise HTTPException(
                status_code=500, detail="An internal error occurred in the proxy."
            )

    raise HTTPException(
        status_code=502,
        detail=f"Could not connect to the backend sandbox: {sandbox_id}",
    )
