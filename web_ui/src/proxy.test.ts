// @vitest-environment node
import { NextRequest } from 'next/server';
import { describe, expect, it } from 'vitest';

import { config, proxy } from './proxy';

const status = (path: string, headers: Record<string, string> = {}) =>
  proxy(new NextRequest(`http://console.test${path}`, { headers })).status;

describe('API proxy', () => {
  it.each([
    '/api/a2a',
    '/api/a2a/test',
    '/api/v1/tools/metadata',
    '/api/v1/internal/anything',
    '/api/identity',
    '/api/healthz',
    '/api/session/login/x',
    '/api/a-route-added-later',
  ])('refuses %s without a credential', (path) => {
    expect(status(path)).toBe(401);
    expect(status(path, { cookie: 'opensre_session_token=' })).toBe(401);
  });

  it.each([
    '/api/health',
    '/api/sso/config',
    '/api/session/login',
    '/api/session/logout',
    '/api/auth/login',
    '/api/auth/callback',
    '/api/auth/me',
  ])('leaves %s open for sign-in', (path) => {
    expect(status(path)).toBe(200);
  });

  it.each<Record<string, string>>([
    { cookie: 'opensre_session_token=t' },
    { authorization: 'Bearer t' },
    { 'x-admin-token': 't' }, // pragma: allowlist secret
  ])('passes a request with %j', (headers) => {
    expect(status('/api/a2a/test', headers)).toBe(200);
  });

  it('covers all of /api except the upload route', () => {
    const matcher = new RegExp(`^${config.matcher[0]}$`);
    expect(matcher.test('/api/a2a/test')).toBe(true); // pragma: allowlist secret
    expect(matcher.test('/api/team/knowledge/upload/x')).toBe(true); // pragma: allowlist secret
    expect(matcher.test('/api/team/knowledge/upload')).toBe(false);
  });
});
