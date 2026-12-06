import { CaptureRecord } from './store';
export const AGENT_TRACE_SPEC_VERSION = '0.1.0';
export const LINEAGELENS_SCHEMA_VERSION = 'lineagelens-agent-trace/1';
function deriveContributorType(confidence: number | undefined, hasModel: boolean,): 'human' | 'ai' | 'mixed' | 'unknown' {if (!hasModel) { return 'unknown'; } if (confidence === undefined) { return 'unknown'; } if (confidence >= 0.7) { return 'ai'; } if (confidence >= 0.3) { return 'mixed'; } return 'unknown';}
function buildPreview(insertedCode: string): string | null {if (!insertedCode) { return null; } return insertedCode.slice(0, 120).replace(/\n/g, '↵');}
export function captureToAgentTraceDoc(
  record: CaptureRecord,
  workspaceId: string,
  exportedAt: string,
): Record<string, unknown> {
  const effectiveType: 'human' | 'ai' | 'mixed' | 'unknown' =
    record.source === 'ai'
      ? deriveContributorType(record.confidence, true)
      : deriveContributorType(record.confidence, false);
  const startLine = 1;
  const endLine = Math.max(1, Number.isFinite(record.linesAdded) ? Math.floor(record.linesAdded) : 1);
  const contributor: Record<string, unknown> = { type: effectiveType };
  const metadata: Record<string, unknown> = {'lineagelens.schemaVersion': LINEAGELENS_SCHEMA_VERSION, 'lineagelens.workspaceId': workspaceId, 'lineagelens.exportedAt': exportedAt, 'lineagelens.confidence': { score: record.confidence, level: null },};
  const preview = buildPreview(record.insertedCode);
  if (preview !== null) {metadata['lineagelens.insertedCodePreview'] = preview;}
  metadata['lineagelens.netAddedLines'] = record.linesAdded;
  const doc: Record<string, unknown> = {version: AGENT_TRACE_SPEC_VERSION, id: record.id, timestamp: record.timestamp, files: [{path: record.filePath, conversations: [{contributor, ranges: [{ start_line: startLine, end_line: endLine }],},],},], metadata,};
  return doc;
}
export function captureStoreTojsonl(records: CaptureRecord[], workspaceId: string,): string {const exportedAt = new Date().toISOString(); const lines = records.map(r => JSON.stringify(captureToAgentTraceDoc(r, workspaceId, exportedAt)),); return lines.join('\n') + (lines.length > 0 ? '\n' : '');}
