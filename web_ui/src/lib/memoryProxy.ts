import { NextResponse } from 'next/server';
import { cookies } from 'next/headers';

const AGENT_URL = process.env.AGENT_SERVICE_URL || 'http://localhost:8000';  // pragma: allowlist secret

/**
 * Call a memory route of the agent with the signed-in user's token.
 * `shape` maps a successful result; any failure keeps its status and message.
 */
export async function proxyMemory(
  path: string,
  // eslint-disable-next-line @typescript-eslint/no-explicit-any
  shape: (result: any) => unknown,
  init?: { method: string; body: unknown },
) {
  const token = (await cookies()).get('opensre_session_token')?.value;
  if (!token) {
    return NextResponse.json({ error: 'Unauthorized' }, { status: 401 });
  }

  let res: Response;
  try {
    res = await fetch(`${AGENT_URL}/memory/${path}`, {
      method: init?.method ?? 'GET',
      headers: {
        Authorization: `Bearer ${token}`,
        ...(init ? { 'Content-Type': 'application/json' } : {}),
      },
      body: init ? JSON.stringify(init.body) : undefined,
    });
  } catch {
    return NextResponse.json({ error: 'The agent service is unavailable' }, { status: 503 });
  }

  const data = await res.json().catch(() => null);
  if (!res.ok || data === null || data.success === false) {
    const message = data?.detail ?? data?.error;
    const retryAfter = res.headers.get('Retry-After');
    return NextResponse.json(
      { error: typeof message === 'string' ? message : 'The memory request failed' },
      {
        status: res.ok ? 502 : res.status,
        headers: retryAfter ? { 'Retry-After': retryAfter } : undefined,
      },
    );
  }
  return NextResponse.json(shape(data.result ?? data));
}
