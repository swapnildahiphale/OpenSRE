import { proxyMemory } from '@/lib/memoryProxy';

export async function GET() {
  return proxyMemory('strategies', (result) => ({ strategies: result.strategies ?? [] }));
}
