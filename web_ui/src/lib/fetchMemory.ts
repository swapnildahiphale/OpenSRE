/** Read a memory route, throwing the server's message when it fails. */
export async function fetchMemory(path: string, init?: RequestInit) {
  const res = await fetch(`/api/memory/${path}`, init);
  const data = await res.json().catch(() => null);
  if (!res.ok || data === null) {
    throw new Error(data?.error ?? `Request failed (${res.status})`);
  }
  return data;
}

export function memoryErrorMessage(e: unknown): string {
  return e instanceof Error ? e.message : 'Request failed';
}
