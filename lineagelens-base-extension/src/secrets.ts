const REDACTED = '[REDACTED]';
const SECRET_PATTERNS: RegExp[] = [
  /-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----/g,
  /eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}/g, // JWTs
  /sk-ant-[A-Za-z0-9_-]{16,}/g, // Anthropic
  /sk-[A-Za-z0-9_-]{16,}/g, // OpenAI / generic sk- keys
  /AIza[0-9A-Za-z_-]{20,}/g, // Google API keys
  /ya29\.[0-9A-Za-z_-]+/g, // Google OAuth access tokens
  /gh[pousr]_[A-Za-z0-9]{20,}/g, // GitHub tokens
  /github_pat_[A-Za-z0-9_]{20,}/g, // GitHub fine-grained PATs
  /xox[baprs]-[A-Za-z0-9-]{10,}/g, // Slack tokens
  /AKIA[0-9A-Z]{16}/g, // AWS access key IDs
  /\bBearer\s+[A-Za-z0-9._~+/-]{20,}=*/gi, // Bearer tokens
];
export function redactSecrets(text: string): { text: string; count: number } {if (!text) {return { text, count: 0 };} let count = 0; let out = text; for (const pattern of SECRET_PATTERNS) {out = out.replace(pattern, () => {count += 1; return REDACTED;});} return { text: out, count };}
export function containsSecret(text: string): boolean {return redactSecrets(text).count > 0;}
export function redactRecord<T extends { insertedCode: string }>(record: T,): { record: T; count: number } {const { text, count } = redactSecrets(record.insertedCode); if (count === 0) {return { record, count: 0 };} return { record: { ...record, insertedCode: text }, count };}
export function redactRecords<T extends { insertedCode: string }>(records: T[],): { records: T[]; total: number } {let total = 0; const scrubbed = records.map((r) => {const { record, count } = redactRecord(r); total += count; return record;}); return { records: scrubbed, total };}
