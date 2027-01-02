import { NextRequest, NextResponse } from 'next/server';

// Needed before sign-in. Everything else under /api needs a credential.
const PUBLIC_PATHS = new Set([
  '/api/health',
  '/api/sso/config',
  '/api/session/login',
  '/api/session/logout',
]);
const isPublic = (path: string) => PUBLIC_PATHS.has(path) || path.startsWith('/api/auth/');

/**
 * Refuses API calls without a credential, so a new route is not public by accident.
 * It does not verify the credential: the service behind the route does that, and a route
 * without one calls requireSession().
 */
export function proxy(req: NextRequest) {
  if (
    isPublic(req.nextUrl.pathname) ||
    req.cookies.get('opensre_session_token')?.value ||
    req.headers.get('authorization') ||
    req.headers.get('x-admin-token') // pragma: allowlist secret
  ) {
    return NextResponse.next();
  }
  return NextResponse.json({ error: 'Not authenticated' }, { status: 401 });
}

export const config = {
  // Next.js cuts request bodies to 10 MB when this runs. The upload route checks the
  // session itself.
  matcher: ['/api/((?!team/knowledge/upload$).*)'],
};
