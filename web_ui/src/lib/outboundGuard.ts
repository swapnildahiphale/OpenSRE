/**
 * Server-side requests to URLs that users can set (SSRF protection).
 *
 * The Python services use the same rules: keep this in step with
 * sre-agent/outbound_guard.py. test-infra/outbound_guard_cases.json tests both.
 */
import { lookup } from 'node:dns/promises';
import http from 'node:http';
import https from 'node:https';
import { BlockList, isIP, isIPv4, type LookupFunction } from 'node:net';

/** The target is not allowed. The message is safe to show to the caller. */
export class BlockedTargetError extends Error {}

type Network = { list: BlockList; prefix: number };

function network(cidr: string): Network {
  const [address, bits] = cidr.split('/');
  const family = isIP(address);
  const size = family === 4 ? 32 : 128;
  const prefix = bits === undefined ? size : Number(bits);
  if (!family || !/^\d+$/.test(bits ?? '0') || prefix > size) throw new Error('not an address or network');
  const list = new BlockList();
  list.addSubnet(address, prefix, family === 4 ? 'ipv4' : 'ipv6');
  return { list, prefix };
}

const inNetwork = (address: string, { list }: Network) =>
  list.check(address, isIPv4(address) ? 'ipv4' : 'ipv6');

const NON_PUBLIC = [
  '0.0.0.0/8',
  '10.0.0.0/8',
  '100.64.0.0/10',
  '127.0.0.0/8',
  '169.254.0.0/16',
  '172.16.0.0/12',
  '192.0.0.0/24',
  '192.0.2.0/24',
  '192.88.99.0/24',
  '192.168.0.0/16',
  '198.18.0.0/15',
  '198.51.100.0/24',
  '203.0.113.0/24',
  '224.0.0.0/4',
  '240.0.0.0/4',
  '168.63.129.16/32',
  '2001::/23',
  '2001:db8::/32',
  '2002::/16',
  '3fff::/20',
].map(network);
const PUBLIC_IPV6 = network('2000::/3');

// These give out cloud credentials, so only an entry for the address itself permits them.
const METADATA = [
  '169.254.0.0/16',
  '100.100.100.200/32',
  '168.63.129.16/32',
  'fe80::/10',
  'fd00:ec2::254/128',
  'fd20:ce::254/128',
].map(network);
const METADATA_HOSTS = new Set([
  'metadata',
  'metadata.google.internal',
  'metadata.goog',
  'instance-data',
  'instance-data.ec2.internal',
]);

const normalizeHost = (host: string) =>
  host
    .trim()
    .toLowerCase()
    .replace(/^\[|\]$/g, '')
    .replace(/\.$/, '');

function readAllowlist() {
  const hosts = new Set<string>();
  const networks: Network[] = [];
  for (const raw of (process.env.OUTBOUND_PRIVATE_ALLOWLIST ?? '').split(',')) {
    const entry = normalizeHost(raw);
    if (!entry) continue;
    try {
      if (isIP(entry) || entry.includes('/')) networks.push(network(entry));
      else if (/^[a-z0-9_.-]+$/.test(entry)) hosts.add(entry);
      else throw new Error('not a hostname');
    } catch {
      console.error(`OUTBOUND_PRIVATE_ALLOWLIST: ignoring invalid entry "${entry}"`);
    }
  }
  return { hosts, networks };
}

/** The IPv4 address inside an IPv4-mapped or NAT64 IPv6 address, which is where it connects. */
function embeddedIPv4(address: string): string | null {
  // The URL parser gives IPv6 addresses one canonical spelling.
  const canonical = new URL(`http://[${address}]/`).hostname.slice(1, -1);
  const match = /^(?:::ffff:|64:ff9b::)(?:([0-9a-f]{1,4}):)?([0-9a-f]{1,4})$/.exec(canonical);
  if (!match) return null;
  const [high, low] = [parseInt(match[1] ?? '0', 16), parseInt(match[2], 16)];
  return [high >> 8, high & 255, low >> 8, low & 255].join('.');
}

