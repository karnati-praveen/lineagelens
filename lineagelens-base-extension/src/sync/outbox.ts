export interface OutboxEntry {id: string; payload: object; attempts: number; nextRetryAt: number;}
export const MAX_OUTBOX = 200;
export const RETRY_BASE_MS = 30_000; // 30 s
export const RETRY_MAX_MS = 600_000; // 10 min
export function enqueueEntry(
  entries: OutboxEntry[],
  entry: OutboxEntry,
  max = MAX_OUTBOX,
): OutboxEntry[] {
  const idx = entries.findIndex((e) => e.id === entry.id);
  let next: OutboxEntry[];
  if (idx >= 0) {next = entries.slice(); next[idx] = entry;} else {next = [...entries, entry];}
  const limit = Number.isFinite(max) ? Math.max(0, Math.floor(max)) : MAX_OUTBOX;
  if (next.length > limit) {next = next.slice(next.length - limit);}
  return next;
}
export function backoffDelay(attempts: number, base = RETRY_BASE_MS, max = RETRY_MAX_MS): number {const n = Number.isFinite(attempts) ? Math.max(0, attempts - 1) : 0; return Math.min(base * Math.pow(2, n), max);}
export function dueEntries(entries: OutboxEntry[], now: number): OutboxEntry[] {return entries.filter((e) => e.nextRetryAt <= now);}
