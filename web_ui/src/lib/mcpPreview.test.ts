import { afterEach, describe, expect, it, vi } from 'vitest';
import { parseEnv, previewMcpServer } from './mcpPreview';

const form = {
  name: '',
  description: '',
  command: 'npx',
  args: '-y\n\n some-server ',
  env: 'KEY=a=b\nnot a variable',
};

function respond(status: number, body: unknown) {
  const text = typeof body === 'string' ? body : JSON.stringify(body);
  const fetchMock = vi.fn<typeof fetch>(async () => new Response(text, { status }));
  vi.stubGlobal('fetch', fetchMock);
  return fetchMock;
}

afterEach(() => vi.unstubAllGlobals());

describe('previewMcpServer', () => {
  it('sends the parsed form and returns the tools', async () => {
    const preview = { success: true, tool_count: 0, tools: [], warnings: [] };  // pragma: allowlist secret
    const fetchMock = respond(200, preview);
    expect(await previewMcpServer(form)).toEqual({ kind: 'ok', preview });
    expect(JSON.parse(fetchMock.mock.calls[0][1]?.body as string)).toMatchObject({
      name: 'Preview',
      args: ['-y', 'some-server'],
      env_vars: { KEY: 'a=b' },
    });
  });

  it.each([
    [403, 'MCP preview is disabled. To enable it, ...'],
    [403, 'Forbidden for this login'],
    [501, 'MCP preview needs Linux 6.12 or later'],
    [400, "Command 'python' is not allowed for MCP preview."],
  ])('reports %i as unavailable with the reason', async (status, detail) => {
    respond(status, { detail });
    expect(await previewMcpServer(form)).toEqual({ kind: 'unavailable', reason: detail });
  });

  it('reports a server that did not start as failed', async () => {
    respond(200, { success: false, error: 'short', error_details: 'long' });
    expect(await previewMcpServer(form)).toEqual({ kind: 'failed', reason: 'long' });
  });

  it('treats server errors and unreadable answers as failed', async () => {
    respond(502, '<html>');
    expect((await previewMcpServer(form)).kind).toBe('failed');
  });
});

it('parseEnv ignores lines without "="', () => {
  expect(parseEnv(form.env)).toEqual({ KEY: 'a=b' });
});
