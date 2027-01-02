import { NextRequest, NextResponse } from 'next/server';
import { getConfigServiceBaseUrl, getUpstreamAuthHeaders } from '@/app/api/_utils/upstream';

const refuse = (status: number, message: string) =>
  NextResponse.json({ success: false, error: message, message }, { status });

/** Null when config-service accepts the caller's session, else the response to return. */
export async function requireSession(req: NextRequest): Promise<NextResponse | null> {
  const headers = getUpstreamAuthHeaders(req);
  if (!Object.keys(headers).length) return refuse(401, 'Not authenticated');
  try {
    const res = await fetch(new URL('/api/v1/auth/me', getConfigServiceBaseUrl()), {
      headers,
      cache: 'no-store',
      signal: AbortSignal.timeout(10_000),
    });
    if (res.ok) return null;
    if (res.status === 401 || res.status === 403) return refuse(401, 'Not authenticated');
    console.error(`Session check failed: config-service answered ${res.status}`);
  } catch (e) {
    console.error('Session check failed:', e);
  }
  return refuse(503, 'Could not verify the session. Try again later.');
}
