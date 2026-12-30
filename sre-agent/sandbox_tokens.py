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
for any other sandbox, for the router and for the agent API.

Run as a script by the warm-pool init container to write the pod's claim token.
"""

from __future__ import annotations

import hashlib
import hmac
import os
import sys
from pathlib import Path

MIN_SECRET_LENGTH = 32


def load_token_secret(service_name: str) -> str:
    """Return SANDBOX_TOKEN_SECRET, exiting if it is missing or unsafe."""
    secret = os.getenv("SANDBOX_TOKEN_SECRET", "").strip()
    if len(secret) < MIN_SECRET_LENGTH:
        raise SystemExit(
            f"{service_name}: SANDBOX_TOKEN_SECRET is required and must be at least "
            f"{MIN_SECRET_LENGTH} characters (generate one with: openssl rand -hex 32)"
        )
    if secret == os.getenv("INVESTIGATE_AUTH_TOKEN", "").strip():
        raise SystemExit(
            f"{service_name}: SANDBOX_TOKEN_SECRET must differ from INVESTIGATE_AUTH_TOKEN"
        )
    return secret


def _derive(secret: str, purpose: str, namespace: str, name: str) -> str:
    if not namespace or not name:
        raise ValueError("namespace and name are required to derive a sandbox token")
    message = f"opensre/{purpose}/v1/{namespace}/{name}"
    return hmac.new(secret.encode(), message.encode(), hashlib.sha256).hexdigest()


def sandbox_token(secret: str, namespace: str, sandbox_name: str) -> str:
    """Credential the router presents to one sandbox."""
    return _derive(secret, "sandbox", namespace, sandbox_name)


def claim_token(secret: str, namespace: str, pod_name: str) -> str:
    """Single-use credential for claiming one warm-pool pod."""
    return _derive(secret, "claim", namespace, pod_name)


if __name__ == "__main__":
    token = claim_token(
        load_token_secret("claim-token-init"),
        os.environ["POD_NAMESPACE"],
        os.environ["POD_NAME"],
    )
    target = Path(sys.argv[1])
    target.write_text(token)
    target.chmod(0o400)
