import * as fs from 'fs';
import * as os from 'os';
import * as path from 'path';
import { execFileSync } from 'child_process';
import { performance } from 'perf_hooks';
import * as vscode from 'vscode';
import { minimatch } from 'minimatch';
import { CaptureStore } from '../src/store';
import { CaptureService } from '../src/capture';
import { locateCapturesForDocument } from '../src/ide/locator';

interface BenchStats {
  name: string;
  runsMs: number[];
  medianMs: number;
  minMs: number;
  maxMs: number;
}

function median(values: number[]): number {
  const sorted = [...values].sort((a, b) => a - b);
  const mid = Math.floor(sorted.length / 2);
  return sorted.length % 2 === 0
    ? (sorted[mid - 1] + sorted[mid]) / 2
    : sorted[mid];
}

function makeMemoryStorage() {
  const globalStateMap = new Map<string, unknown>();
  const secretMap = new Map<string, string>();
  return {
    globalState: {
      get: <T>(k: string, def?: T): T | undefined =>
        globalStateMap.has(k) ? (globalStateMap.get(k) as T) : def,
      update: (k: string, v: unknown) => {
        globalStateMap.set(k, v);
        return Promise.resolve();
      },
      keys: () => [...globalStateMap.keys()],
      setKeysForSync: () => {},
    },
    secrets: {
      get: (k: string) => Promise.resolve(secretMap.get(k)),
      store: (k: string, v: string) => {
        secretMap.set(k, v);
        return Promise.resolve();
      },
      delete: (k: string) => {
        secretMap.delete(k);
        return Promise.resolve();
      },
    },
  };
}

function makeContext(storageDir: string): vscode.ExtensionContext {
  const mem = makeMemoryStorage();
  return {
    globalStorageUri: { fsPath: storageDir },
    globalState: mem.globalState,
    secrets: mem.secrets,
    subscriptions: [],
  } as unknown as vscode.ExtensionContext;
}

function walkFiles(dir: string, excludeGlob: string | undefined, maxResults: number, out: vscode.Uri[]): void {
  if (out.length >= maxResults) { return; }
  const entries = fs.readdirSync(dir, { withFileTypes: true });
  for (const entry of entries) {
    if (out.length >= maxResults) { return; }
    const full = path.join(dir, entry.name);
    const norm = full.replace(/\\/g, '/');
    if (excludeGlob && minimatch(norm, excludeGlob, { dot: true })) {
      continue;
    }
    if (entry.isDirectory()) {
      // If excludeGlob prunes a subtree like **/node_modules/**, check dir + '/' too.
      if (excludeGlob && minimatch(norm + '/', excludeGlob, { dot: true })) {
        continue;
      }
      walkFiles(full, excludeGlob, maxResults, out);
    } else if (entry.isFile()) {
      out.push(vscode.Uri.file(full));
    }
  }
}

function createSampleWorkspace(root: string): { srcFiles: string[] } {
  fs.mkdirSync(root, { recursive: true });
  const srcDir = path.join(root, 'src');
  const nmDir = path.join(root, 'node_modules', 'pkg');
  const distDir = path.join(root, 'dist');
  fs.mkdirSync(srcDir, { recursive: true });
  fs.mkdirSync(nmDir, { recursive: true });
  fs.mkdirSync(distDir, { recursive: true });

  const srcFiles: string[] = [];
  const sampleBody = Array.from({ length: 40 }, (_, i) => `export const val_${i} = ${i};`).join('\n') + '\n';

  // 150 source files
  for (let i = 0; i < 150; i++) {
    const p = path.join(srcDir, `mod_${i}.ts`);
    fs.writeFileSync(p, sampleBody, 'utf-8');
    srcFiles.push(p);
  }
  // 200 node_modules files + 50 dist files (should be excluded)
  for (let i = 0; i < 200; i++) {
    fs.writeFileSync(path.join(nmDir, `dep_${i}.js`), sampleBody, 'utf-8');
  }
  for (let i = 0; i < 50; i++) {
    fs.writeFileSync(path.join(distDir, `out_${i}.js`), sampleBody, 'utf-8');
  }

  // Initialize a real git repo so captureGitContext actually runs git
  execFileSync('git', ['init'], { cwd: root, stdio: 'ignore', windowsHide: true });
  execFileSync('git', ['config', 'user.email', 'bench@example.com'], { cwd: root, stdio: 'ignore', windowsHide: true });
  execFileSync('git', ['config', 'user.name', 'Bench'], { cwd: root, stdio: 'ignore', windowsHide: true });
  execFileSync('git', ['add', 'src/mod_0.ts'], { cwd: root, stdio: 'ignore', windowsHide: true });
  execFileSync('git', ['commit', '-m', 'init'], { cwd: root, stdio: 'ignore', windowsHide: true });

  return { srcFiles };
}

