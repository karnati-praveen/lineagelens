import { CaptureRecord } from '../store';
import { redactSecrets } from '../secrets';
export type IngestCapability = 'legacy' | 'evidence-v2';
export interface PayloadOptions {workspaceId: string; redact: boolean; capability: IngestCapability;}
export function buildIngestPayload(
  record: CaptureRecord,
  opts: PayloadOptions,
): Record<string, unknown> {
  const insertedText = opts.redact ? redactSecrets(record.insertedCode).text : record.insertedCode;
  const base: Record<string, unknown> = {id: record.id, timestampIso: record.timestamp, filePath: record.filePath, insertedText, netAddedLines: record.linesAdded, workspaceId: opts.workspaceId, languageId: record.language, captureStatus: 'file_diff', source: { shim: 'lineagelens-base-extension', ide: 'vscode' },};
  if (opts.capability === 'legacy') {return base;}
  return {
    ...base,
    schemaVersion: record.schemaVersion ?? null,
    confidence: record.confidence ?? null,
    detectedSource: record.source ?? null,
    startLine: record.startLine ?? null,
    endLine: record.endLine ?? null,
    rangeContentHash: record.rangeContentHash ?? null,
    lineageState: record.lineageState ?? null,
    reviewState: record.reviewState ?? null,
    reviewNote: record.reviewNote ?? null,
    gitBranch: record.gitBranch ?? null,
    gitCommit: record.gitCommit ?? null,
    eventHash: record.eventHash ?? null,
    prevHash: record.prevHash ?? null,
    riskSignals: record.riskSignals ?? [],
  };
}
