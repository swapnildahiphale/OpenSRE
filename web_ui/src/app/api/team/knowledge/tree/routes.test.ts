// @vitest-environment node
import { readdirSync } from 'node:fs';
import { join } from 'node:path';
import { NextRequest } from 'next/server';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

const routes = readdirSync(__dirname, { recursive: true, encoding: 'utf8' }).filter( // pragma: allowlist secret
  (path) => path.endsWith('route.ts'),
);
const fetchMock = vi.fn();
let session: () => Promise<Response>;

async function call(path: string, cookie?: string) {
  const route = await import(join(__dirname, path));
  const method = route.POST ? 'POST' : 'GET';
  const request = new NextRequest('http://console.test/api/team/knowledge/tree', {
    method,
    headers: { ...(cookie ? { cookie } : {}), 'content-type': 'application/json' },
    body: route.POST
      ? JSON.stringify({ question: 'q', query: 'q', tree_name: 't', content: 'c' })
      : undefined,
  });
  return route[method](request, { params: Promise.resolve({ nodeId: 'n' }) });
}
const upstreamCalls = () =>
  fetchMock.mock.calls.map(([url]) => String(url)).filter((url) => !url.includes('/auth/me'));

beforeEach(() => {
  session = async () => Response.json({ role: 'team' });
  vi.stubEnv('CONFIG_SERVICE_URL', 'http://config.test');
  fetchMock
    .mockReset()
    .mockImplementation(async (url) =>
      String(url).includes('/auth/me') ? session() : Response.json({ ok: 1 }),
    );
  vi.stubGlobal('fetch', fetchMock);
  vi.spyOn(console, 'error').mockImplementation(() => {});
});
afterEach(() => {
  vi.unstubAllEnvs();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

it('covers every route', () => expect(routes).toHaveLength(9));

describe.each(routes)('%s', (path) => {
  it('refuses a request without a session', async () => {
    expect((await call(path)).status).toBe(401);
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it('refuses a made-up session', async () => {
    session = async () => new Response('{}', { status: 401 });
    expect((await call(path, 'opensre_session_token=made-up')).status).toBe(401);
    expect(upstreamCalls()).toEqual([]);
  });

  it('refuses when the session cannot be checked', async () => {
    session = async () => Promise.reject(new TypeError('fetch failed'));
    expect((await call(path, 'opensre_session_token=t')).status).toBe(503);
    expect(upstreamCalls()).toEqual([]);
  });

  it('answers a valid session', async () => {
    expect((await call(path, 'opensre_session_token=t')).ok).toBe(true); // pragma: allowlist secret
    expect(upstreamCalls()).toHaveLength(1);
  });
});
