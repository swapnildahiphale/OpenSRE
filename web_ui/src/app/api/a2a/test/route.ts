import { NextRequest, NextResponse } from 'next/server';
import { BlockedTargetError, guardedFetch } from '@/lib/outboundGuard';
import { requireSession } from '@/lib/requireSession';

export const runtime = 'nodejs';

const MAX_TIMEOUT_SECONDS = 30;
const MAX_RESPONSE_BYTES = 1024 * 1024;
// Headers that change where the request goes or how it is framed.
const RESERVED_HEADERS =
  /^(host|connection|keep-alive|upgrade|te|trailer|transfer-encoding|content-.*|accept-encoding|expect|proxy-.*|forwarded|x-forwarded-.*)$/i;

interface A2AAuth {
  type?: 'none' | 'bearer' | 'apikey' | 'oauth2';
  token?: string;
  apiKey?: string;
  headerName?: string;
  clientId?: string;
  clientSecret?: string;
  tokenUrl?: string;
}

/** A reason the test failed that is safe to show to the caller. */
class TestFailure extends Error {
  constructor(
    message: string,
    readonly status = 200,
  ) {
    super(message);
  }
}

/** Runs one step. The caller learns that it failed, and the server log learns why. */
async function step<T>(name: string, run: () => Promise<T>): Promise<T> {
  try {
    return await run();
  } catch (e) {
    if (e instanceof BlockedTargetError) throw new TestFailure(`${name}: ${e.message}`, 400);
    console.warn(`A2A test: ${name} failed:`, e);
    const timedOut = (e as Error).name === 'TimeoutError';
    throw new TestFailure(`${name}: ${timedOut ? 'connection timeout' : 'connection failed'}`);
  }
}

function parseJson(text: string) {
  try {
    return JSON.parse(text);
  } catch {
    return null;
  }
}

async function authHeaders(auth: A2AAuth, timeLeft: () => number): Promise<Record<string, string>> {
  if (auth.type === 'bearer' && auth.token) return { Authorization: `Bearer ${auth.token}` };

  if (auth.type === 'apikey' && auth.apiKey) {
    const name = auth.headerName || 'X-API-Key';
    if (!/^[A-Za-z0-9_-]+$/.test(name) || RESERVED_HEADERS.test(name)) {
      throw new TestFailure('The API key header name is not allowed', 400);
    }
    return { [name]: auth.apiKey };
  }

  if (auth.type === 'oauth2' && auth.tokenUrl) {
    const tokenUrl = auth.tokenUrl;
    const res = await step('OAuth2 token URL', () =>
      guardedFetch(tokenUrl, {
        method: 'POST',
        headers: { 'Content-Type': 'application/x-www-form-urlencoded' },
        body: new URLSearchParams({
          grant_type: 'client_credentials',
          client_id: auth.clientId || '',
          client_secret: auth.clientSecret || '',
        }).toString(),
        timeoutMs: timeLeft(),
        maxBytes: MAX_RESPONSE_BYTES,
      }),
    );
    const token = parseJson(res.body)?.access_token;
    if (res.status < 200 || res.status > 299 || typeof token !== 'string') {
      throw new TestFailure(`OAuth2 token request failed (HTTP ${res.status})`);
    }
    return { Authorization: `Bearer ${token}` };
  }

  return {};
}

async function testAgent(url: string, auth: A2AAuth, timeoutMs: number): Promise<string> {
  const deadline = performance.now() + timeoutMs;
  const timeLeft = () => Math.max(0, Math.ceil(deadline - performance.now()));
  const headers = await authHeaders(auth, timeLeft);
  const res = await step('Agent URL', () =>
    guardedFetch(url, {
      method: 'POST',
      headers: { ...headers, 'Content-Type': 'application/json' },
      body: JSON.stringify({
        jsonrpc: '2.0',
        id: `test-${Date.now()}`,
        method: 'agent/info', // pragma: allowlist secret
        params: {},
      }),
      timeoutMs: timeLeft(),
      maxBytes: MAX_RESPONSE_BYTES,
    }),
  );

  if (res.status >= 300 && res.status < 400) {
    throw new TestFailure(
      `The agent answered with a redirect (HTTP ${res.status}), which is not followed. Use the final URL.`,
    );
  }
  if (res.status < 200 || res.status > 299) throw new TestFailure(`Connection failed: HTTP ${res.status}`);
  const data = parseJson(res.body);
  if (data?.jsonrpc !== '2.0' || !(data.result || data.error)) {
    throw new TestFailure('Connected, but the response is not A2A JSON-RPC');
  }
  if (!data.error) return 'Connection successful! Agent is reachable.';
  const code = Number.isSafeInteger(data.error.code) ? ` (code ${data.error.code})` : '';
  return `Connected. The agent answered with a JSON-RPC error${code}.`;
}

export async function POST(request: NextRequest) {
  const refused = await requireSession(request);
  if (refused) return refused;

  const config = await request.json().catch(() => null);
  if (typeof config?.url !== 'string' || !config.url) {
    return NextResponse.json({ success: false, message: 'URL is required' }, { status: 400 });
  }
  const seconds = Number(config.timeout) > 0 ? Number(config.timeout) : 10;
  const timeoutMs = Math.ceil(Math.min(seconds, MAX_TIMEOUT_SECONDS) * 1000);

  try {
    const message = await testAgent(config.url, config.auth ?? {}, timeoutMs);
    return NextResponse.json({ success: true, message }); // pragma: allowlist secret
  } catch (e) {
    if (e instanceof TestFailure) {
      return NextResponse.json({ success: false, message: e.message }, { status: e.status });
    }
    console.error('A2A test error:', e);
    return NextResponse.json({ success: false, message: 'Test failed' }, { status: 500 });
  }
}
