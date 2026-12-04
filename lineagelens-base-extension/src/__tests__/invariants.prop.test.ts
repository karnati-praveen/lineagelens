/**
 * Property-based tests for implicit invariants across the trust, crypto,
 * redaction, range-binding, outbox, review-state, risk, and export layers.
 */

import * as fs from 'fs';
import * as os from 'os';
import * as path from 'path';
import { randomBytes } from 'crypto';
import * as fc from 'fast-check';
import * as vscode from 'vscode';
import { CaptureRecord, CaptureSource, CaptureStore, ReviewState } from '../store';
import { sha256Hex, canonicalJson } from '../evidence/hash';
import { GENESIS_HASH, eventHashFor, sealMissing, verifyChain } from '../evidence/hashChain';
import { locateCapture } from '../evidence/rangeBinding';
import { applyReview, canTransition, REVIEW_TRANSITIONS } from '../review/reviewState';
import { evaluateRisk, hasHighRisk } from '../risk/rules';
import { redactSecrets, containsSecret, redactRecord } from '../secrets';
import { captureToAgentTraceDoc, captureStoreTojsonl, AGENT_TRACE_SPEC_VERSION } from '../agentTrace';
import { enqueueEntry, backoffDelay, dueEntries, MAX_OUTBOX, RETRY_BASE_MS, RETRY_MAX_MS, OutboxEntry } from '../sync/outbox';

const ALL_REVIEW_STATES: ReviewState[] = ['unreviewed', 'reviewed', 'needs_changes', 'rejected', 'accepted'];

function makeCaptureRecordArb(): fc.Arbitrary<CaptureRecord> {
  return fc.record({
    id: fc.uuid(),
    timestamp: fc.integer({ min: 1_700_000_000_000, max: 1_900_000_000_000 }).map((ms) => new Date(ms).toISOString()),
    filePath: fc.stringMatching(/^\/repo\/[a-z0-9_/-]{1,20}\.[a-z]{1,4}$/),
    fileName: fc.stringMatching(/^[a-z0-9_-]{1,12}\.[a-z]{1,4}$/),
    language: fc.constantFrom('typescript', 'python', 'javascript', 'go', 'rust'),
    insertedCode: fc.string({ minLength: 0, maxLength: 200 }),
    linesAdded: fc.integer({ min: 1, max: 500 }),
    workspaceFolder: fc.option(fc.stringMatching(/^[a-z0-9_-]{1,12}$/), { nil: null }),
    confidence: fc.double({ min: 0, max: 1, noNaN: true }),
    source: fc.constantFrom<CaptureSource>('ai', 'paste', 'unknown'),
    schemaVersion: fc.constant(2),
    reviewState: fc.constantFrom<ReviewState>(...ALL_REVIEW_STATES),
    lineageState: fc.constantFrom('original', 'modified', 'moved', 'deleted', 'unknown'),
    startLine: fc.option(fc.integer({ min: 0, max: 1000 }), { nil: undefined }),
    endLine: fc.option(fc.integer({ min: 0, max: 1000 }), { nil: undefined }),
  });
}

function makeTempContext(dir: string): vscode.ExtensionContext {
  return { globalStorageUri: { fsPath: dir } } as unknown as vscode.ExtensionContext;
}

