"""k8s-gateway stub for Kind sandbox E2E.

The real gateway is not built from this repo. This one checks the internal secret
like config-service does and answers for a single made-up remote cluster.
"""

import os
import secrets

from fastapi import Depends, FastAPI, Header, HTTPException, Request

SECRET = os.environ["INTERNAL_SERVICE_SECRET"]
CLUSTER = {"cluster_id": "remote-1", "cluster_name": "remote-demo", "status": "connected"}

app = FastAPI()


def internal_only(x_internal_service: str = Header("")) -> None:
    if not secrets.compare_digest(x_internal_service.encode(), SECRET.encode()):
        raise HTTPException(status_code=403, detail="Invalid internal service secret")


@app.get("/health")
async def health():
    return {"status": "ok"}


@app.get("/internal/clusters", dependencies=[Depends(internal_only)])
async def clusters(org_id: str):
    return {"clusters": [CLUSTER]}


@app.post("/internal/execute", dependencies=[Depends(internal_only)])
async def execute(request: Request):
    body = await request.json()
    print(f"execute org={body['org_id']} {body['command']} {body['params']}")
    if body["cluster_id"] != CLUSTER["cluster_id"]:
        return {"ok": False, "error": "cluster not connected"}
    pod = {"name": "remote-pod-1", "status": "Running", "ready": "1/1", "restarts": 0}
    return {"ok": True, "result": {"pods": [pod]}}  # pragma: allowlist secret
