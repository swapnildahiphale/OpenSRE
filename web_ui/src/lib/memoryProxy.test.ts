import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

let token: string | undefined;
vi.mock('next/headers', () => ({
  cookies: async () => ({ get: () => (token ? { value: token } : undefined) }),
}));

import { GET as overview } from '@/app/api/memory/overview/route';
import { POST as search } from '@/app/api/memory/search/route';

const fetchMock = vi.fn();
const searchRequest = () =>
  new Request('http://test/api/memory/search', {
    method: 'POST',
    body: JSON.stringify({ query: 'q' }),
  }) as Parameters<typeof search>[0];

beforeEach(() => {
  token = 'session';
  vi.stubGlobal('fetch', fetchMock);
});
afterEach(() => {
  vi.unstubAllGlobals();
  fetchMock.mockReset();
});

describe('memory proxy routes', () => {
  it.each([401, 429, 503])('pass an upstream %i through', async (status) => {
    fetchMock.mockImplementation(
      async () =>
        new Response(JSON.stringify({ detail: 'upstream said no' }), {
          status,
          headers: { 'Retry-After': '7' },
        }),
    );
    for (const res of [await overview(), await search(searchRequest())]) {
      expect(res.status).toBe(status);
      expect(res.headers.get('Retry-After')).toBe('7');
      expect(await res.json()).toEqual({ error: 'upstream said no' });
    }
  });

  it('report an unreachable agent as 503', async () => {
    fetchMock.mockRejectedValue(new TypeError('fetch failed'));
    expect((await overview()).status).toBe(503);
    expect((await search(searchRequest())).status).toBe(503);
  });

  it('return data on success', async () => {
    fetchMock.mockResolvedValue(
      new Response(JSON.stringify({ success: true, result: { episodes: [{ episode_id: 'e' }] } })),  // pragma: allowlist secret
    );
    const res = await search(searchRequest());
    expect(res.status).toBe(200);
    expect(await res.json()).toEqual({ results: [{ episode_id: 'e' }] });
  });

  it('refuse a request without a session', async () => {
    token = undefined;
    expect((await overview()).status).toBe(401);
    expect(fetchMock).not.toHaveBeenCalled();
  });
});
