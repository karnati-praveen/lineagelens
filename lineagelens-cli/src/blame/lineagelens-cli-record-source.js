'use strict';
const fs = require('fs');
const path = require('path');
const { normalizeRecords } = require('./lineagelens-cli-blame-engine');
const {findGitContext, readNotesDocs, readPendingTraces,} = require('../git/lineagelens-cli-git-notes');
function loadRecordsFromFile(inputPath) {const raw = fs.readFileSync(inputPath, 'utf-8'); return normalizeRecords(raw);}
async function loadRecordsFromBackend(backendUrl, token, workspaceId, filePathFilter, extraSearchParams = {}) {
  const url = backendUrl.replace(/\/$/, '') + '/search';
  async function search(body) {
    const resp = await fetch(url, {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        'Authorization': `Bearer ${token}`,
      },
      body: JSON.stringify({ workspaceId, limit: 500, ...extraSearchParams, ...body }),
    });
    if (!resp.ok) {
      throw new Error(`Backend search failed: HTTP ${resp.status} ${await safeText(resp)}`);
    }
    return resp.json();
  }
  if (filePathFilter) {
    const attempts = [{ filePath: filePathFilter }, { filePath: path.basename(filePathFilter) }];
    for (const filter of attempts) {const data = await search(filter); const normalized = normalizeRecords(JSON.stringify(data)); if (normalized.records.length > 0) return normalized;}
    return { records: [], format: 'backend-search', warnings: [] };
  }
  const all = [];
  const warnings = [];
  let offset = 0;
  const MAX_RECORDS = 5000;
  for (;;) {const data = await search({ offset }); const normalized = normalizeRecords(JSON.stringify(data)); all.push(...normalized.records); const got = (data.results || []).length; if (got === 0 || all.length >= MAX_RECORDS || !data.has_more) break; offset += got;}
  if (all.length >= MAX_RECORDS) {
    warnings.push(`Record pull capped at ${MAX_RECORDS}; report may be incomplete.`);
  }
  return { records: all, format: 'backend-search', warnings };
}
async function safeText(resp) {try {return (await resp.text()).slice(0, 200);} catch {return '';}}
async function loadRecords(opts, filePathFilter = null) {
  const backendUrl = opts.url || process.env.LINEAGELENS_URL || '';
  const token = opts.token || process.env.LINEAGELENS_TOKEN || '';
  const workspace = opts.workspace || process.env.LINEAGELENS_WORKSPACE || '';
  const hasServerFilters = !!(opts.reviewStatus || opts.category);
  if (opts.input) {
    if (hasServerFilters) {throw new Error('--review-status and --category require backend mode: ' + 'pass --url/--token/--workspace or set LINEAGELENS_URL / LINEAGELENS_TOKEN / LINEAGELENS_WORKSPACE. ' + '--input mode cannot evaluate server-side filters.',);}
    if (!fs.existsSync(opts.input)) {
      throw new Error(`Records file not found: ${opts.input}`);
    }
    return loadRecordsFromFile(opts.input);
  }
  const extraSearchParams = {};
  if (opts.reviewStatus) extraSearchParams.reviewStatus = opts.reviewStatus;
  if (opts.category) extraSearchParams.category = opts.category;
  if (backendUrl && token) {if (!workspace) {throw new Error('Backend mode requires a workspace id: pass --workspace or set LINEAGELENS_WORKSPACE.');} return loadRecordsFromBackend(backendUrl, token, workspace, filePathFilter, extraSearchParams);}
  const gitCtx = findGitContext(filePathFilter || process.cwd());
  if (gitCtx) {const docs = [...readNotesDocs(gitCtx.repoRoot),...readPendingTraces(gitCtx.gitDir),]; if (docs.length > 0) {const jsonl = docs.map((d) => JSON.stringify(d)).join('\n'); const normalized = normalizeRecords(jsonl); return {records: normalized.records, format: 'git-notes', warnings: [],};}}
  throw new Error(
    'No record source. Either:\n' +
    '  npx lineagelens init        (capture via agent hooks into git notes)\n' +
    '  --input <captures.json>     (VS Code extension: "LineageLens: Export JSON")\n' +
    '  --input <trace.jsonl>       (Agent Trace export)\n' +
    '  --url <backend> --token <jwt> --workspace <id>   (or LINEAGELENS_URL / LINEAGELENS_TOKEN / LINEAGELENS_WORKSPACE)',
  );
}
module.exports = { loadRecords, loadRecordsFromFile, loadRecordsFromBackend };
