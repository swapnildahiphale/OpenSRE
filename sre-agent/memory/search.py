"""Memory recall for one team: similar past episodes and the playbook built from them."""

import logging
from typing import Optional

from .extraction import extract_investigation
from .retrieval import EpisodeRetriever
from .store import EpisodeStore
from .strategy import StrategyGenerator

logger = logging.getLogger(__name__)


def search_memory(
    query: str,
    *,
    org_id: str,
    team_node_id: str,
    exclude_correlation_id: Optional[str] = None,
    limit: int = 5,
) -> dict:
    hits = EpisodeRetriever().search(
        query,
        org_id=org_id,
        team_node_id=team_node_id,
        exclude_correlation_id=exclude_correlation_id,
        k=limit,
    )
    logger.info("[MEMORY-SEARCH] query=%r hits=%d", query, len(hits))  # pragma: allowlist secret
    episodes = [
        {
            "correlation_id": h.episode.correlation_id,
            "issue_type": h.episode.issue_type,
            "root_cause": h.episode.root_cause,
            "resolved": h.episode.resolved,
            "summary": h.episode.summary,
            "skills_used": h.episode.skills_used,
            "services": h.services,
            "score": round(h.score, 4),
        }
        for h in hits
    ]
    strategy = ""
    if len(hits) >= 2:
        ext = extract_investigation(query, "", [])
        strategy = StrategyGenerator(store=EpisodeStore()).get_or_generate(
            org_id, team_node_id, ext.issue_type, ext.components, hits
        )
    return {"episodes": episodes, "strategy": strategy}
