"""Minimal config-service stub for Kind sandbox E2E (single planner agent)."""

from fastapi import FastAPI

app = FastAPI()

MINIMAL = {
    "effective_config": {
        "entrance_agent": "planner",
        "agents": {
            "planner": {
                "enabled": True,  # pragma: allowlist secret
                "max_turns": 8,
                "model": {"name": "inherit"},
                "tools": {"enabled": ["Bash", "Read"], "disabled": []},
                "prompt": {
                    "system": "You are a concise SRE assistant. Use Bash when asked to run shell commands."
                },
            }
        },
    }
}


@app.get("/health")
async def health():
    return {"status": "ok"}


@app.get("/api/v1/config/me")
@app.get("/api/v1/config/me/effective")
async def config_me():
    return MINIMAL


@app.post("/api/v1/internal/team-tokens")
async def team_token():
    """Each sandbox gets a team token; this stub accepts any."""
    return {"token": "kind-e2e-team-token"}
