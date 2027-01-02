// @vitest-environment node
import { readFileSync } from 'node:fs';
import http from 'node:http';
import type { AddressInfo } from 'node:net'; // pragma: allowlist secret
import path from 'node:path';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

const dns = vi.hoisted(() => ({ lookup: vi.fn() }));
vi.mock('node:dns/promises', async (original) => {
  const actual = await original<typeof import('node:dns/promises')>();
  return { ...actual, default: actual, lookup: dns.lookup }; // pragma: allowlist secret
});

import { addressAllowed, BlockedTargetError, guardedFetch, resolveTarget } from './outboundGuard';

const cases = JSON.parse(
  readFileSync(path.resolve(__dirname, '../../../test-infra/outbound_guard_cases.json'), 'utf8'),
) as {
  addresses: { address: string; host?: string; allowlist?: string; expect: 'allow' | 'refuse' }[];
  blocked_urls: { url: string }[];
};

const LIMITS = { timeoutMs: 2000, maxBytes: 1000 };
let server: http.Server;
let port: number;
let hits: http.IncomingMessage[];
let respond: http.RequestListener;

beforeEach(async () => {
  hits = [];
  respond = (_req, res) => res.end('ok');
  server = http.createServer((req, res) => {
    hits.push(req);
    respond(req, res);
  });
  await new Promise<void>((resolve) => server.listen(0, '127.0.0.1', resolve));
  port = (server.address() as AddressInfo).port; // pragma: allowlist secret
  const { lookup } = await vi.importActual<typeof import('node:dns/promises')>('node:dns/promises');
  dns.lookup.mockReset().mockImplementation(lookup);
  vi.spyOn(console, 'warn').mockImplementation(() => {});
  vi.spyOn(console, 'error').mockImplementation(() => {});
});
afterEach(async () => {
  vi.unstubAllEnvs();
  vi.restoreAllMocks();
  server.closeAllConnections();
  await new Promise((resolve) => server.close(resolve));
});

describe('address policy', () => {
  it.each(cases.addresses)('$address host=$host allowlist=$allowlist -> $expect', (c) => {
    vi.stubEnv('OUTBOUND_PRIVATE_ALLOWLIST', c.allowlist ?? '');
    expect(addressAllowed(c.address, c.host)).toBe(c.expect === 'allow');
  });

  it.each(cases.blocked_urls)('refuses $url', async ({ url }) => {
    await expect(resolveTarget(url)).rejects.toBeInstanceOf(BlockedTargetError);
  });
});

describe('guardedFetch', () => {
  it('refuses a name when any of its addresses is private', async () => {
    dns.lookup.mockResolvedValue([
      { address: '8.8.8.8', family: 4 },
      { address: '10.0.0.1', family: 4 },
    ]);
    await expect(guardedFetch('http://mixed.example/', LIMITS)).rejects.toBeInstanceOf(
      BlockedTargetError,
    );
  });

  it('connects to the checked address, whatever the name resolves to later', async () => {
    vi.stubEnv('OUTBOUND_PRIVATE_ALLOWLIST', 'agent.example');
    dns.lookup
      .mockResolvedValueOnce([{ address: '127.0.0.1', family: 4 }])
      .mockRejectedValue(new Error('resolved twice'));
    const res = await guardedFetch(`http://agent.example:${port}/x`, LIMITS);
    expect(res).toMatchObject({ status: 200, body: 'ok' });
    expect(dns.lookup).toHaveBeenCalledTimes(1);
    expect(hits[0].headers.host).toBe(`agent.example:${port}`);
  });

  it('does not follow redirects', async () => {
    vi.stubEnv('OUTBOUND_PRIVATE_ALLOWLIST', '127.0.0.1');
    respond = (_req, res) => res.writeHead(302, { Location: '/internal' }).end();
    const res = await guardedFetch(`http://127.0.0.1:${port}/`, LIMITS);
    expect(res.status).toBe(302);
    expect(hits).toHaveLength(1);
  });

  it('stops reading a response over the limit', async () => {
    vi.stubEnv('OUTBOUND_PRIVATE_ALLOWLIST', '127.0.0.1');
    respond = (_req, res) => res.end('x'.repeat(1001));
    await expect(guardedFetch(`http://127.0.0.1:${port}/`, LIMITS)).rejects.toThrow('too large');
  });

  it('limits the whole exchange, not the gap between bytes', async () => {
    vi.stubEnv('OUTBOUND_PRIVATE_ALLOWLIST', '127.0.0.1');
    respond = (_req, res) => {
      const drip = setInterval(() => res.write('.'), 20);
      res.on('close', () => clearInterval(drip));
    };
    await expect(
      guardedFetch(`http://127.0.0.1:${port}/`, { ...LIMITS, timeoutMs: 200 }),
    ).rejects.toMatchObject({ name: 'TimeoutError' });
  });

  it('limits a slow DNS lookup', async () => {
    dns.lookup.mockReturnValue(new Promise(() => {}));
    await expect(
      guardedFetch('http://slow.example/', { ...LIMITS, timeoutMs: 50 }),
    ).rejects.toMatchObject({ name: 'TimeoutError' });
  });
});