export function addressAllowed(rawAddress: string, rawHost = ''): boolean {
  let address = rawAddress.split('%')[0];
  if (!isIP(address)) return false;
  if (!isIPv4(address)) address = embeddedIPv4(address) ?? address;

  const { hosts, networks } = readAllowlist();
  const metadata = METADATA.filter((n) => inNetwork(address, n));
  if (networks.some((n) => inNetwork(address, n) && metadata.every((m) => n.prefix >= m.prefix))) {
    return true; // pragma: allowlist secret
  }
  if (metadata.length) return false;
  if (hosts.has(normalizeHost(rawHost))) return true; // pragma: allowlist secret
  if (!isIPv4(address) && !inNetwork(address, PUBLIC_IPV6)) return false;
  return !NON_PUBLIC.some((n) => inNetwork(address, n));
}

/** Parses the URL and returns the addresses it may connect to. */
export async function resolveTarget(rawUrl: string) {
  let url: URL;
  try {
    url = new URL(rawUrl);
  } catch {
    throw new BlockedTargetError('The URL is not valid');
  }
  if (url.protocol !== 'http:' && url.protocol !== 'https:') {
    throw new BlockedTargetError('Only http and https URLs are allowed');
  }
  if (url.username || url.password) {
    throw new BlockedTargetError('The URL must not contain a username or password');
  }

  const host = normalizeHost(url.hostname);
  if (METADATA_HOSTS.has(host) && !readAllowlist().hosts.has(host)) {
    throw new BlockedTargetError('The URL points to a cloud metadata service');
  }
  const family = isIP(host);
  const addresses = family ? [{ address: host, family }] : await lookup(host, { all: true }); // pragma: allowlist secret
  if (!addresses.length || !addresses.every(({ address }) => addressAllowed(address, host))) {
    console.warn(`Refused outbound request: ${host} is private or internal`);
    throw new BlockedTargetError(
      'The URL points to a private or internal address. ' +
        'An operator can permit it with OUTBOUND_PRIVATE_ALLOWLIST',
    );
  }
  return { url, addresses };
}

export type GuardedResponse = { status: number; contentType: string; body: string };

/**
 * Sends one request. Never follows redirects, connects only to the addresses that were
 * checked, and stops after `timeoutMs` or `maxBytes`.
 */
export async function guardedFetch(
  rawUrl: string,
  options: {
    method?: string;
    headers?: Record<string, string>;
    body?: string;
    timeoutMs: number;
    maxBytes: number;
  },
): Promise<GuardedResponse> {
  const signal = AbortSignal.timeout(options.timeoutMs);
  const aborted = new Promise<never>((_, reject) => {
    signal.addEventListener('abort', () => reject(signal.reason), { once: true }); // pragma: allowlist secret
  });
  // The DNS lookup cannot be cancelled, so stop waiting for it instead.
  const { url, addresses } = await Promise.race([resolveTarget(rawUrl), aborted]);

  // Connecting to the checked addresses is what defeats DNS rebinding.
  const pinned: LookupFunction = (_host, lookupOptions, callback) => {
    if (lookupOptions.all) callback(null, addresses);
    else callback(null, addresses[0].address, addresses[0].family);
  };

  const response = new Promise<GuardedResponse>((resolve, reject) => {
    const request = (url.protocol === 'https:' ? https : http).request(
      url,
      {
        method: options.method ?? 'GET',
        headers: {
          ...options.headers,
          'Accept-Encoding': 'identity',
          ...(options.body === undefined
            ? {}
            : { 'Content-Length': String(Buffer.byteLength(options.body)) }),
        },
        agent: false,
        lookup: pinned,
        signal,
      },
      (res) => {
        const chunks: Buffer[] = [];
        let size = 0;
        res.on('data', (chunk: Buffer) => {
          size += chunk.length;
          if (size <= options.maxBytes) {
            chunks.push(chunk);
            return;
          }
          reject(new Error('Response is too large'));
          request.destroy();
        });
        res.on('end', () =>
          resolve({
            status: res.statusCode ?? 0,
            contentType: res.headers['content-type'] ?? '',
            body: Buffer.concat(chunks).toString('utf8'),
          }),
        );
        res.on('error', reject);
      },
    );
    request.on('error', reject);
    request.end(options.body);
  });
  return Promise.race([response, aborted]);
}
