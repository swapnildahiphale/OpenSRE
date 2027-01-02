export interface McpServerForm {
  name: string;
  description: string;
  command: string;
  args: string;
  env: string;
}

export interface McpPreviewTools {
  success: boolean;
  tool_count: number;
  tools: Array<{
    name: string;
    display_name: string;
    description: string;
    category: string;
  }>;
  warnings: string[];
  error?: string;
}

/**
 * `unavailable`: refused before anything ran (disabled, login not allowed, command not
 * allowed, host not supported). The MCP server can still be added.
 * `failed`: preview ran, or should have, and did not list any tools.
 */
export type McpPreviewOutcome =
  | { kind: 'ok'; preview: McpPreviewTools }
  | { kind: 'unavailable'; reason: string }
  | { kind: 'failed'; reason: string };

export function parseArgs(text: string): string[] {
  return text
    .split('\n')
    .map(line => line.trim())
    .filter(line => line.length > 0);
}

export function parseEnv(text: string): Record<string, string> {
  const env: Record<string, string> = {};
  for (const line of parseArgs(text)) {
    if (!line.includes('=')) continue;
    const [key, ...value] = line.split('=');
    env[key.trim()] = value.join('=').trim();
  }
  return env;
}

export async function previewMcpServer(form: McpServerForm): Promise<McpPreviewOutcome> {
  const res = await fetch('/api/team/mcp-servers/preview', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({
      name: form.name || 'Preview',
      description: form.description,
      command: form.command,
      args: parseArgs(form.args),
      env_vars: parseEnv(form.env),
    }),
  });
  const data = await res.json().catch(() => ({}));

  if ([400, 403, 501].includes(res.status)) {
    const reason = typeof data.detail === 'string' ? data.detail : 'MCP preview is not available.';
    return { kind: 'unavailable', reason };
  }
  if (!res.ok || !data.success) {
    const reason = data.error_details || data.error || 'Failed to preview MCP server';
    return { kind: 'failed', reason };
  }
  return { kind: 'ok', preview: data };
}
