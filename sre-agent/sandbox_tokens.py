# Copyright 2026 OpenSRE, Inc.
#
# Licensed under the Business Source License 1.1 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     https://github.com/opensre/opensre/blob/main/LICENSE-ENTERPRISE
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Per-sandbox credentials derived from SANDBOX_TOKEN_SECRET.

Only the agent, the sandbox-router and the warm-pool init container hold the
secret. A sandbox sees nothing but its own derived tokens, which are useless
for any other sandbox and for the agent API. The router accepts only one of them,
the gateway token, and only on its /gateway routes.

Run as a script by the warm-pool init container to write the pod's claim token.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import sys
import time
from pathlib import Path

from runtime_secrets import is_placeholder_secret

MIN_SECRET_LENGTH = 32
# Error detail that tells the agent a claim was lost, not that a credential is wrong.
NOT_CLAIMED = "Sandbox has not been claimed"
GATEWAY_TOKEN_TTL_SECONDS = 24 * 60 * 60  # Same lifetime as the sandbox JWT


def load_token_secret(service_name: str) -> str:
    """Return SANDBOX_TOKEN_SECRET, exiting if it is missing or unsafe."""
    secret = os.getenv("SANDBOX_TOKEN_SECRET", "").strip()
    if len(secret) < MIN_SECRET_LENGTH:
        raise SystemExit(
            f"{service_name}: SANDBOX_TOKEN_SECRET is required and must be at least "
            f"{MIN_SECRET_LENGTH} characters (generate one with: openssl rand -hex 32)"
        )
    if is_placeholder_secret(secret):
        raise SystemExit(
            f"{service_name}: SANDBOX_TOKEN_SECRET is a value published in the "
            "OpenSRE repository (generate one with: openssl rand -hex 32)"
        )
    if secret == os.getenv("INVESTIGATE_AUTH_TOKEN", "").strip():
        raise SystemExit(
            f"{service_name}: SANDBOX_TOKEN_SECRET must differ from INVESTIGATE_AUTH_TOKEN"
        )
    return secret


def _derive(secret: str, purpose: str, *parts: str) -> str:
    if not all(parts):
        raise ValueError(f"cannot derive a {purpose} token from an empty value")
    message = "/".join(("opensre", purpose, "v1", *parts))
    return hmac.new(secret.encode(), message.encode(), hashlib.sha256).hexdigest()


def sandbox_token(secret: str, namespace: str, sandbox_name: str, sandbox_uid: str) -> str:
    """Credential the router presents to one sandbox.

    Kubernetes never reuses a UID, so a recreated sandbox of the same name gets a
    different token.
    """
    return _derive(secret, "sandbox", namespace, sandbox_name, sandbox_uid)


def claim_token(secret: str, namespace: str, pod_name: str) -> str:
    """Single-use credential for claiming one warm-pool pod."""
    return _derive(secret, "claim", namespace, pod_name)


def gateway_token(secret: str, namespace: str, sandbox_name: str, org_id: str) -> str:
    """Expiring credential a sandbox uses to reach k8s-gateway for its own org."""
    if not org_id:
        raise ValueError("org_id is required to issue a gateway token")
    claims = {
        "ns": namespace,
        "sandbox": sandbox_name,
        "org": org_id,
        "exp": int(time.time()) + GATEWAY_TOKEN_TTL_SECONDS,
    }
    body = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode()
    return f"{body}.{_derive(secret, 'k8s-gateway', body)}"


def verify_gateway_token(secret: str, namespace: str, token: str) -> dict | None:
    """Return the claims of a valid, unexpired gateway token, else None."""
    body, _, signature = token.partition(".")
    if not body or not hmac.compare_digest(
        signature.encode(), _derive(secret, "k8s-gateway", body).encode()
    ):
        return None
    claims = json.loads(base64.urlsafe_b64decode(body))
    if claims["ns"] != namespace or claims["exp"] <= time.time():
        return None
    return claims


if __name__ == "__main__":
    token = claim_token(
        load_token_secret("claim-token-init"),
        os.environ["POD_NAMESPACE"],
        os.environ["POD_NAME"],
    )
    target = Path(sys.argv[1])
    target.write_text(token)
    target.chmod(0o400)
