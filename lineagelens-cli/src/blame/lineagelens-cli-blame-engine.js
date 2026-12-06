'use strict';
function normLine(line) {return String(line).replace(/\s+/g, ' ').trim();}
function isSignificantLine(norm) {if (norm.length < 8) return false; if (!/[a-zA-Z0-9]/.test(norm)) return false; return true;}
function normalizeRecords(text) {
  const trimmed = String(text).trim();
  if (!trimmed) return { records: [], format: 'empty', warnings: [] };
  let parsed = null;
  try {parsed = JSON.parse(trimmed);} catch {parsed = null;}
  if (Array.isArray(parsed)) {return { records: parsed.map(fromCaptureRecord).filter(Boolean), format: 'extension-export', warnings: [] };}
  if (parsed && typeof parsed === 'object' && Array.isArray(parsed.results)) {return { records: parsed.results.map(fromSearchResult).filter(Boolean), format: 'backend-search', warnings: [] };}
  const records = [];
  const warnings = [];
  let agentTraceLines = 0;
  for (const line of trimmed.split(/\r?\n/)) {
    const l = line.trim();
    if (!l) continue;
    let doc;
    try {doc = JSON.parse(l);} catch {warnings.push('Skipped a line that is not valid JSON.'); continue;}
    if (doc && Array.isArray(doc.files)) {agentTraceLines++; for (const rec of fromAgentTraceDoc(doc)) records.push(rec);} else if (doc && typeof doc === 'object' && (doc.insertedCode || doc.insertedText)) {const rec = fromCaptureRecord(doc); if (rec) records.push(rec);}
  }
  if (agentTraceLines > 0) {warnings.push('Agent Trace input carries only a 120-char code preview per record; ' + 'attribution is best-effort. Use the extension JSON export or backend API for full matching.',);}
  return { records, format: agentTraceLines > 0 ? 'agent-trace' : 'jsonl', warnings };
}
function fromCaptureRecord(r) {
  if (!r || typeof r !== 'object') return null;
  const insertedCode = r.insertedCode || r.insertedText || '';
  if (!insertedCode) return null;
  return {id: r.id || r.uuid || null, filePath: r.filePath || '', insertedCode, model: r.modelName || r.model || (r.provenance && r.provenance.modelName) || null, timestamp: r.timestamp || r.timestampIso || null, confidence: typeof r.confidence === 'number' ? r.confidence : null, source: r.source || 'unknown', contentTruncated: false,};
}
function fromSearchResult(item) {
  if (!item || typeof item !== 'object') return null;
  const rec = item.record || {};
  const insertedCode = rec.insertedCode || item.snippet || '';
  if (!insertedCode) return null;
  return {id: item.uuid || rec.uuid || null, filePath: item.filePath || rec.filePath || '', insertedCode, model: item.model || rec.modelName || null, timestamp: item.timestampIso || rec.timestampIso || null, confidence: null, source: 'backend', contentTruncated: !rec.insertedCode && insertedCode.length >= 700,};
}
function fromAgentTraceDoc(doc) {
  const out = [];
  const meta = doc.metadata || {};
  const fullCode = meta['lineagelens.insertedCode'];
  const preview = meta['lineagelens.insertedCodePreview'];
  let insertedCode = '';
  let truncated = false;
  if (typeof fullCode === 'string' && fullCode.trim()) {insertedCode = fullCode;} else if (typeof preview === 'string' && preview) {let lines = preview.split('↵'); truncated = preview.length >= 120; if (truncated && lines.length > 1) lines = lines.slice(0, -1); insertedCode = lines.join('\n');}
  if (!insertedCode.trim()) return out;
  const conf = meta['lineagelens.confidence'];
  for (const file of doc.files) {
    if (!file || !file.path) continue;
    const conv = Array.isArray(file.conversations) ? file.conversations[0] : null;
    const contributor = (conv && conv.contributor) || {};
    out.push({
      id: doc.id || null,
      filePath: file.path,
      insertedCode,
      model: contributor.model_id || null,
      timestamp: doc.timestamp || null,
      confidence: conf && typeof conf.score === 'number' ? conf.score : null,
      source: contributor.type || 'unknown',
      contentTruncated: truncated,
      promptSummary: meta['lineagelens.promptSummary'] || null,
      reviewed: typeof meta['lineagelens.reviewed'] === 'boolean' ? meta['lineagelens.reviewed'] : null,
    });
  }
  return out;
}
function normPath(p) {return String(p || '').replace(/\\/g, '/').toLowerCase();}
function filterRecordsForFile(records, targetPath) {
  const target = normPath(targetPath);
  const base = target.split('/').pop();
  return records.filter((r) => {const rp = normPath(r.filePath); if (!rp) return false; if (rp === target) return true; if (rp.endsWith('/' + base) || target.endsWith('/' + rp.split('/').pop())) {return rp.split('/').pop() === base;} return rp.split('/').pop() === base;});
}
function blameLines(fileText, records, options = {}) {
  const minConfidence = typeof options.minConfidence === 'number' ? options.minConfidence : null;
  const fileLines = String(fileText).split(/\r?\n/);
  const fileNorm = fileLines.map(normLine);
  const attribution = new Array(fileLines.length).fill(null);
  const usable = records
    .filter((r) => r.insertedCode && (minConfidence === null || r.confidence === null || r.confidence >= minConfidence))
    .slice()
    .sort((a, b) => String(a.timestamp || '').localeCompare(String(b.timestamp || '')));
  for (const record of usable) {
    let recLines = record.insertedCode.split(/\r?\n/).map(normLine);
    while (recLines.length && !recLines[0]) recLines.shift();
    while (recLines.length && !recLines[recLines.length - 1]) recLines.pop();
    if (recLines.length === 0) continue;
    if (recLines.length === 1 && !isSignificantLine(recLines[0])) continue;
    const matchedExact = matchContiguous(fileNorm, recLines, attribution, record);
    if (!matchedExact) {matchPartial(fileNorm, recLines, attribution, record);}
  }
  return fileLines.map((text, i) => ({ lineNo: i + 1, text, attribution: attribution[i] }));
}
function matchContiguous(fileNorm, recLines, attribution, record) {
  let found = false;
  const n = fileNorm.length;
  const m = recLines.length;
  for (let i = 0; i + m <= n; i++) {let ok = true; for (let j = 0; j < m; j++) {if (fileNorm[i + j] !== recLines[j]) { ok = false; break; }} if (ok) {found = true; for (let j = 0; j < m; j++) {attribution[i + j] = makeAttribution(record, 'exact');} i += m - 1;}}
  return found;
}
function matchPartial(fileNorm, recLines, attribution, record) {const significant = new Set(recLines.filter(isSignificantLine)); if (significant.size === 0) return; for (let i = 0; i < fileNorm.length; i++) {if (significant.has(fileNorm[i])) {attribution[i] = makeAttribution(record, 'partial');}}}
function makeAttribution(record, matchType) {return {recordId: record.id, model: record.model, timestamp: record.timestamp, confidence: record.confidence, source: record.source, matchType,};}
function computeStats(blame) {
  let total = blame.length;
  if (total > 0 && blame[total - 1].text === '' && !blame[total - 1].attribution) total -= 1;
  let ai = 0;
  let exact = 0;
  let partial = 0;
  const byModel = new Map();
  for (const line of blame) {const a = line.attribution; if (!a) continue; ai++; if (a.matchType === 'exact') exact++; else partial++; const key = a.model || 'unknown-ai'; byModel.set(key, (byModel.get(key) || 0) + 1);}
  return {totalLines: total, aiLines: ai, exactLines: exact, partialLines: partial, percent: total > 0 ? Math.round((ai / total) * 1000) / 10 : 0, byModel: [...byModel.entries()].map(([model, lines]) => ({ model, lines })).sort((a, b) => b.lines - a.lines),};
}
module.exports = {normalizeRecords, filterRecordsForFile, blameLines, computeStats, normLine, isSignificantLine,};
