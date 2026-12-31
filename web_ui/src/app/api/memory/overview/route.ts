import { proxyMemory } from '@/lib/memoryProxy';

export async function GET() {
  return proxyMemory('overview', (result) => ({
    total_episodes: result.total_episodes ?? 0,
    resolved: result.resolved ?? 0,
    unresolved: result.unresolved ?? 0,
    resolution_rate: result.resolution_rate ?? 0,
    episodes_this_week: result.episodes_this_week ?? 0,
    issue_type_counts: result.issue_type_counts ?? [],
    recent_episodes: result.recent_episodes ?? [],
    strategy_count: result.strategy_count ?? 0,
    latest_strategies: result.latest_strategies ?? [],
  }));
}