async function seedEncryptedStore(ctx: vscode.ExtensionContext, count: number, srcFiles: string[]): Promise<void> {
  const store = await CaptureStore.create(ctx);
  for (let i = 0; i < count; i++) {
    const f = srcFiles[i % srcFiles.length];
    store.add({
      filePath: f,
      fileName: path.basename(f),
      language: 'typescript',
      insertedCode: `export function fn_${i}(x: number): number {\n  const a = x + ${i};\n  const b = a * 2;\n  return b;\n}\n`,
      linesAdded: 5,
      workspaceFolder: 'bench-ws',
      confidence: 0.85,
      source: 'ai',
      startLine: 0,
      endLine: 4,
    });
  }
  await store.flush();
  store.dispose();
}

function makeChangeEvent(filePath: string, text: string, docText: string): vscode.TextDocumentChangeEvent {
  const docLines = docText.split('\n');
  const lineCount = Math.max(1, docLines.length);
  return {
    document: {
      uri: vscode.Uri.file(filePath),
      languageId: 'typescript',
      fileName: filePath,
      isDirty: true,
      lineCount,
      getText: () => docText,
      lineAt: (n: number) => {
        const lineText = docLines[Math.min(n, docLines.length - 1)] ?? '';
        return {
          text: lineText,
          range: {
            end: { line: n, character: lineText.length, isEqual: () => false },
          },
        };
      },
    },
    reason: undefined,
    contentChanges: [
      {
        text,
        range: {
          start: { line: 0, character: 0 },
          end: { line: 0, character: 0, isEqual: () => false },
        },
        rangeLength: 0,
        rangeOffset: 0,
      },
    ],
  } as unknown as vscode.TextDocumentChangeEvent;
}

async function measure(name: string, runs: number, fn: () => Promise<void>): Promise<BenchStats> {
  // 1 warmup run
  await fn();
  const runsMs: number[] = [];
  for (let i = 0; i < runs; i++) {
    const t0 = performance.now();
    await fn();
    runsMs.push(performance.now() - t0);
  }
  return {
    name,
    runsMs,
    medianMs: median(runsMs),
    minMs: Math.min(...runsMs),
    maxMs: Math.max(...runsMs),
  };
}

