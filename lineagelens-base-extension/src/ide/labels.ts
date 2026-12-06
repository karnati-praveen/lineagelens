import { CaptureRecord, CaptureSource, LineageState, ReviewState, RiskSignal } from '../store';
export function sourceLabel(source: CaptureSource): string {return source === 'ai' ? '🤖 AI' : source === 'paste' ? '📋 Paste' : '❓ Unknown';}
export function reviewLabel(state: ReviewState | undefined, capitalize = false): string {
  let label: string;
  switch (state) {case 'reviewed': label = 'reviewed'; break; case 'needs_changes': label = 'needs changes'; break; case 'rejected': label = 'rejected'; break; case 'accepted': label = 'accepted'; break; default: label = 'unreviewed'; break;}
  return capitalize ? label.charAt(0).toUpperCase() + label.slice(1) : label;
}
function originPrefix(source: CaptureSource): string {return source === 'ai' ? 'AI capture' : source === 'paste' ? 'Pasted capture' : 'Capture';}
function statusSegment(reviewState: ReviewState | undefined, lineage: LineageState): string {
  switch (reviewState) {
    case 'reviewed': return 'reviewed';
    case 'needs_changes': return 'needs changes';
    case 'rejected': return 'rejected';
    case 'accepted': return 'accepted';
    default:
      if (lineage === 'moved') { return 'moved since capture'; }
      if (lineage === 'modified') { return 'modified since capture'; }
      if (lineage === 'deleted') { return 'no longer present'; }
      return 'unreviewed';
  }
}
function riskSegment(signals: RiskSignal[] | undefined): string {
  if (!signals || signals.length === 0) { return ''; }
  const top = signals[0]; // evaluateRisk returns signals sorted high→low severity
  const extra = signals.length > 1 ? ` +${signals.length - 1}` : '';
  return ` · risk: ${top.label}${extra}`;
}
export function codeLensTitle(
  record: Pick<CaptureRecord, 'source' | 'linesAdded' | 'reviewState' | 'riskSignals'>,
  lineage: LineageState,
): string {
  const lines = `${record.linesAdded} line${record.linesAdded === 1 ? '' : 's'}`;
  return `$(sparkle) ${originPrefix(record.source)} · ${lines} · ${statusSegment(record.reviewState, lineage)}${riskSegment(record.riskSignals)}`;
}
export function hoverMarkdown(record: CaptureRecord, lineage: LineageState): string {
  const pct = Math.round((record.confidence ?? 0.5) * 100);
  const status = statusSegment(record.reviewState, lineage);
  const when = (() => {try { return new Date(record.timestamp).toISOString(); } catch { return record.timestamp; }})();
  const lines = [
    `**${originPrefix(record.source)}** — \`${record.fileName}\``,
    '',
    `- **When:** ${when}`,
    `- **Source:** ${sourceLabel(record.source)} (${pct}% confidence — inferred)`,
    `- **Lines:** +${record.linesAdded}`,
    `- **Status:** ${status}`,
  ];
  if (record.riskSignals && record.riskSignals.length) {
    lines.push(
      `- **Risk signals:** ${record.riskSignals.map((s) => `${s.label} (${s.severity})`).join(', ')}`,
    );
  }
  lines.push('- **Detection:** file diff (observed); AI origin inferred');
  lines.push('');
  lines.push('_Open the LineageLens receipt for full detail._');
  return lines.join('\n');
}
