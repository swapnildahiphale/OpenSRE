#!/usr/bin/env python3
"""Query service relationships from Neo4j knowledge graph."""

import json
import sys
from pathlib import Path

# In simple mode this script runs from a copy in the session's workspace.
for _parent in [*Path(__file__).resolve().parents, Path("/app")]:
    if (_parent / "session_client.py").is_file():
        sys.path.insert(0, str(_parent))
        break
from session_client import call_session, in_session  # noqa: E402


def _query(service_name: str):
    if in_session():
        return call_session("POST", "/graph/relationships", {"service": service_name})
    from tools.neo4j_semantic_layer import KubernetesGraphTools  # pragma: allowlist secret

    return KubernetesGraphTools().get_component_relationships(service_name)


def main():
    service_name = sys.argv[1] if len(sys.argv) > 1 else None
    if not service_name:
        print(json.dumps({"error": "Usage: query_relationships.py <service-name>"}))
        sys.exit(1)

    try:
        result = _query(service_name)
        print(json.dumps({"success": True, "result": result}, indent=2, default=str))
    except Exception as e:
        print(json.dumps({"success": False, "error": str(e)}))
        sys.exit(1)


if __name__ == "__main__":
    main()