describe('Implicit invariants (fast-check)', () => {
  // ── 1. Hash chain & canonical JSON ──────────────────────────────────────────

  it('canonicalJson is invariant under arbitrary object key permutations', () => {
    fc.assert(
      fc.property(
        fc.dictionary(fc.string({ minLength: 1, maxLength: 10 }), fc.oneof(fc.integer(), fc.string(), fc.boolean(), fc.constant(null))),
        (obj) => {
          const keys = Object.keys(obj);
          const reversed: Record<string, unknown> = {};
          for (let i = keys.length - 1; i >= 0; i--) {
            reversed[keys[i]] = obj[keys[i]];
          }
          expect(canonicalJson(obj)).toBe(canonicalJson(reversed));
        },
      ),
    );
  });

  it('eventHashFor matches sha256(canonicalJson(chainCore) + prevHash) and chains from GENESIS_HASH', () => {
    fc.assert(
      fc.property(fc.array(makeCaptureRecordArb(), { minLength: 1, maxLength: 10 }), (recs) => {
        // Clone without hashes, newest-first
        const clones = recs.map((r) => ({ ...r, eventHash: undefined, prevHash: undefined }));
        expect(sealMissing(clones)).toBe(true);
        // Oldest is at the end
        const oldest = clones[clones.length - 1];
        expect(oldest.prevHash).toBe(GENESIS_HASH);
        // Verify direct formula matches canonicalJson(chainCore) + prevHash
        for (let i = clones.length - 1; i >= 0; i--) {
          const r = clones[i];
          const expectedPrev = i === clones.length - 1 ? GENESIS_HASH : clones[i + 1].eventHash!;
          expect(r.prevHash).toBe(expectedPrev);
          const expectedCore = canonicalJson({
            id: r.id,
            timestamp: r.timestamp,
            filePath: r.filePath,
            language: r.language,
            insertedCode: r.insertedCode,
            linesAdded: r.linesAdded,
            startLine: r.startLine ?? null,
            endLine: r.endLine ?? null,
          });
          expect(r.eventHash).toBe(sha256Hex(expectedCore + expectedPrev));
          expect(r.eventHash).toBe(eventHashFor(r, expectedPrev));
        }
      }),
      { numRuns: 50 },
    );
  });

  it('sealMissing is idempotent and verifyChain is order-independent', () => {
    fc.assert(
      fc.property(fc.array(makeCaptureRecordArb(), { minLength: 0, maxLength: 12 }), (recs) => {
        const clones = recs.map((r) => ({ ...r, eventHash: undefined, prevHash: undefined }));
        sealMissing(clones);
        const snapshot = clones.map((r) => ({ ...r }));
        expect(sealMissing(clones)).toBe(false);
        expect(clones).toEqual(snapshot);

        const v1 = verifyChain(clones);
        expect(v1.ok).toBe(true);
        expect(v1.verified).toBe(clones.length);
        expect(v1.breaks).toBe(0);

        const reversed = [...clones].reverse();
        expect(verifyChain(reversed)).toEqual(v1);
      }),
      { numRuns: 50 },
    );
  });

  it('mutating immutable insertedCode breaks verification while mutating annotations never does', () => {
    fc.assert(
      fc.property(
        fc.array(makeCaptureRecordArb(), { minLength: 1, maxLength: 8 }),
        fc.nat(),
        fc.constantFrom<ReviewState>(...ALL_REVIEW_STATES),
        fc.constantFrom<CaptureSource>('ai', 'paste', 'unknown'),
        fc.double({ min: 0, max: 1, noNaN: true }),
        (recs, idxSeed, newReview, newSource, newConf) => {
          const clones = recs.map((r) => ({ ...r, eventHash: undefined, prevHash: undefined }));
          sealMissing(clones);
          const targetIdx = idxSeed % clones.length;

          // Mutable annotations preserve ok === true
          clones[targetIdx].reviewState = newReview;
          clones[targetIdx].source = newSource;
          clones[targetIdx].confidence = newConf;
          clones[targetIdx].lineageState = 'moved';
          expect(verifyChain(clones).ok).toBe(true);

          // Tampering immutable field fails verification for that exact record
          clones[targetIdx].insertedCode = clones[targetIdx].insertedCode + '/*tamper*/';
          const v = verifyChain(clones);
          expect(v.ok).toBe(false);
          expect(v.tampered).toContain(clones[targetIdx].id);
        },
      ),
      { numRuns: 50 },
    );
  });

  // ── 2. LLENC1 Encryption / Decryption & maxStoredCaptures Cap ─────────────────

  it('LLENC1 AES-GCM encrypt/decrypt round-trips arbitrary records and fails closed on wrong key or bit-flip', async () => {
    const key = randomBytes(32);
    const wrongKey = randomBytes(32);
    await fc.assert(
      fc.asyncProperty(
        fc.array(
          fc.record({
            filePath: fc.stringMatching(/^\/ws\/[a-z]{1,8}\.ts$/),
            fileName: fc.stringMatching(/^[a-z]{1,8}\.ts$/),
            language: fc.constant('typescript'),
            insertedCode: fc.string({ minLength: 1, maxLength: 100 }),
            linesAdded: fc.integer({ min: 1, max: 20 }),
            workspaceFolder: fc.constant(null),
          }),
          { minLength: 1, maxLength: 6 },
        ),
        async (inputs) => {
          const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'll-prop-enc-'));
          try {
            const ctx = makeTempContext(dir);
            const store = new CaptureStore(ctx, key);
            const addedIds = inputs.map((d) => store.add(d).id);
            await store.flush();

            const baseFile = fs.readFileSync(path.join(dir, 'captures.json'), 'utf-8');
            expect(baseFile.startsWith('LLENC1:')).toBe(true);

            // Round-trip with correct key
            const reloaded = new CaptureStore(ctx, key);
            expect(reloaded.count).toBe(inputs.length);
            expect(reloaded.getAll().map((r) => r.id)).toEqual([...addedIds].reverse());
            expect(verifyChain(reloaded.getAll()).ok).toBe(true);
            reloaded.dispose();

            // Wrong key fails closed (preserves backup, starts empty)
            const dirWrong = fs.mkdtempSync(path.join(os.tmpdir(), 'll-prop-wrong-'));
            try {
              fs.copyFileSync(path.join(dir, 'captures.json'), path.join(dirWrong, 'captures.json'));
              const wrongStore = new CaptureStore(makeTempContext(dirWrong), wrongKey);
              expect(wrongStore.count).toBe(0);
              wrongStore.dispose();
            } finally {
              fs.rmSync(dirWrong, { recursive: true, force: true });
            }

            // Tampered ciphertext fails closed
            const dirTamper = fs.mkdtempSync(path.join(os.tmpdir(), 'll-prop-tamp-'));
            try {
              const tampered = baseFile.slice(0, -4) + (baseFile.endsWith('AAAA') ? 'BBBB' : 'AAAA');
              fs.writeFileSync(path.join(dirTamper, 'captures.json'), tampered, 'utf-8');
              const tamperStore = new CaptureStore(makeTempContext(dirTamper), key);
              expect(tamperStore.count).toBe(0);
              tamperStore.dispose();
            } finally {
              fs.rmSync(dirTamper, { recursive: true, force: true });
            }

            store.dispose();
          } finally {
            fs.rmSync(dir, { recursive: true, force: true });
          }
        },
      ),
      { numRuns: 15 },
    );
  });

  it('maxStoredCaptures cap keeps store count <= cap and chain verifiable across adds & reloads', async () => {
    const origGetConfig = vscode.workspace.getConfiguration;
    const key = randomBytes(32);
    try {
      await fc.assert(
        fc.asyncProperty(
          fc.integer({ min: 1, max: 12 }),
          fc.integer({ min: 1, max: 25 }),
          async (cap, n) => {
            const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'll-prop-cap-'));
            try {
              (vscode.workspace as any).getConfiguration = () => ({
                get: (k: string, d: unknown) => (k === 'maxStoredCaptures' ? cap : d),
              });
              const ctx = makeTempContext(dir);
              const store = new CaptureStore(ctx, key);
              for (let i = 0; i < n; i++) {
                store.add({
                  filePath: `/f${i}.ts`,
                  fileName: `f${i}.ts`,
                  language: 'typescript',
                  insertedCode: `const v = ${i};`,
                  linesAdded: 1,
                  workspaceFolder: null,
                });
              }
              expect(store.count).toBeLessThanOrEqual(cap);
              expect(store.count).toBe(Math.min(n, cap));
              const v = verifyChain(store.getAll());
              expect(v.ok).toBe(true);
              expect(v.tampered).toEqual([]);
              expect(v.unsealed).toEqual([]);
              await store.flush();

              const reloaded = new CaptureStore(ctx, key);
              expect(reloaded.count).toBe(Math.min(n, cap));
              expect(verifyChain(reloaded.getAll()).ok).toBe(true);
              reloaded.dispose();
              store.dispose();
            } finally {
              fs.rmSync(dir, { recursive: true, force: true });
            }
          },
        ),
        { numRuns: 20 },
      );
    } finally {
      (vscode.workspace as any).getConfiguration = origGetConfig;
    }
  });

  // ── 3. Outbox backoff bounds & cap ──────────────────────────────────────────

  it('outbox backoffDelay is bounded in [30s, 10m] and monotonically non-decreasing', () => {
    fc.assert(
      fc.property(
        fc.integer({ min: 1, max: 50 }),
        fc.integer({ min: 1, max: 50 }),
        (a, b) => {
          const dA = backoffDelay(a);
          const dB = backoffDelay(b);
          expect(dA).toBeGreaterThanOrEqual(RETRY_BASE_MS);
          expect(dA).toBeLessThanOrEqual(RETRY_MAX_MS);
          if (a <= b) {
            expect(dA).toBeLessThanOrEqual(dB);
          }
        },
      ),
    );
  });

  it('enqueueEntry respects MAX_OUTBOX (200), deduplicates by id, and dueEntries partitions by nextRetryAt', () => {
    const entryArb: fc.Arbitrary<OutboxEntry> = fc.record({
      id: fc.integer({ min: 0, max: 250 }).map((n) => `id-${n}`),
      payload: fc.constant({ ok: true }),
      attempts: fc.integer({ min: 0, max: 10 }),
      nextRetryAt: fc.integer({ min: 0, max: 10_000 }),
    });
    fc.assert(
      fc.property(
        fc.array(entryArb, { minLength: 0, maxLength: 260 }),
        fc.integer({ min: 0, max: 10_000 }),
        (inputs, now) => {
          let queue: OutboxEntry[] = [];
          for (const e of inputs) {
            queue = enqueueEntry(queue, e);
          }
          expect(queue.length).toBeLessThanOrEqual(MAX_OUTBOX);
          const ids = queue.map((e) => e.id);
          expect(new Set(ids).size).toBe(ids.length);

          const due = dueEntries(queue, now);
          expect(due.every((e) => e.nextRetryAt <= now)).toBe(true);
          expect(due.length).toBe(queue.filter((e) => e.nextRetryAt <= now).length);
        },
      ),
      { numRuns: 40 },
    );
  });

  // ── 4. redactSecrets idempotency & non-leakage ──────────────────────────────

  it('redactSecrets is idempotent and never leaks any embedded secret token', () => {
    const alphaNum = fc.stringMatching(/^[A-Za-z0-9]{20,28}$/);
    const b64Url = fc.stringMatching(/^[A-Za-z0-9_-]{12,20}$/);
    const awsSuffix = fc.stringMatching(/^[0-9A-Z]{16}$/);
    const secretArb = fc.oneof(
      alphaNum.map((s) => `sk-${s}`),
      alphaNum.map((s) => `sk-ant-${s}`),
      alphaNum.map((s) => `AIza${s}`),
      alphaNum.map((s) => `ya29.${s}`),
      alphaNum.map((s) => `ghp_${s}`),
      alphaNum.map((s) => `github_pat_${s}`),
      alphaNum.map((s) => `xoxb-${s}`),
      awsSuffix.map((s) => `AKIA${s}`),
      fc.tuple(b64Url, b64Url, b64Url).map(([a, b, c]) => `eyJ${a}.${b}.${c}`),
      fc.tuple(b64Url, b64Url).map(([a, c]) => `eyJ${a}.sk-1234567890abcdef.${c}`),
      alphaNum.map((s) => `Bearer ${s}`),
      alphaNum.map((s) => `-----BEGIN RSA PRIVATE KEY-----\n${s}\n-----END RSA PRIVATE KEY-----`),
    );

    fc.assert(
      fc.property(
        fc.stringMatching(/^[a-z0-9 =;\n]{0,16}[ =\n]$/),
        secretArb,
        fc.stringMatching(/^[ ;\n][a-z0-9 =;\n]{0,16}$/),
        (prefix, secret, suffix) => {
          const input = `${prefix}${secret}${suffix}`;
          const first = redactSecrets(input);
          expect(first.count).toBeGreaterThanOrEqual(1);
          expect(first.text).not.toContain(secret);
          expect(containsSecret(first.text)).toBe(false);

          // Idempotency
          const second = redactSecrets(first.text);
          expect(second.text).toBe(first.text);
          expect(second.count).toBe(0);

          // redactRecord never mutates original
          const rec = { insertedCode: input, id: '1' };
          const { record } = redactRecord(rec);
          expect(rec.insertedCode).toBe(input);
          expect(record.insertedCode).toBe(first.text);
        },
      ),
    );
  });

  // ── 5. Agent Trace export validity ──────────────────────────────────────────

  it('captureToAgentTraceDoc and captureStoreTojsonl conform to cursor/agent-trace 0.1.0 shape', () => {
    fc.assert(
      fc.property(
        fc.array(makeCaptureRecordArb(), { minLength: 0, maxLength: 8 }),
        fc.stringMatching(/^[a-z0-9_-]{1,15}$/),
        (records, ws) => {
          const jsonl = captureStoreTojsonl(records, ws);
          if (records.length === 0) {
            expect(jsonl).toBe('');
            return;
          }
          const lines = jsonl.trimEnd().split('\n');
          expect(lines).toHaveLength(records.length);
          for (let i = 0; i < records.length; i++) {
            const doc = JSON.parse(lines[i]);
            expect(doc.version).toBe(AGENT_TRACE_SPEC_VERSION);
            expect(doc.id).toBe(records[i].id);
            expect(doc.timestamp).toBe(records[i].timestamp);
            expect(doc.files).toHaveLength(1);
            expect(doc.files[0].path).toBe(records[i].filePath);
            const conv = doc.files[0].conversations[0];
            expect(['ai', 'mixed', 'unknown']).toContain(conv.contributor.type);
            expect(conv.ranges[0].start_line).toBe(1);
            expect(Number.isInteger(conv.ranges[0].end_line)).toBe(true);
            expect(conv.ranges[0].end_line).toBeGreaterThanOrEqual(1);
            expect(doc.metadata['lineagelens.workspaceId']).toBe(ws);
          }
          const direct = captureToAgentTraceDoc(records[0], ws, '2026-06-01T00:00:00.000Z');
          expect(direct.version).toBe('0.1.0');
        },
      ),
      { numRuns: 40 },
    );
  });

  // ── 6. rangeBinding / locateCapture ─────────────────────────────────────────

  it('locateCapture finds intact unique block as original at startLine and moved when relocated', () => {
    const codeLineArb = fc.stringMatching(/^const v_[a-z0-9]{4} = [0-9]{1,3};$/);
    fc.assert(
      fc.property(
        fc.array(fc.stringMatching(/^\/\/ filler_[a-z0-9]{4}$/), { minLength: 1, maxLength: 6 }),
        fc.array(codeLineArb, { minLength: 2, maxLength: 6 }),
        fc.array(fc.stringMatching(/^\/\/ tail_[a-z0-9]{4}$/), { minLength: 1, maxLength: 6 }),
        (head, blockLines, tail) => {
          const insertedCode = blockLines.join('\n');
          const startLine = head.length;
          const endLine = startLine + blockLines.length - 1;
          const docOriginal = [...head, ...blockLines, ...tail].join('\n');

          const origRes = locateCapture(docOriginal, { insertedCode, startLine, endLine });
          expect(origRes).toEqual({ startLine, endLine, lineageState: 'original' });

          // Move block to top (line 0) while recording old startLine (shifted down)
          const docMoved = [...blockLines, ...head, ...tail].join('\n');
          const movedRes = locateCapture(docMoved, { insertedCode, startLine: head.length, endLine: head.length + blockLines.length - 1 });
          expect(movedRes).toEqual({ startLine: 0, endLine: blockLines.length - 1, lineageState: 'moved' });
        },
      ),
    );
  });

  it('locateCapture always returns bounded finite line indices', () => {
    fc.assert(
      fc.property(
        fc.string({ minLength: 0, maxLength: 200 }),
        fc.string({ minLength: 0, maxLength: 100 }),
        fc.option(fc.integer({ min: -50, max: 500 }), { nil: undefined }),
        fc.option(fc.integer({ min: -50, max: 500 }), { nil: undefined }),
        (doc, code, s, e) => {
          const res = locateCapture(doc, { insertedCode: code, startLine: s, endLine: e });
          expect(['original', 'modified', 'moved', 'deleted', 'unknown']).toContain(res.lineageState);
          if (res.lineageState !== 'unknown') {
            const maxLine = Math.max(0, doc.split(/\r\n|\r|\n/).length - 1);
            expect(Number.isInteger(res.startLine)).toBe(true);
            expect(Number.isInteger(res.endLine)).toBe(true);
            expect(res.startLine).toBeGreaterThanOrEqual(0);
            expect(res.endLine).toBeGreaterThanOrEqual(res.startLine);
            expect(res.endLine).toBeLessThanOrEqual(maxLine);
          }
        },
      ),
    );
  });

  // ── 7. reviewState state machine ────────────────────────────────────────────

  it('reviewState disallows self-transitions, gates accepted behind reviewed, and returns identity on no-op', () => {
    fc.assert(
      fc.property(
        makeCaptureRecordArb(),
        fc.constantFrom<ReviewState>(...ALL_REVIEW_STATES),
        fc.option(fc.string({ maxLength: 40 }), { nil: undefined }),
        (rec, to, note) => {
          const from = rec.reviewState ?? 'unreviewed';
          expect(canTransition(from, from)).toBe(false);
          if (from !== 'reviewed') {
            expect(canTransition(from, 'accepted')).toBe(false);
          }

          const out = applyReview(rec, to, note, '2026-06-01T00:00:00.000Z');
          const legal = from !== to && REVIEW_TRANSITIONS[from].includes(to);
          const noteChanged = note !== undefined && note !== rec.reviewNote;

          if (!legal && !noteChanged) {
            expect(out).toBe(rec);
          } else {
            expect(out).not.toBe(rec);
            expect(out.reviewState).toBe(legal ? to : rec.reviewState);
          }
        },
      ),
    );
  });

  // ── 8. evaluateRisk determinism & severity ordering ─────────────────────────

  it('evaluateRisk is deterministic, sorted high->medium->low with unique ids, and agrees with hasHighRisk', () => {
    const rank = { high: 3, medium: 2, low: 1 } as const;
    fc.assert(
      fc.property(
        fc.string({ minLength: 1, maxLength: 60 }),
        fc.constantFrom('typescript', 'python', 'yaml'),
        fc.string({ minLength: 0, maxLength: 200 }),
        (filePath, language, insertedCode) => {
          const s1 = evaluateRisk({ filePath, language, insertedCode });
          const s2 = evaluateRisk({ filePath, language, insertedCode });
          expect(s1).toEqual(s2);
          for (let i = 1; i < s1.length; i++) {
            const prevRank = rank[s1[i - 1].severity];
            const currRank = rank[s1[i].severity];
            expect(prevRank).toBeGreaterThanOrEqual(currRank);
            if (prevRank === currRank) {
              expect(s1[i - 1].id.localeCompare(s1[i].id)).toBeLessThan(0);
            }
          }
          expect(new Set(s1.map((s) => s.id)).size).toBe(s1.length);
          expect(hasHighRisk(s1)).toBe(s1.some((s) => s.severity === 'high'));
        },
      ),
      { numRuns: 50 },
    );
  });
});
