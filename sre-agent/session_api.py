"""Endpoints for the processes of one running session (simple mode only).

The Claude CLI and the skill scripts run next to an LLM that can read their
environment, so they get a session token instead of the platform's credentials. The
token works from this host only, for one team, until the session ends.
"""

from __future__ import annotations

import asyncio
import ipaddress
import json
import logging
import os
from typing import Optional

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import Response, StreamingResponse
from pydantic import BaseModel, Field
from session_scope import SESSION_API_PREFIX, SessionScope, find_session
from starlette.background import BackgroundTask

logger = logging.getLogger(__name__)

# The account's other APIs (files, batches, admin) stay out of reach.  # pragma: allowlist secret
_LLM_PATHS = frozenset({"v1/messages", "v1/messages/count_tokens", "v1/models"})
_LLM_TIMEOUT = httpx.Timeout(600.0, connect=15.0)
_NOT_FORWARDED = frozenset(
    {
        "authorization",
        "connection",
        "content-length",
        "host",
        "keep-alive",
        "proxy-authorization",
        "te",
        "trailer",
        "transfer-encoding",
        "upgrade",
        "x-api-key",
    }
)

_llm_client: Optional[httpx.AsyncClient] = None
_graph_tools = None


def _is_loopback(host: str) -> bool:
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def current_session(request: Request) -> SessionScope:
    if not request.client or not _is_loopback(request.client.host):
        raise HTTPException(403, "Session endpoints are only for local processes")  # pragma: allowlist secret
    scheme, _, bearer = request.headers.get("Authorization", "").partition(" ")
    token = request.headers.get("X-Api-Key") or (
        bearer.strip() if scheme.lower() == "bearer" else ""
    )
    session = find_session(token)
    if session is None:
        raise HTTPException(401, "Unknown or finished session")
    return session


router = APIRouter(prefix=SESSION_API_PREFIX, include_in_schema=False)


def _llm_headers(request: Request) -> list[tuple[str, str]]:
    headers = [
        (name, value)
        for name, value in request.headers.items()
        if name.lower() not in _NOT_FORWARDED
    ]
    api_key = os.getenv("ANTHROPIC_API_KEY")
    auth_token = os.getenv("ANTHROPIC_AUTH_TOKEN")
    if api_key:
        headers.append(("x-api-key", api_key))
    if auth_token:
        headers.append(("authorization", f"Bearer {auth_token}"))
    return headers


@router.api_route("/llm/{path:path}", methods=["GET", "HEAD", "POST"])
async def llm_proxy(
    path: str, request: Request, session: SessionScope = Depends(current_session)
) -> Response:
    """Forward an LLM call with the server's own credential."""
    global _llm_client
    path = path.strip("/")
    if not path and request.method != "POST":
        return Response(status_code=200)  # The CLI's connectivity check.
    if path not in _LLM_PATHS:
        raise HTTPException(404, "Not available to a session")
    if _llm_client is None:
        _llm_client = httpx.AsyncClient(timeout=_LLM_TIMEOUT)
    base_url = os.getenv("ANTHROPIC_BASE_URL") or "https://api.anthropic.com"
    upstream_request = _llm_client.build_request(
        request.method,
        f"{base_url.rstrip('/')}/{path}",
        params=request.query_params.multi_items(),
        headers=_llm_headers(request),
        content=await request.body(),
    )
    try:
        upstream = await _llm_client.send(upstream_request, stream=True)  # pragma: allowlist secret
    except httpx.HTTPError as e:
        logger.error("[SESSION] LLM request failed: %s", type(e).__name__)
        raise HTTPException(502, f"LLM endpoint unreachable: {type(e).__name__}") from e
    return StreamingResponse(
        upstream.aiter_raw(),
        status_code=upstream.status_code,
        headers={
            name: value
            for name, value in upstream.headers.items()
            if name.lower() not in _NOT_FORWARDED
        },
        background=BackgroundTask(upstream.aclose),
    )


async def close_llm_client() -> None:
    global _llm_client
    if _llm_client is not None:
        await _llm_client.aclose()
        _llm_client = None


class MemorySearchBody(BaseModel):
    query: str = Field(min_length=1)
    limit: int = Field(5, ge=1, le=50)
    exclude_correlation_id: Optional[str] = None


@router.post("/memory/search")
async def session_memory_search(
    body: MemorySearchBody, session: SessionScope = Depends(current_session)
) -> dict:
    from memory.search import search_memory

    result = await asyncio.to_thread(
        search_memory,
        body.query,
        org_id=session.org_id,
        team_node_id=session.team_node_id,
        exclude_correlation_id=body.exclude_correlation_id,
        limit=body.limit,
    )
    return {"success": True, "result": result}  # pragma: allowlist secret


class GraphBody(BaseModel):
    service: str = Field(min_length=1)


_GRAPH_OPERATIONS = {
    "service": "get_service_information",  # pragma: allowlist secret
    "relationships": "get_component_relationships",
    "kubernetes": "get_kubernetes_status",
}


@router.post("/graph/{operation}")
async def session_graph(
    operation: str, body: GraphBody, session: SessionScope = Depends(current_session)
) -> dict:
    """Fixed knowledge-graph lookups. The graph is shared by the whole deployment."""
    method = _GRAPH_OPERATIONS.get(operation)
    if method is None:
        raise HTTPException(404, "Unknown graph operation")

    def query():
        # One instance: each one opens its own connection pool.
        global _graph_tools
        if _graph_tools is None or not _graph_tools.driver:
            from tools.neo4j_semantic_layer import KubernetesGraphTools  # pragma: allowlist secret

            _graph_tools = KubernetesGraphTools()
        if not _graph_tools.driver:
            raise HTTPException(503, "Neo4j unavailable")  # pragma: allowlist secret
        result = getattr(_graph_tools, method)(body.service)
        return json.loads(json.dumps(result, default=str))  # pragma: allowlist secret

    return {"success": True, "result": await asyncio.to_thread(query)}  # pragma: allowlist secret


@router.get("/k8s-clusters")
async def session_k8s_clusters(
    session: SessionScope = Depends(current_session),
) -> dict:
    if not session.team_token:
        raise HTTPException(503, "No team token for this session")
    base_url = os.getenv("CONFIG_SERVICE_URL", "http://config-service:8080")
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            response = await client.get(
                f"{base_url.rstrip('/')}/api/v1/team/k8s-clusters",
                headers={"Authorization": f"Bearer {session.team_token}"},
            )
        response.raise_for_status()
        return {"success": True, "result": response.json() or []}  # pragma: allowlist secret
    except httpx.HTTPStatusError as e:
        raise HTTPException(
            502, f"config-service returned HTTP {e.response.status_code}"
        ) from e
    except (httpx.HTTPError, ValueError) as e:
        raise HTTPException(
            502, f"config-service request failed: {type(e).__name__}"
        ) from e
