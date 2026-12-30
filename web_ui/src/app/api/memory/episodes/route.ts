import { proxyMemory } from '@/lib/memoryProxy';

export async function GET() {
  return proxyMemory('episodes', (result) => ({ episodes: result.episodes ?? [] }));
}
