import { appendFileSync } from 'fs';

const API_URL = process.env.LINEAGELENS_BACKEND_URL || process.env.LINEAGELENS_API_URL;
const TOKEN = process.env.LINEAGELENS_API_KEY || process.env.LINEAGELENS_TOKEN;
const changedFiles = (process.env.CHANGED_FILES ?? '').split(',').map(f => f.trim()).filter(Boolean);
if (!API_URL || !TOKEN || !changedFiles.length) process.exit(0);

async function fetchLineage(filePath) {
  const res = await fetch(new URL('/search', API_URL).toString(), {
    method: 'POST', headers: {'Content-Type': 'application/json', Authorization: `Bearer ${TOKEN}`},
    body: JSON.stringify({query: '', filePath, limit: 20}),
  });
  if (!res.ok) return [];
  const data = await res.json();
  return Array.isArray(data.results) ? data.results : [];
}

const allResults = [];
for (const filePath of changedFiles) {
  try { for (const r of await fetchLineage(filePath)) allResults.push({...r, filePath}); }
  catch (err) { console.warn(`LineageLens: fetch failed for ${filePath}: ${err.message}`); }
}
if (!allResults.length) process.exit(0);

const byFile = new Map();
for (const r of allResults) {
  const fp = r.filePath ?? '(unknown)';
  if (!byFile.has(fp)) byFile.set(fp, []);
  byFile.get(fp).push(r);
}

const lines = ['<!-- lineagelens-annotation -->', '## 🔍 LineageLens AI Provenance Report', '', `**${allResults.length} AI-generated block(s)** across **${byFile.size} file(s)**.`];
for (const [filePath, records] of byFile.entries()) {
  lines.push('', `### \`${filePath.split(/[\\/]/).pop() ?? filePath}\``, `<details><summary>${records.length} insertion(s)</summary>`, '');
  for (const r of records) {
    const snippet = (r.snippet ?? '').trim().slice(0, 300);
    lines.push(`- \`${(r.uuid ?? '—').slice(0, 8)}…\` · **${r.model ?? 'unknown'}** · ${r.timestampIso ? new Date(r.timestampIso).toISOString() : '—'}${snippet ? `\n\`\`\`\n${snippet}\n\`\`\`` : ''}`);
  }
  lines.push('</details>');
}
const commentBody = lines.join('\n');
if (process.env.GITHUB_ENV) appendFileSync(process.env.GITHUB_ENV, `LINEAGELENS_COMMENT<<LINEAGELENS_EOF\n${commentBody}\nLINEAGELENS_EOF\n`);
