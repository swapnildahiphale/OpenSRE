// @vitest-environment node
import http from 'node:http';
import type { AddressInfo } from 'node:net'; // pragma: allowlist secret
import { NextRequest } from 'next/server';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { POST } from './route';

const SECRET = 'internal-secret-value';
const fetchMock = vi.fn();
let server: http.Server;
let origin: string;
let hits: { url?: string; headers: http.IncomingHttpHeaders; body: string }[];
let respond: http.RequestListener;

const call = async (body: unknown, cookie: string | null = 'opensre_session_token=t') => {
  const res = await POST(
    new NextRequest('http://console.test/api/a2a/test', {
      method: 'POST',
      headers: cookie ? { cookie } : {},
      body: typeof body === 'string' ? body : JSON.stringify(body),
    }),
  );
  const text = await res.text();
  return { status: res.status, text, json: JSON.parse(text) };
};
const json = (value: unknown): http.RequestListener => (_req, res) => {
  res.setHeader('Content-Type', 'application/json');
  res.end(JSON.stringify(value));
};

beforeEach(async () => {
  hits = [];
  respond = json({ jsonrpc: '2.0', id: '1', result: { name: SECRET } });
  server = http.createServer(async (req, res) => {
    let body = '';
    for await (const chunk of req) body += chunk;
    hits.push({ url: req.url, headers: req.headers, body });
    respond(req, res);
  });
  await new Promise<void>((resolve) => server.listen(0, '127.0.0.1', resolve));
  origin = `http://127.0.0.1:${(server.address() as AddressInfo).port}`; // pragma: allowlist secret

  vi.stubEnv('CONFIG_SERVICE_URL', 'http://config.test');
  vi.stubEnv('OUTBOUND_PRIVATE_ALLOWLIST', '127.0.0.1');
  fetchMock.mockReset().mockImplementation(async () => Response.json({ role: 'team' }));
  vi.stubGlobal('fetch', fetchMock);
  vi.spyOn(console, 'warn').mockImplementation(() => {});
  vi.spyOn(console, 'error').mockImplementation(() => {});
});
afterEach(async () => {
  vi.unstubAllEnvs();
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
  server.closeAllConnections();
  await new Promise((resolve) => server.close(resolve));
});

describe('session', () => {
  it('is required', async () => {
    expect((await call({ url: origin }, null)).status).toBe(401);
    expect(hits).toHaveLength(0);
  });

  it.each([
    [401, 401],
    [403, 401],
    [500, 503],
  ])('config-service answering %i gives %i', async (upstream, expected) => {
    fetchMock.mockImplementation(async () => new Response('{}', { status: upstream }));
    expect((await call({ url: origin })).status).toBe(expected);
    expect(hits).toHaveLength(0);
  });

  it('fails closed when config-service is unreachable', async () => {
    fetchMock.mockRejectedValue(new TypeError('fetch failed'));
    expect((await call({ url: origin })).status).toBe(503);
    expect(hits).toHaveLength(0);
  });
});

describe('targets', () => {
  it.each([
    'http://169.254.169.254/latest/meta-data/',
    'http://localhost:8080/', // pragma: allowlist secret
    'http://10.0.0.1/',
    'http://[::1]/',
    'http://metadata.google.internal/',
    'file:///etc/passwd',
  ])('refuses %s as agent and token URL', async (url) => {
    vi.stubEnv('OUTBOUND_PRIVATE_ALLOWLIST', '');
    for (const body of [
      { url },
      { url: 'https://agent.example', auth: { type: 'oauth2', tokenUrl: url } },
    ]) {
      const res = await call(body);
      expect(res.status).toBe(400);
      expect(res.json.success).toBe(false);
    }
  });

  it('does not follow a redirect from the agent or the token URL', async () => {
    respond = (_req, res) =>
      res.writeHead(307, { Location: 'http://169.254.169.254/' }).end(SECRET);
    const agent = await call({ url: origin });
    expect(agent.json.message).toContain('redirect');
    const token = await call({ url: origin, auth: { type: 'oauth2', tokenUrl: `${origin}/t` } });
    expect(token.json.success).toBe(false);
    expect(hits.map((h) => h.url)).toEqual(['/', '/t']);
    expect(agent.text + token.text).not.toContain(SECRET);
  });
});

describe('result', () => {
  it('succeeds for a working agent and sends the credential', async () => {
    const res = await call({ url: origin, auth: { type: 'bearer', token: 'abc' }, timeout: 300 });
    expect(res.json).toEqual({
      success: true, // pragma: allowlist secret
      message: 'Connection successful! Agent is reachable.',
    });
    expect(hits[0].headers.authorization).toBe('Bearer abc');
    expect(JSON.parse(hits[0].body).method).toBe('agent/info'); // pragma: allowlist secret
  });

  it('uses the OAuth2 token', async () => {
    respond = (req, res) =>
      json(
        req.url === '/token'
          ? { access_token: 'minted' }
          : { jsonrpc: '2.0', result: { ok: true } }, // pragma: allowlist secret
      )(req, res);
    const auth = { type: 'oauth2', tokenUrl: `${origin}/token`, clientId: 'a&b', clientSecret: 's' };
    expect((await call({ url: `${origin}/agent`, auth })).json.success).toBe(true); // pragma: allowlist secret
    expect(hits[0].body).toContain('client_id=a%26b');
    expect(hits[1].headers.authorization).toBe('Bearer minted');
  });

  it('has one deadline for the token request and the agent request', async () => {
    respond = (req, res) => {
      const answer = json(req.url === '/token' ? { access_token: 'minted' } : { jsonrpc: '2.0', result: {} });
      setTimeout(() => answer(req, res), 400);
    };
    const auth = { type: 'oauth2', tokenUrl: `${origin}/token` };
    const started = performance.now();
    const res = await call({ url: `${origin}/agent`, auth, timeout: 0.6 });
    expect(performance.now() - started).toBeLessThan(780);
    expect(res.json).toEqual({ success: false, message: 'Agent URL: connection timeout' });
    expect(hits.map((h) => h.url)).toEqual(['/token', '/agent']);
  });

  it.each<[string, http.RequestListener]>([
    ['an agent error', json({ jsonrpc: '2.0', error: { code: SECRET, message: SECRET } })],
    ['another JSON document', json({ secret: SECRET })],
    ['text', (_req, res) => res.end(SECRET)],
    ['a failure', (_req, res) => res.writeHead(500, SECRET).end(SECRET)],
    ['a huge body', (_req, res) => res.end(SECRET.repeat(100_000))],
    ['a dropped connection', (_req, res) => res.destroy()],
  ])('never repeats %s', async (_name, listener) => {
    respond = listener;
    const res = await call({ url: origin });
    expect(res.text).not.toContain(SECRET);
    expect(res.text).not.toContain('127.0.0.1');
  });

  it.each(['Host', 'Content-Length', 'Transfer-Encoding', 'X-Forwarded-For', 'a b', 'X\r\nY'])(
    'refuses the API key header name %j',
    async (headerName) => {
      const res = await call({ url: origin, auth: { type: 'apikey', apiKey: 'k', headerName } });
      expect(res.status).toBe(400);
      expect(hits).toHaveLength(0);
    },
  );

  it('accepts a normal API key header', async () => {
    await call({ url: origin, auth: { type: 'apikey', apiKey: 'k', headerName: 'X-Agent-Key' } });
    expect(hits[0].headers['x-agent-key']).toBe('k');
  });

  it.each(['', 'null', '{}', '{"url":5}'])('answers 400 for the body %j', async (body) => {
    expect((await call(body)).status).toBe(400);
  });
});
