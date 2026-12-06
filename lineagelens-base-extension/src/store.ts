import * as vscode from 'vscode';
import * as fs from 'fs';
import * as path from 'path';
import { randomUUID, randomBytes, createCipheriv, createDecipheriv } from 'crypto';
import { rangeContentHash } from './evidence/hash';
import { applyReview } from './review/reviewState';
import { GENESIS_HASH, eventHashFor, sealMissing } from './evidence/hashChain';
import { evaluateRisk } from './risk/rules';
export type CaptureSource = 'ai' | 'paste' | 'unknown';
export type ReviewState = 'unreviewed' | 'reviewed' | 'needs_changes' | 'rejected' | 'accepted';
export type LineageState = 'original' | 'modified' | 'moved' | 'deleted' | 'unknown';
export type RiskSeverity = 'low' | 'medium' | 'high';
export interface RiskSignal {id: string; label: string; category: string; severity: RiskSeverity; message: string;}
export const CAPTURE_SCHEMA_VERSION = 2;
export interface CaptureRecord {
  id: string;
  timestamp: string;
  filePath: string;
  fileName: string;
  language: string;
  insertedCode: string;
  linesAdded: number;
  workspaceFolder: string | null;
  confidence: number;
  source: CaptureSource;
  schemaVersion?: number;
  startLine?: number;
  endLine?: number;
  rangeContentHash?: string;
  lineageState?: LineageState;
  reviewState?: ReviewState;
  reviewNote?: string;
  reviewedAt?: string;
  gitBranch?: string | null;
  gitCommit?: string | null;
  eventHash?: string;
  prevHash?: string;
  riskSignals?: RiskSignal[];
}
const STORE_FILE = 'captures.json';
const DELTA_FILE = 'captures.delta';
const DELTA_COMPACT_THRESHOLD = 100;
const SECRET_KEY_NAME = 'lineagelens.base.captureStoreKey';
const ENC_PREFIX = 'LLENC1:';
function fileKey(filePath: string): string {return process.platform === 'win32' ? filePath.toLowerCase() : filePath;}
function backfillRecord(r: CaptureRecord): CaptureRecord {
  return {
    ...r,
    fileName: r.fileName ?? path.basename(r.filePath ?? '') ?? 'unknown',
    filePath: r.filePath ?? '',
    language: r.language ?? 'text',
    insertedCode: r.insertedCode ?? '',
    confidence: r.confidence ?? 0.5,
    source: (r.source ?? 'unknown') as CaptureSource,
    schemaVersion: r.schemaVersion ?? CAPTURE_SCHEMA_VERSION,
    reviewState: (r.reviewState ?? 'unreviewed') as ReviewState,
    lineageState: (r.lineageState ?? 'unknown') as LineageState,
    rangeContentHash: r.rangeContentHash ?? rangeContentHash(r.insertedCode ?? ''),
    riskSignals: r.riskSignals ?? evaluateRisk({filePath: r.filePath, language: r.language, insertedCode: r.insertedCode ?? '',}),
  };
}
async function getOrCreateStoreKey(context: vscode.ExtensionContext): Promise<Buffer> {
  const existing = await context.secrets.get(SECRET_KEY_NAME);
  if (existing) {try {const buf = Buffer.from(existing, 'base64'); if (buf.length === 32) { return buf; }} catch {}}
  const key = randomBytes(32);
  await context.secrets.store(SECRET_KEY_NAME, key.toString('base64'));
  return key;
}
export class CaptureStore {
  private storePath: string;
  private deltaPath: string;
  private records: CaptureRecord[] = [];
  private _byId = new Map<string, CaptureRecord>();
  private _byFile = new Map<string, CaptureRecord[]>();
  private key: Buffer | null;
  private _saveDebounceTimer: ReturnType<typeof setTimeout> | null = null;
  private _pendingWrite: Promise<void> = Promise.resolve();
  private _basePersisted = false;
  private _needsFullRewrite = false;
  private _deltaCount = 0;
  private _pendingAppends: CaptureRecord[] = [];
  constructor(context: vscode.ExtensionContext, key?: Buffer) {const dir = context.globalStorageUri.fsPath; if (!fs.existsSync(dir)) {fs.mkdirSync(dir, { recursive: true });} this.storePath = path.join(dir, STORE_FILE); this.deltaPath = path.join(dir, DELTA_FILE); this.key = key ?? null; this.load();}
  static async create(context: vscode.ExtensionContext): Promise<CaptureStore> {let key: Buffer | undefined; try {key = await getOrCreateStoreKey(context);} catch (error) {console.error('LineageLens Base: keychain unavailable, storing captures unencrypted:', error); key = undefined;} return new CaptureStore(context, key);}
  private encrypt(plaintext: string): string {
    if (!this.key) { return plaintext; }
    const iv = randomBytes(12);
    const cipher = createCipheriv('aes-256-gcm', this.key, iv);
    const ciphertext = Buffer.concat([cipher.update(plaintext, 'utf-8'), cipher.final()]);
    const tag = cipher.getAuthTag();
    return ENC_PREFIX + Buffer.concat([iv, tag, ciphertext]).toString('base64');
  }
  private decrypt(raw: string): string {
    const payload = Buffer.from(raw.slice(ENC_PREFIX.length), 'base64');
    const iv = payload.subarray(0, 12);
    const tag = payload.subarray(12, 28);
    const ciphertext = payload.subarray(28);
    if (!this.key) {throw new Error('Encrypted capture store found but no key is available.');}
    const decipher = createDecipheriv('aes-256-gcm', this.key, iv);
    decipher.setAuthTag(tag);
    return Buffer.concat([decipher.update(ciphertext), decipher.final()]).toString('utf-8');
  }
  private _rebuildIndexes(): void {this._byId.clear(); this._byFile.clear(); for (const r of this.records) {this._byId.set(r.id, r); const fk = fileKey(r.filePath); let list = this._byFile.get(fk); if (!list) {list = []; this._byFile.set(fk, list);} list.push(r);}}
  private _parseStoredPayload(raw: string): { parsed: unknown; wasEncrypted: boolean } {const wasEncrypted = raw.startsWith(ENC_PREFIX); const json = wasEncrypted ? this.decrypt(raw) : raw; return { parsed: JSON.parse(json), wasEncrypted };}
  private load(): void {
    try {
      let wasEncrypted = true;
      const hasBase = fs.existsSync(this.storePath);
      if (hasBase) {const raw = fs.readFileSync(this.storePath, 'utf-8'); const res = this._parseStoredPayload(raw); wasEncrypted = res.wasEncrypted; if (!Array.isArray(res.parsed)) {throw new Error('Capture store root is not an array.');} this.records = (res.parsed as CaptureRecord[]).map(backfillRecord); this._basePersisted = true;}
      if (fs.existsSync(this.deltaPath)) {
        const deltaRaw = fs.readFileSync(this.deltaPath, 'utf-8');
        let deltaEntries = 0;
        let deltaDamaged = false;
        const seenIds = new Set(this.records.map(r => r.id));
        for (const line of deltaRaw.split('\n')) {
          const trimmed = line.trim();
          if (!trimmed) { continue; }
          let res: { parsed: unknown; wasEncrypted: boolean };
          try {res = this._parseStoredPayload(trimmed);} catch {deltaDamaged = true; continue;}
          if (!res.wasEncrypted) { wasEncrypted = false; }
          const items = Array.isArray(res.parsed) ? (res.parsed as CaptureRecord[]) : [res.parsed as CaptureRecord];
          for (const item of items) {if (!item || typeof item !== 'object' || seenIds.has(item.id)) { continue; } seenIds.add(item.id); this.records.unshift(backfillRecord(item)); deltaEntries++;}
        }
        this._deltaCount = deltaEntries;
        if (deltaDamaged) {
          try {
            fs.copyFileSync(this.deltaPath, `${this.deltaPath}.damaged-${Date.now()}.bak`);
          } catch { /* best effort */ }
          this._needsFullRewrite = true;
        }
      }
      this._rebuildIndexes();
      const sealed = sealMissing(this.records);
      if ((hasBase && !wasEncrypted && this.key) || sealed || this._needsFullRewrite) {this._needsFullRewrite = true; this.save();}
    } catch {
      try {
        const ts = Date.now();
        if (fs.existsSync(this.storePath)) {
          const backup = `${this.storePath}.corrupt-${ts}.bak`;
          fs.renameSync(this.storePath, backup);
          vscode.window.showWarningMessage(
            'LineageLens: the previous capture store could not be read (corrupt or locked to another keychain). ' +
            `A backup was kept at ${path.basename(backup)} — starting fresh.`,
          );
        }
        if (fs.existsSync(this.deltaPath)) {
          fs.renameSync(this.deltaPath, `${this.deltaPath}.corrupt-${ts}.bak`);
        }
      } catch {
      }
      this.records = [];
      this._byId.clear();
      this._byFile.clear();
      this._basePersisted = false;
      this._needsFullRewrite = false;
      this._deltaCount = 0;
      this._pendingAppends = [];
    }
  }
  private save(): void {this._pendingWrite = this._pendingWrite.catch(() => {}).then(() => this._saveAsync()).catch((err: NodeJS.ErrnoException) => {if (err && err.code !== 'ENOENT' && err.code !== 'EPERM') {console.error('LineageLens Base: failed to persist captures:', err);}});}
  private saveDebounced(): void {if (this._saveDebounceTimer !== null) { return; } const timer = setTimeout(() => {this._saveDebounceTimer = null; this.save();}, 500); timer.unref?.(); this._saveDebounceTimer = timer;}
  async flush(): Promise<void> {if (this._saveDebounceTimer !== null) {clearTimeout(this._saveDebounceTimer); this._saveDebounceTimer = null; this.save();} await this._pendingWrite;}
  dispose(): void {if (this._saveDebounceTimer !== null) {clearTimeout(this._saveDebounceTimer); this._saveDebounceTimer = null; try {this._saveSync();} catch (error) {console.error('LineageLens Base: failed to flush captures on dispose:', error);}}}
  private _serialize(): string {const json = this.key ? JSON.stringify(this.records) : JSON.stringify(this.records, null, 2); return this.encrypt(json);}
  private _serializeDeltaLine(batch: CaptureRecord[]): string {return this.encrypt(JSON.stringify(batch)) + '\n';}
  private _saveSync(): void {
    const tmp = this.storePath + '.sync.tmp';
    this._pendingAppends = [];
    this._needsFullRewrite = false;
    this._deltaCount = 0;
    try {
      fs.writeFileSync(tmp, this._serialize(), 'utf-8');
      try {fs.renameSync(tmp, this.storePath);} catch {fs.copyFileSync(tmp, this.storePath); fs.unlinkSync(tmp);}
      this._basePersisted = true;
      try { if (fs.existsSync(this.deltaPath)) { fs.unlinkSync(this.deltaPath); } } catch { /* ignore */ }
    } catch (error) {
      try { fs.unlinkSync(tmp); } catch { /* ignore */ }
      throw error;
    }
  }
  private async _saveAsync(): Promise<void> {
    const batch = this._pendingAppends;
    this._pendingAppends = [];
    const doFull = !this._basePersisted || this._needsFullRewrite || batch.length === 0;
    if (!doFull) {try {await fs.promises.appendFile(this.deltaPath, this._serializeDeltaLine(batch), 'utf-8'); this._deltaCount += batch.length; return;} catch {}}
    this._needsFullRewrite = false;
    this._deltaCount = 0;
    const tmp = this.storePath + '.tmp';
    const content = this._serialize();
    try {
      await fs.promises.writeFile(tmp, content, 'utf-8');
      try {await fs.promises.rename(tmp, this.storePath);} catch {await fs.promises.copyFile(tmp, this.storePath); await fs.promises.unlink(tmp);}
      this._basePersisted = true;
      await fs.promises.unlink(this.deltaPath).catch(() => {});
    } catch (error) {
      await fs.promises.unlink(tmp).catch(() => {});
      throw error;
    }
  }
  add(data: Omit<CaptureRecord, 'id' | 'timestamp' | 'confidence' | 'source'> & { confidence?: number; source?: CaptureSource }): CaptureRecord {
    const record: CaptureRecord = {confidence: 0.5, source: 'unknown', schemaVersion: CAPTURE_SCHEMA_VERSION, reviewState: 'unreviewed', lineageState: 'original', id: randomUUID(), timestamp: new Date().toISOString(),...data,};
    if (!record.rangeContentHash) {record.rangeContentHash = rangeContentHash(record.insertedCode);}
    if (!record.riskSignals) {record.riskSignals = evaluateRisk({filePath: record.filePath, language: record.language, insertedCode: record.insertedCode,});}
    const prevHash = this.records[0]?.eventHash ?? GENESIS_HASH;
    record.prevHash = prevHash;
    record.eventHash = eventHashFor(record, prevHash);
    this.records.unshift(record);
    this._byId.set(record.id, record);
    const fk = fileKey(record.filePath);
    const fileList = this._byFile.get(fk);
    if (fileList) {fileList.unshift(record);} else {this._byFile.set(fk, [record]);}
    const rawCap = vscode.workspace.getConfiguration('lineagelensBase').get<number>('maxStoredCaptures', 1000);
    const cap = Number.isFinite(rawCap) ? Math.max(1, Math.floor(rawCap)) : 1000;
    if (this.records.length > cap) {this.records = this.records.slice(0, cap); this._rebuildIndexes(); this._needsFullRewrite = true;} else {this._pendingAppends.push(record); if (this._deltaCount + this._pendingAppends.length >= DELTA_COMPACT_THRESHOLD) {this._needsFullRewrite = true;}}
    this.saveDebounced();
    return record;
  }
  getAll(): CaptureRecord[] {return this.records;}
  getByFile(filePath: string): CaptureRecord[] {return this._byFile.get(fileKey(filePath)) ?? [];}
  getStoragePath(): string {return this.storePath;}
  getById(id: string): CaptureRecord | undefined {return this._byId.get(id);}
  remove(id: string): boolean {
    if (!this._byId.has(id)) { return false; }
    const idx = this.records.findIndex(r => r.id === id);
    if (idx === -1) { return false; }
    const [removed] = this.records.splice(idx, 1);
    this._byId.delete(id);
    const fk = fileKey(removed.filePath);
    const list = this._byFile.get(fk);
    if (list) {const fIdx = list.findIndex(r => r.id === id); if (fIdx !== -1) { list.splice(fIdx, 1); } if (list.length === 0) { this._byFile.delete(fk); }}
    this._needsFullRewrite = true;
    this.save();
    return true;
  }
  setClassification(id: string, source: CaptureSource, confidence?: number): CaptureRecord | undefined {const rec = this._byId.get(id); if (!rec) { return undefined; } rec.source = source; rec.confidence = confidence ?? (source === 'ai' ? 0.99 : source === 'paste' ? 0.95 : 0.5); this._needsFullRewrite = true; this.save(); return rec;}
  setReviewState(id: string, state: ReviewState, note?: string): CaptureRecord | undefined {
    const existing = this._byId.get(id);
    if (!existing) { return undefined; }
    const updated = applyReview(existing, state, note);
    if (updated === existing) {
      return existing; // no-op (illegal transition or nothing changed)
    }
    const idx = this.records.findIndex(r => r.id === id);
    if (idx !== -1) { this.records[idx] = updated; }
    this._byId.set(id, updated);
    const list = this._byFile.get(fileKey(updated.filePath));
    if (list) {const fIdx = list.findIndex(r => r.id === id); if (fIdx !== -1) { list[fIdx] = updated; }}
    this._needsFullRewrite = true;
    this.save();
    return updated;
  }
  clear(): void {this.records = []; this._byId.clear(); this._byFile.clear(); this._pendingAppends = []; this._needsFullRewrite = true; this.save();}
  exportJson(): string {return JSON.stringify(this.records, null, 2);}
  get count(): number {return this.records.length;}
}
