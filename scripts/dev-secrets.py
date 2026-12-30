#!/usr/bin/env python3
"""Give the compose stack its own secrets, then run a command with them.

    python3 scripts/dev-secrets.py [COMMAND ...]

Fills in every secret in .env that is missing or still set to a value published in
this repository. Values you chose yourself are never touched. COMMAND then runs
without shell exports of those published values, because Docker Compose prefers the
shell environment over .env.
"""

import base64
import os
import re
import secrets
import sys
from pathlib import Path

ENV_FILE = Path(__file__).resolve().parent.parent / ".env"


def _fernet_key() -> str:
    return base64.urlsafe_b64encode(os.urandom(32)).decode()


def _hex() -> str:
    return secrets.token_hex(32)


SECRETS = {
    "ADMIN_TOKEN": _hex,  # pragma: allowlist secret
    "ENCRYPTION_KEY": _fernet_key,
    "IMPERSONATION_JWT_SECRET": _hex,
    "INTERNAL_SERVICE_SECRET": _hex,
    "INVESTIGATE_AUTH_TOKEN": _hex,
    "JWT_SECRET": _hex,
    "NEO4J_PASSWORD": _hex,  # pragma: allowlist secret
    "POSTGRES_PASSWORD": _hex,
    "TOKEN_PEPPER": _hex,
}
PUBLISHED = {
    "local-admin-token",  # pragma: allowlist secret
    "localdev",  # pragma: allowlist secret
    "localdev-pepper-must-be-32-chars-minimum!!",  # pragma: allowlist secret
    "local-dev-impersonation-secret-32chars!!",  # pragma: allowlist secret
    "local-dev-jwt-secret-change-in-prod",  # pragma: allowlist secret
    "opensre-local-internal-auth-dev-token",  # pragma: allowlist secret
    "opensre-local-investigate-dev-token",  # pragma: allowlist secret
}
PLACEHOLDER = re.compile(r"^(change-?me|generate-with|your-|replace-)", re.IGNORECASE)


def usable(value: str) -> bool:
    value = value.strip()
    return bool(value) and value not in PUBLISHED and not PLACEHOLDER.match(value)


def fill_env_file(path: Path) -> list[str]:
    """Generate unusable secrets in ``path``. Returns the names that changed."""
    lines = path.read_text().splitlines() if path.exists() else []
    changed = []
    for name, generate in SECRETS.items():
        assignment = re.compile(rf"^\s*(?:export\s+)?{name}\s*=(.*)$")
        found = [(i, m[1]) for i, line in enumerate(lines) if (m := assignment.match(line))]
        # Compose uses the last assignment and strips quotes and " # comments".
        current = re.sub(r"\s+#.*$", "", found[-1][1]).strip().strip("'\"") if found else ""
        if usable(current) or usable(os.environ.get(name, "")):
            continue
        for index, _ in reversed(found):
            del lines[index]
        position = found[0][0] if found else len(lines)
        lines.insert(position, f"{name}={generate()}")
        changed.append(name)
    if changed:
        path.write_text("\n".join(lines) + "\n")
    return changed


def main() -> None:
    if not ENV_FILE.exists():
        sys.exit(f"{ENV_FILE} not found. Run: cp .env.example .env")
    changed = fill_env_file(ENV_FILE)
    if changed:
        print(f"dev-secrets: generated {', '.join(changed)} in .env", file=sys.stderr)
    if "TOKEN_PEPPER" in changed:
        print(
            "dev-secrets: team and org tokens issued before this change stop working; "
            "issue new ones from the web console.",
            file=sys.stderr,
        )
    if len(sys.argv) < 2:
        return
    env = {
        name: value
        for name, value in os.environ.items()
        if name not in SECRETS or usable(value)
    }
    os.execvpe(sys.argv[1], sys.argv[1:], env)


if __name__ == "__main__":
    main()
