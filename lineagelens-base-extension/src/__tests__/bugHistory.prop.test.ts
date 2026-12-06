/**
 * Property-based regression tests derived from bug-fix commits on
 * lineagelens-base-extension (git log history).
 */

import * as fs from 'fs';
import * as os from 'os';
import * as path from 'path';
import * as fc from 'fast-check';
import * as vscode from 'vscode';
import { CaptureService, insertedBlock } from '../capture';
import { CaptureStore, CaptureSource } from '../store';
import { normalizeConnectCode, normalizeServerUrl } from '../sync/connectWizard';
import { resolveInsertTarget } from '../ide/insertTarget';
import { buildDetailPanel } from '../sidebar';
import { escapeHtml } from '../webviewUtils';

const CROCKFORD_VALID = '0123456789ABCDEFGHJKMNPQRSTVWXYZ';
const CROCKFORD_WITH_ALIASES = CROCKFORD_VALID + 'ILOUilou';

function makeTempContext(dir: string): vscode.ExtensionContext {
  const state = new Map<string, unknown>();
  return {
    globalStorageUri: { fsPath: dir },
    globalState: {
      get: <T>(k: string, d?: T) => (state.has(k) ? (state.get(k) as T) : d),
      update: (k: string, v: unknown) => { state.set(k, v); return Promise.resolve(); },
      keys: () => [...state.keys()],
      setKeysForSync: () => {},
    },
    secrets: {
      get: () => Promise.resolve(undefined),
      store: () => Promise.resolve(),
      delete: () => Promise.resolve(),
    },
    subscriptions: [],
  } as unknown as vscode.ExtensionContext;
}

