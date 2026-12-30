#!/usr/bin/env bash
# Make the local databases use the passwords in .env.  # pragma: allowlist secret
#
# Postgres and Neo4j read their password setting only when the data volume is first  # pragma: allowlist secret
# created, so a volume made with the old published default keeps it. Run through  # pragma: allowlist secret
# scripts/dev-secrets.py while both containers are up. Safe to repeat.
set -euo pipefail

ENV_FILE="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)/.env"
read_env() { sed -n "s/^$1=//p" "$ENV_FILE" | tail -1 | tr -d "'\""; }

PG_PASS="${POSTGRES_PASSWORD:-$(read_env POSTGRES_PASSWORD)}"
NEO_USER="${NEO4J_USERNAME:-$(read_env NEO4J_USERNAME)}"  # pragma: allowlist secret
NEO_USER="${NEO_USER:-neo4j}"  # pragma: allowlist secret
NEO_PASS="${NEO4J_PASSWORD:-$(read_env NEO4J_PASSWORD)}"  # pragma: allowlist secret
OLD_PASS=localdev  # pragma: allowlist secret

# The container's Unix socket needs no password. psql reads the value from stdin so
# that it does not show up in the host's process list.
printf '%s\n' "\\set pw '${PG_PASS//\'/\'\'}'" "ALTER ROLE opensre PASSWORD :'pw';" |
  docker exec -i opensre-postgres psql -q -v ON_ERROR_STOP=1 -U opensre -d opensre

cypher() {
  export NEO4J_USERNAME="$NEO_USER" NEO4J_PASSWORD="$1"  # pragma: allowlist secret
  docker exec -i -e NEO4J_USERNAME -e NEO4J_PASSWORD opensre-neo4j cypher-shell -d system --format plain 2>&1  # pragma: allowlist secret
}

for _ in $(seq 1 60); do
  if out="$(echo 'SHOW CURRENT USER YIELD user;' | cypher "$NEO_PASS")"; then
    exit 0
  fi
  case "$out" in
    *"nable to connect"* | *navailable* | *"onnection refused"*) ;;
    # Anything else is a rejected login. Do not retry it: the server locks the user
    # out after three failures.
    *)
      if echo "ALTER CURRENT USER SET PASSWORD FROM '$OLD_PASS' TO '${NEO_PASS//\'/\\\'}';" |
        cypher "$OLD_PASS" >/dev/null; then
        echo "dev-db-passwords: replaced the published Neo4j default password"  # pragma: allowlist secret
        exit 0
      fi
      echo "dev-db-passwords: Neo4j rejects NEO4J_PASSWORD from .env. Set it to the" >&2  # pragma: allowlist secret
      echo "password this opensre-neo4j-data volume was created with." >&2  # pragma: allowlist secret
      exit 1
      ;;
  esac
  sleep 1
done
echo "dev-db-passwords: Neo4j did not become ready: $out" >&2  # pragma: allowlist secret
exit 1
