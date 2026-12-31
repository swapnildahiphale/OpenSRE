import { proxyMemory } from '@/lib/memoryProxy';

export async function GET() {
  return proxyMemory('stats', (result) => ({
    total_episodes: result.total_episodes ?? 0,
    resolved: result.resolved ?? 0,
    issue_types: result.issue_types ?? [],
  }));
}