async function main() {
  const RUNS = 7;
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'll-bench-ws-'));
  const storageBase = fs.mkdtempSync(path.join(os.tmpdir(), 'll-bench-store-'));
  const { srcFiles } = createSampleWorkspace(root);

  // Configure vscode mock to mirror real workspace defaults
  const wsAny = vscode.workspace as any;
  const origGetConfig = wsAny.getConfiguration;
  const origGetWsFolder = wsAny.getWorkspaceFolder;
  const origFindFiles = wsAny.findFiles;
  const origCreateWatcher = wsAny.createFileSystemWatcher;

  const defaultExcludes = ['**/node_modules/**', '**/.git/**', '**/dist/**'];
  // eslint-disable-next-line @typescript-eslint/no-var-requires
  const vscodeMut = require('vscode');
  if (!vscodeMut.Range) {
    vscodeMut.Range = class {
      start: { line: number; character: number };
      end: { line: number; character: number };
      constructor(sl: number, sc: number, el: number, ec: number) {
        this.start = { line: sl, character: sc };
        this.end = { line: el, character: ec };
      }
    };
  }
  wsAny.workspaceFolders = [{ uri: vscode.Uri.file(root), name: 'bench-ws' }];
  wsAny.getWorkspaceFolder = () => wsAny.workspaceFolders[0];
  wsAny.getConfiguration = () => ({
    get: <T>(key: string, def: T): T => {
      if (key === 'excludePatterns') { return defaultExcludes as unknown as T; }
      if (key === 'maxStoredCaptures') { return 1000 as unknown as T; }
      if (key === 'minInsertionLines') { return 4 as unknown as T; }
      if (key === 'captureEnabled') { return true as unknown as T; }
      if (key === 'clipboardPasteDetection') { return true as unknown as T; }
      return def;
    },
  });
  wsAny.findFiles = async (_inc: string, exc?: string, max = 5000) => {
    const out: vscode.Uri[] = [];
    walkFiles(root, exc, max, out);
    return out;
  };

  try {
    // Prepare a pre-populated 500-record encrypted store template
    const templateCtx = makeContext(storageBase);
    await seedEncryptedStore(templateCtx, 500, srcFiles);
    const savedKey = await templateCtx.secrets.get('lineagelens.base.captureStoreKey');

    const results: BenchStats[] = [];

    // 1. Activation: CaptureStore.create (decrypt 500 records) + CaptureService.start (findFiles + snapshots + git)
    results.push(await measure('activation_full_500_records_400_files', RUNS, async () => {
      const runDir = fs.mkdtempSync(path.join(os.tmpdir(), 'll-bench-act-'));
      fs.copyFileSync(path.join(storageBase, 'captures.json'), path.join(runDir, 'captures.json'));
      const ctx = makeContext(runDir);
      if (savedKey) { await ctx.secrets.store('lineagelens.base.captureStoreKey', savedKey); }

      let watcherCreatedResolve!: () => void;
      const watcherCreated = new Promise<void>(r => { watcherCreatedResolve = r; });
      wsAny.createFileSystemWatcher = () => {
        watcherCreatedResolve();
        return origCreateWatcher();
      };

      const store = await CaptureStore.create(ctx);
      const bar = vscode.window.createStatusBarItem();
      const svc = new CaptureService(store, bar, ctx, () => {});
      svc.start();
      await watcherCreated;
      // Wait for background git warmup to settle if still running
      while (!(svc as any)._gitContext?.available) {
        await new Promise(r => setTimeout(r, 2));
      }
      svc.dispose();
      store.dispose();
      wsAny.createFileSystemWatcher = origCreateWatcher;
      fs.rmSync(runDir, { recursive: true, force: true });
    }));

    // 2. Sub-threshold keystrokes (500 single-char edits)
    {
      const runDir = fs.mkdtempSync(path.join(os.tmpdir(), 'll-bench-keys-'));
      const ctx = makeContext(runDir);
      const store = await CaptureStore.create(ctx);
      const svc = new CaptureService(store, vscode.window.createStatusBarItem(), ctx, () => {});
      const docText = fs.readFileSync(srcFiles[0], 'utf-8');
      const ev = makeChangeEvent(srcFiles[0], 'x', docText);

      results.push(await measure('keystrokes_500_single_char', RUNS, async () => {
        for (let i = 0; i < 500; i++) {
          await (svc as any).handleChange(ev);
        }
      }));

      svc.dispose();
      store.dispose();
      fs.rmSync(runDir, { recursive: true, force: true });
    }

    // 3. Multi-line AI captures + encrypted flush (50 x 12-line captures on 500-record encrypted store)
    {
      const aiBlock = Array.from({ length: 12 }, (_, i) => `  const item_${i} = authenticate(token_${i});`).join('\n');
      const docText = fs.readFileSync(srcFiles[0], 'utf-8') + '\n' + aiBlock;
      const ev = makeChangeEvent(srcFiles[0], aiBlock, docText);

      results.push(await measure('capture_50_multiline_encrypted_flush', RUNS, async () => {
        const runDir = fs.mkdtempSync(path.join(os.tmpdir(), 'll-bench-cap-'));
        fs.copyFileSync(path.join(storageBase, 'captures.json'), path.join(runDir, 'captures.json'));
        const ctx = makeContext(runDir);
        if (savedKey) { await ctx.secrets.store('lineagelens.base.captureStoreKey', savedKey); }
        const store = await CaptureStore.create(ctx);
        const svc = new CaptureService(store, vscode.window.createStatusBarItem(), ctx, () => {});
        // Warm git cache so handleChange doesn't spawn background git during loop
        (svc as any)._gitContext = { available: true, branch: 'main', commit: 'abc123', dirty: false };
        (svc as any)._gitContextAt = Date.now();

        for (let i = 0; i < 50; i++) {
          await (svc as any).handleChange(ev);
          await store.flush();
        }
        svc.dispose();
        store.dispose();
        fs.rmSync(runDir, { recursive: true, force: true });
      }));
    }

    // 4. Store add + flush (200 adds into 500-record encrypted store, flush every 10)
    results.push(await measure('store_200_adds_20_flushes_encrypted', RUNS, async () => {
      const runDir = fs.mkdtempSync(path.join(os.tmpdir(), 'll-bench-store200-'));
      fs.copyFileSync(path.join(storageBase, 'captures.json'), path.join(runDir, 'captures.json'));
      const ctx = makeContext(runDir);
      if (savedKey) { await ctx.secrets.store('lineagelens.base.captureStoreKey', savedKey); }
      const store = await CaptureStore.create(ctx);

      for (let i = 0; i < 200; i++) {
        store.add({
          filePath: srcFiles[i % srcFiles.length],
          fileName: path.basename(srcFiles[i % srcFiles.length]),
          language: 'typescript',
          insertedCode: `function gen_${i}() {\n  const x = ${i};\n  const y = x * 2;\n  return y;\n}`,
          linesAdded: 5,
          workspaceFolder: 'bench-ws',
          confidence: 0.8,
          source: 'ai',
          startLine: i % 30,
          endLine: (i % 30) + 4,
        });
        if ((i + 1) % 10 === 0) {
          await store.flush();
        }
      }
      store.dispose();
      fs.rmSync(runDir, { recursive: true, force: true });
    }));

    // 5. Filesystem capture (20 disk writes via handleFilesystemChange)
    {
      const target = path.join(root, 'src', 'fs_target.ts');
      const before = 'const header = 1;\nconst footer = 2;\n';
      const after = 'const header = 1;\nconst a = 1;\nconst b = 2;\nconst c = 3;\nconst d = 4;\nconst e = 5;\nconst footer = 2;\n';
      fs.writeFileSync(target, after, 'utf-8');

      results.push(await measure('fs_watcher_20_changes', RUNS, async () => {
        const runDir = fs.mkdtempSync(path.join(os.tmpdir(), 'll-bench-fs-'));
        const ctx = makeContext(runDir);
        const store = await CaptureStore.create(ctx);
        const svc = new CaptureService(store, vscode.window.createStatusBarItem(), ctx, () => {});
        (svc as any)._gitContext = { available: true, branch: 'main', commit: 'abc123', dirty: false };
        (svc as any)._gitContextAt = Date.now();
        const key = (svc as any).snapshotKey(target);

        for (let i = 0; i < 20; i++) {
          (svc as any)._fileSnapshots.set(key, before);
          await (svc as any).handleFilesystemChange(vscode.Uri.file(target), false);
        }
        await store.flush();
        svc.dispose();
        store.dispose();
        fs.rmSync(runDir, { recursive: true, force: true });
      }));
    }

    // 6. IDE locator (50 x locateCapturesForDocument on a 500-line doc with 25 captures in a 500-record store)
    {
      const runDir = fs.mkdtempSync(path.join(os.tmpdir(), 'll-bench-loc-'));
      const ctx = makeContext(runDir);
      const store = await CaptureStore.create(ctx);
      const docLines: string[] = [];
      for (let i = 0; i < 500; i++) { docLines.push(`const line_${i} = ${i};`); }
      const targetPath = srcFiles[0];
      for (let c = 0; c < 25; c++) {
        const start = c * 15;
        const snippet = docLines.slice(start, start + 5).join('\n');
        store.add({
          filePath: targetPath,
          fileName: path.basename(targetPath),
          language: 'typescript',
          insertedCode: snippet,
          linesAdded: 5,
          workspaceFolder: 'bench-ws',
          startLine: start,
          endLine: start + 4,
        });
      }
      for (let i = 0; i < 475; i++) {
        const f = srcFiles[(i % (srcFiles.length - 1)) + 1];
        store.add({
          filePath: f,
          fileName: path.basename(f),
          language: 'typescript',
          insertedCode: 'const other = 1;\nconst b = 2;\nconst c = 3;\nconst d = 4;',
          linesAdded: 4,
          workspaceFolder: 'bench-ws',
        });
      }
      const docText = docLines.join('\n');
      const fakeDoc = {
        uri: vscode.Uri.file(targetPath),
        lineCount: docLines.length,
        getText: () => docText,
        lineAt: (n: number) => ({ text: docLines[n] ?? '' }),
      } as unknown as vscode.TextDocument;

      results.push(await measure('locator_50_calls_25_hits_500_store', RUNS, async () => {
        for (let i = 0; i < 50; i++) {
          locateCapturesForDocument(store, fakeDoc);
        }
      }));
      store.dispose();
      fs.rmSync(runDir, { recursive: true, force: true });
    }

    console.log(JSON.stringify({ node: process.version, platform: process.platform, runs: RUNS, results }, null, 2));
  } finally {
    wsAny.getConfiguration = origGetConfig;
    wsAny.getWorkspaceFolder = origGetWsFolder;
    wsAny.findFiles = origFindFiles;
    wsAny.createFileSystemWatcher = origCreateWatcher;
    fs.rmSync(root, { recursive: true, force: true });
    fs.rmSync(storageBase, { recursive: true, force: true });
  }
}

main().catch((err) => {
  console.error(err);
  process.exit(1);
});
