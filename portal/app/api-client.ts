export type Connection = { controlUrl: string; aiUrl: string; launchpadUrl: string; token: string };

export function apiHeaders(connection: Connection, includeBody = false): Record<string, string> {
  return { Authorization: `Bearer ${connection.token}`, ...(includeBody ? { "Content-Type": "application/json" } : {}) };
}

export async function readJson<T>(response: Response): Promise<T> {
  const document = await response.json();
  if (!response.ok) throw new Error(document?.error?.message ?? `Request failed with ${response.status}`);
  return document as T;
}

export async function apiRequest<T>(
  connection: Connection, service: "controlUrl" | "aiUrl" | "launchpadUrl", path: string,
  { method = "GET", body, headers = {}, signal }: { method?: string; body?: unknown; headers?: Record<string, string>; signal?: AbortSignal } = {},
): Promise<T> {
  return readJson<T>(await fetch(`${connection[service]}${path}`, {
    method, headers: { ...apiHeaders(connection, body !== undefined), ...headers },
    body: body === undefined ? undefined : JSON.stringify(body), signal,
  }));
}
