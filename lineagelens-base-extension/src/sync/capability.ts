import { IngestCapability } from './payload';
export function parseCapability(status: number, body: unknown): IngestCapability {if (status === 200 && body && typeof body === 'object') {const b = body as Record<string, unknown>; const caps = b.capabilities; if (b.evidenceV2 === true || (Array.isArray(caps) && caps.includes('evidence-v2'))) {return 'evidence-v2';}} return 'legacy';}
export type FetchLike = (url: string, init?: {method?: string; headers?: Record<string, string>; body?: string; signal?: AbortSignal;},) => Promise<{ status: number; json: () => Promise<unknown> }>;
export async function detectCapability(
  backendUrl: string,
  fetchImpl?: FetchLike,
): Promise<IngestCapability> {
  const doFetch = fetchImpl ?? (globalThis.fetch as unknown as FetchLike);
  try {
    const resp = await doFetch(`${backendUrl}/ingest/capabilities`, { method: 'GET' });
    let body: unknown = null;
    try {body = await resp.json();} catch {}
    return parseCapability(resp.status, body);
  } catch {
    return 'legacy';
  }
}
