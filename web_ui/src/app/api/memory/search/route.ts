import { NextRequest, NextResponse } from 'next/server';
import { proxyMemory } from '@/lib/memoryProxy';

export async function POST(request: NextRequest) {
  const body = await request.json().catch(() => null);
  if (!body) {
    return NextResponse.json({ error: 'Invalid JSON body' }, { status: 400 });
  }
  return proxyMemory('search', (result) => ({ results: result.episodes ?? [] }), {
    method: 'POST',
    body: { query: body.query ?? body.prompt, limit: body.limit ?? 5 },
  });
}
