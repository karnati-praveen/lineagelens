import { LineageState } from '../store';
export interface LocateInput {insertedCode: string; startLine?: number; endLine?: number;}
export interface LocateResult {startLine: number; endLine: number; lineageState: LineageState;}
function normalizeLine(line: string): string {return line.replace(/\s+$/, '');}
function splitLines(text: string): string[] {return text.split(/\r\n|\r|\n/).map(normalizeLine);}
function blockLines(code: string): { lines: string[]; leadingBlanks: number } {const raw = splitLines(code); let start = 0; let end = raw.length; while (start < end && raw[start].trim() === '') { start++; } while (end > start && raw[end - 1].trim() === '') { end--; } return { lines: raw.slice(start, end), leadingBlanks: start };}
function findWindows(docLines: string[], block: string[]): number[] {
  const n = block.length;
  const out: number[] = [];
  if (n === 0 || docLines.length < n) { return out; }
  for (let i = 0; i + n <= docLines.length; i++) {if (docLines[i] !== block[0]) { continue; } let ok = true; for (let j = 1; j < n; j++) {if (docLines[i + j] !== block[j]) { ok = false; break; }} if (ok) { out.push(i); }}
  return out;
}
function clamp(value: number, min: number, max: number): number {if (!Number.isFinite(value)) { return min; } return Math.max(min, Math.min(max, value));}
export function normalizeDocumentLines(documentText: string): string[] {return splitLines(documentText);}
export function locateCaptureFromLines(
  docLines: string[],
  record: LocateInput,
  presentLines?: Set<string>,
): LocateResult {
  const { lines: block, leadingBlanks } = blockLines(record.insertedCode);
  if (block.length === 0) {return {startLine: record.startLine ?? 0, endLine: record.endLine ?? record.startLine ?? 0, lineageState: 'unknown',};}
  const matches = findWindows(docLines, block);
  if (matches.length > 0) {
    const expectedStart =
      record.startLine != null ? record.startLine + leadingBlanks : null;
    const best =
      expectedStart == null
        ? matches[0]
        : matches.reduce((a, b) =>
            Math.abs(b - expectedStart) < Math.abs(a - expectedStart) ? b : a,
          );
    let lineageState: LineageState;
    if (expectedStart == null) {lineageState = 'original';} else {lineageState = best === expectedStart ? 'original' : 'moved';}
    return { startLine: best, endLine: best + block.length - 1, lineageState };
  }
  let present = presentLines;
  if (!present) {present = new Set<string>(); for (const l of docLines) {if (l.trim() !== '') { present.add(l); }}}
  const survives = block.some((l) => l.trim() !== '' && present!.has(l));
  const lastDoc = Math.max(0, docLines.length - 1);
  const recordedStart = clamp(record.startLine ?? 0, 0, lastDoc);
  const recordedEnd = clamp(record.endLine ?? recordedStart, recordedStart, lastDoc);
  return {startLine: recordedStart, endLine: recordedEnd, lineageState: survives ? 'modified' : 'deleted',};
}
export function locateCapture(documentText: string, record: LocateInput): LocateResult {return locateCaptureFromLines(splitLines(documentText), record);}