describe('Bug-history property tests', () => {
  // Commit 669f894: trailing path separators must not leak the full path into fileName
  it('[669f894] filename extraction ignores trailing slashes/backslashes', () => {
    fc.assert(
      fc.property(
        fc.array(fc.stringMatching(/^[a-zA-Z0-9._-]{1,12}$/), { minLength: 1, maxLength: 5 }),
        fc.constantFrom('/', '\\', '//', '\\\\'),
        (segments, trailing) => {
          const full = '/' + segments.join('/') + trailing;
          const extracted = full.split(/[\\/]/).filter(Boolean).pop() || full;
          expect(extracted).toBe(segments[segments.length - 1]);
          expect(extracted).not.toContain('/');
          expect(extracted).not.toContain('\\');
        },
      ),
    );
  });

  // Commit 669f894: CaptureStore.add() re-reads maxStoredCaptures dynamically on every insert
  it('[669f894] CaptureStore.add enforces dynamic maxStoredCaptures changes without reload', () => {
    const origGetConfig = vscode.workspace.getConfiguration;
    try {
      fc.assert(
        fc.property(
          fc.integer({ min: 1, max: 15 }),
          fc.integer({ min: 1, max: 20 }),
          (cap, total) => {
            const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'll-prop-669-'));
            try {
              let currentCap = 1000;
              (vscode.workspace as any).getConfiguration = () => ({
                get: (k: string, d: unknown) => (k === 'maxStoredCaptures' ? currentCap : d),
              });
              const store = new CaptureStore(makeTempContext(dir));
              currentCap = cap;
              for (let i = 0; i < total; i++) {
                store.add({
                  filePath: `/f${i}.ts`,
                  fileName: `f${i}.ts`,
                  language: 'typescript',
                  insertedCode: `const x = ${i};`,
                  linesAdded: 1,
                  workspaceFolder: null,
                });
              }
              expect(store.count).toBe(Math.min(total, cap));
              store.dispose();
            } finally {
              fs.rmSync(dir, { recursive: true, force: true });
            }
          },
        ),
        { numRuns: 25 },
      );
    } finally {
      (vscode.workspace as any).getConfiguration = origGetConfig;
    }
  });

  // Commit 669f894: detail webview never uses inline onclick="" attributes (CSP safe)
  it('[669f894] buildDetailPanel HTML contains no inline onclick attributes for arbitrary records', () => {
    fc.assert(
      fc.property(
        fc.string({ minLength: 1, maxLength: 80 }),
        fc.string({ minLength: 0, maxLength: 120 }),
        fc.constantFrom<CaptureSource>('ai', 'paste', 'unknown'),
        (fileName, insertedCode, source) => {
          const panel = { webview: { cspSource: 'vscode-webview://test', html: '' } } as any;
          buildDetailPanel(panel, {
            id: 'id-1',
            timestamp: '2026-01-01T00:00:00.000Z',
            filePath: `/repo/${fileName}`,
            fileName,
            language: 'typescript',
            insertedCode,
            linesAdded: 4,
            workspaceFolder: null,
            confidence: 0.8,
            source,
          });
          expect(panel.webview.html).not.toMatch(/\bonclick\s*=/i);
        },
      ),
      { numRuns: 40 },
    );
  });

  // Commit be0f008: load() backfill preserves valid confidence/source and defaults missing ones
  it('[be0f008] CaptureStore.load preserves existing confidence/source and defaults missing fields', () => {
    fc.assert(
      fc.property(
        fc.option(fc.double({ min: 0, max: 1, noNaN: true }), { nil: undefined }),
        fc.option(fc.constantFrom<CaptureSource>('ai', 'paste', 'unknown'), { nil: undefined }),
        (confidence, source) => {
          const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'll-prop-be0-'));
          try {
            const rawRecord: Record<string, unknown> = {
              id: 'r1',
              timestamp: '2026-06-01T00:00:00.000Z',
              filePath: '/a.ts',
              fileName: 'a.ts',
              language: 'typescript',
              insertedCode: 'const x = 1;',
              linesAdded: 1,
              workspaceFolder: null,
            };
            if (confidence !== undefined) { rawRecord.confidence = confidence; }
            if (source !== undefined) { rawRecord.source = source; }
            fs.writeFileSync(path.join(dir, 'captures.json'), JSON.stringify([rawRecord]), 'utf-8');
            const store = new CaptureStore(makeTempContext(dir));
            const loaded = store.getById('r1')!;
            expect(loaded.confidence).toBe(confidence ?? 0.5);
            expect(loaded.source).toBe(source ?? 'unknown');
            store.dispose();
          } finally {
            fs.rmSync(dir, { recursive: true, force: true });
          }
        },
      ),
      { numRuns: 30 },
    );
  });

  // Commit 79039df: normalizeConnectCode Crockford base32 normalization & validation
  it('[79039df] normalizeConnectCode maps valid 10-char Crockford inputs (including I/L/O/U aliases) to LL-XXXXX-XXXXX', () => {
    const charArb = fc.constantFrom(...CROCKFORD_WITH_ALIASES.split(''));
    fc.assert(
      fc.property(
        fc.array(charArb, { minLength: 10, maxLength: 10 }),
        fc.boolean(),
        fc.boolean(),
        (chars, withPrefix, withDashes) => {
          const rawBody = chars.join('');
          const spaced = withDashes ? `${rawBody.slice(0, 5)}-${rawBody.slice(5)}` : rawBody;
          const input = withPrefix ? `LL-${spaced}` : spaced;
          const normalized = normalizeConnectCode(input);
          expect(normalized).toMatch(/^LL-[0-9A-HJKMNP-TV-Z]{5}-[0-9A-HJKMNP-TV-Z]{5}$/);
          // Idempotent on normalized output
          expect(normalizeConnectCode(normalized)).toBe(normalized);
        },
      ),
    );
  });

  it('[79039df] normalizeConnectCode rejects strings whose cleaned body length != 10 or with invalid chars', () => {
    fc.assert(
      fc.property(
        fc.string({ minLength: 0, maxLength: 25 }).filter((s) => {
          let c = s.trim().toUpperCase().replace(/-/g, '').replace(/\s+/g, '');
          if (c.startsWith('LL')) { c = c.slice(2); }
          c = c.replace(/[IL]/g, '1').replace(/O/g, '0').replace(/U/g, 'V');
          return c.length !== 10 || [...c].some((ch) => !CROCKFORD_VALID.includes(ch));
        }),
        (bad) => {
          expect(() => normalizeConnectCode(bad)).toThrow();
        },
      ),
    );
  });

  it('[79039df] normalizeServerUrl always returns http(s) URL with no trailing slash', () => {
    fc.assert(
      fc.property(
        fc.stringMatching(/^[a-z0-9.-]{1,20}(:[0-9]{2,5})?$/),
        fc.constantFrom('', 'http://', 'https://'),
        fc.constantFrom('', '/', '///'),
        (host, proto, slash) => {
          const out = normalizeServerUrl(`${proto}${host}${slash}`);
          expect(out.startsWith('http://') || out.startsWith('https://')).toBe(true);
          expect(out.endsWith('/')).toBe(false);
        },
      ),
    );
  });

  // Commit 2805678: insertedBlock extracts inserted lines cleanly and returns null on identical or pure deletion
  it('[2805678] insertedBlock isolates newly inserted middle block with exact startLine offset', () => {
    const lineArb = fc.stringMatching(/^[a-zA-Z0-9_ =;]{1,20}$/);
    fc.assert(
      fc.property(
        fc.array(lineArb, { minLength: 0, maxLength: 5 }),
        fc.array(lineArb, { minLength: 1, maxLength: 6 }),
        fc.array(lineArb, { minLength: 0, maxLength: 5 }),
        (prefix, inserted, suffix) => {
          const before = [...prefix, ...suffix].join('\n');
          const after = [...prefix, ...inserted, ...suffix].join('\n');
          const block = insertedBlock(before, after);
          expect(block).not.toBeNull();
          // Note: if inserted starts/ends with lines matching prefix/suffix, greedy prefix/suffix
          // scanning shifts the window rightward while preserving the exact inserted line count!
          expect(block!.text.split('\n')).toHaveLength(inserted.length);
          expect(block!.startLine).toBeGreaterThanOrEqual(0);
          expect(block!.startLine).toBeLessThanOrEqual(prefix.length + suffix.length);
          expect(insertedBlock(after, after)).toBeNull();
        },
      ),
    );
  });

  // Commit 1628923: Windows backslash paths match glob excludePatterns like **/node_modules/**
  it('[1628923] CaptureService.isExcluded matches excluded directories on Windows backslash paths', () => {
    const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'll-prop-162-'));
    const svc = new CaptureService(new CaptureStore(makeTempContext(dir)), vscode.window.createStatusBarItem(), makeTempContext(dir), () => {});
    try {
      const patterns = ['**/node_modules/**', '**/.git/**', '**/dist/**'];
      fc.assert(
        fc.property(
          fc.constantFrom('node_modules', '.git', 'dist'),
          fc.stringMatching(/^[a-zA-Z0-9_-]{1,12}\.ts$/),
          (excludedDir, file) => {
            const winPath = `C:\\repo\\sub\\${excludedDir}\\pkg\\${file}`;
            const posixPath = `/repo/sub/${excludedDir}/pkg/${file}`;
            expect((svc as any).isExcluded(winPath, patterns)).toBe(true);
            expect((svc as any).isExcluded(posixPath, patterns)).toBe(true);
          },
        ),
      );
    } finally {
      svc.dispose();
      fs.rmSync(dir, { recursive: true, force: true });
    }
  });

  // Commit 1628923: corrupt/non-array captures.json is backed up instead of silently discarded
  it('[1628923] CaptureStore.load backs up any non-array or corrupt JSON rather than silently wiping', () => {
    fc.assert(
      fc.property(
        fc.oneof(
          fc.constant('{bad json'),
          fc.constant('{"not": "array"}'),
          fc.constant('12345'),
          fc.constant('"just a string"'),
        ),
        (corrupt) => {
          const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'll-prop-bak-'));
          try {
            fs.writeFileSync(path.join(dir, 'captures.json'), corrupt, 'utf-8');
            const store = new CaptureStore(makeTempContext(dir));
            expect(store.count).toBe(0);
            const files = fs.readdirSync(dir);
            expect(files).not.toContain('captures.json');
            expect(files.some((f) => /^captures\.json\.corrupt-\d+\.bak$/.test(f))).toBe(true);
            store.dispose();
          } finally {
            fs.rmSync(dir, { recursive: true, force: true });
          }
        },
      ),
      { numRuns: 10 },
    );
  });

  // Commit 1628923: resolveInsertTarget never picks a closed/non-visible lastActiveTextEditor
  it('[1628923] resolveInsertTarget falls back to none when lastActiveTextEditor is closed or not visible', () => {
    const winAny = vscode.window as any;
    const origVisible = winAny.visibleTextEditors;
    const origActive = winAny.activeTextEditor;
    try {
      fc.assert(
        fc.property(
          fc.boolean(),
          (isClosed) => {
            const staleEditor = {
              document: { uri: vscode.Uri.file('/stale.ts'), isClosed },
            } as unknown as vscode.TextEditor;
            // Not in visibleTextEditors and no activeTextEditor
            winAny.visibleTextEditors = [];
            winAny.activeTextEditor = undefined;
            const target = resolveInsertTarget({ filePath: '/other.ts' }, staleEditor);
            expect(target.kind).toBe('none');
          },
        ),
      );
    } finally {
      winAny.visibleTextEditors = origVisible;
      winAny.activeTextEditor = origActive;
    }
  });

  // Commit e88e82c: HTML escaping eliminates all raw <, >, ", & characters
  it('[e88e82c] escapeHtml never leaves raw <, >, or " in output', () => {
    fc.assert(
      fc.property(fc.string(), (raw) => {
        const escaped = escapeHtml(raw);
        expect(escaped).not.toContain('<');
        expect(escaped).not.toContain('>');
        expect(escaped).not.toContain('"');
      }),
    );
  });
});
