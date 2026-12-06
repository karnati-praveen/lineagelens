import * as vscode from 'vscode';
import * as fs from 'fs';
import * as path from 'path';
import { CaptureStore, CaptureSource, ReviewState } from './store';
import { CaptureService } from './capture';
import { selectForGate, hasBlockingFindings, gateSummaryLine } from './review/precommit';
import { buildPrSummary } from './review/prSummary';
import { execFile } from 'child_process';
import { promisify } from 'util';
import { buildDetailPanel } from './sidebar';
import { CaptureWebviewProvider } from './webviewSidebar';
import { captureStoreTojsonl } from './agentTrace';
import { redactRecords, containsSecret } from './secrets';
import { verifyEvidence } from './evidence/verifier';
import { buildCapsule } from './evidence/exportCapsule';
import { buildRecallSet, buildRecallReport } from './risk/recall';
import { scanInstructionFiles, InstructionFile } from './risk/instructionScan';
import { runWelcomeFlow, promptAndSaveEmail, removeEmail } from './welcomeFlow';
import { openWelcomePanel } from './welcome';
import { runBaseConnectWizard, disconnectBaseServer } from './sync/connectWizard';
import { CaptureCodeLensProvider } from './ide/codeLens';
import { CaptureHoverProvider } from './ide/hover';
import { CaptureDecorations } from './ide/decorations';
import { openFileTimeline } from './ide/timeline';
import { resolveInsertTarget, insertIntoEditor, insertAtDocumentEnd } from './ide/insertTarget';
function shouldRedactOnEgress(): boolean {return vscode.workspace.getConfiguration('lineagelensBase').get<boolean>('redactSecretsOnEgress', true);}
function resolveId(idOrItem: unknown): string {if (typeof idOrItem === 'string') { return idOrItem; } if (idOrItem && typeof idOrItem === 'object' && 'record' in idOrItem) {const rec = (idOrItem as { record?: { id?: string } }).record; return typeof rec?.id === 'string' ? rec.id : '';} return '';}
const execFileAsync = promisify(execFile);
async function getStagedFiles(cwd: string): Promise<string[] | null> {
  try {
    const root = (await execFileAsync('git', ['rev-parse', '--show-toplevel'], { cwd, windowsHide: true })).stdout.trim();
    const out = (await execFileAsync('git', ['diff', '--cached', '--name-only'], { cwd, windowsHide: true })).stdout;
    return out
      .split('\n')
      .map(s => s.trim())
      .filter(Boolean)
      .map(rel => path.join(root, rel));
  } catch {
    return null;
  }
}
function defaultExportUri(fileName: string): vscode.Uri | undefined {const folder = vscode.workspace.workspaceFolders?.[0]?.uri.fsPath; return folder ? vscode.Uri.file(path.join(folder, fileName)) : undefined;}
function writeExportFile(fsPath: string, content: string): boolean {
  try {
    fs.writeFileSync(fsPath, content, 'utf-8');
    return true;
  } catch {
    vscode.window.showErrorMessage(
      `LineageLens: Could not write ${fsPath} — check disk space and file permissions.`,
    );
    return false;
  }
}
async function saveAndOfferOpen(uri: vscode.Uri, content: string, message: string): Promise<void> {
  if (!writeExportFile(uri.fsPath, content)) { return; }
  const open = await vscode.window.showInformationMessage(message, 'Open File');
  if (open === 'Open File') {Promise.resolve(vscode.workspace.openTextDocument(uri).then(doc => vscode.window.showTextDocument(doc))).catch(() => {});}
}
async function isProxyHealthy(proxyHealthUrl: string): Promise<boolean> {
  if (!proxyHealthUrl) { return false; }
  const controller = new AbortController();
  const timeoutId = setTimeout(() => controller.abort(), 1500);
  try {const resp = await fetch(proxyHealthUrl, { method: 'GET', signal: controller.signal }); return resp.ok;} catch {return false;} finally {clearTimeout(timeoutId);}
}
function instructionFilesFor(filePath: string): InstructionFile[] {const folder = vscode.workspace.getWorkspaceFolder(vscode.Uri.file(filePath)); const root = folder?.uri.fsPath ?? vscode.workspace.workspaceFolders?.[0]?.uri.fsPath; return root ? scanInstructionFiles(root) : [];}
export async function activate(context: vscode.ExtensionContext): Promise<void> {
  const store = await CaptureStore.create(context);
  const statusBar = vscode.window.createStatusBarItem(vscode.StatusBarAlignment.Right, 100);
  statusBar.command = 'lineagelens.refreshSidebar';
  statusBar.text = `$(history) ${store.count} captures`;
  statusBar.tooltip = 'LineageLens — click to refresh';
  statusBar.show();
  context.subscriptions.push(statusBar);
  const clearBar = vscode.window.createStatusBarItem(vscode.StatusBarAlignment.Left, 0);
  clearBar.command = 'lineagelens.clearAll';
  clearBar.text = `$(trash) LL: clear`;
  clearBar.tooltip = 'LineageLens: delete all AI captures';
  clearBar.show();
  context.subscriptions.push(clearBar);
  const modeBar = vscode.window.createStatusBarItem(vscode.StatusBarAlignment.Right, 99);
  modeBar.command = 'lineagelens.showModeInfo';
  modeBar.text = '$(sync~spin) LL: checking...';
  modeBar.tooltip = 'LineageLens mode — click for details';
  modeBar.show();
  context.subscriptions.push(modeBar);
  const webviewProvider = new CaptureWebviewProvider(store, () => syncUi());
  context.subscriptions.push(vscode.window.registerWebviewViewProvider(CaptureWebviewProvider.VIEW_ID, webviewProvider, { webviewOptions: { retainContextWhenHidden: true } },),);
  const syncUi = () => {
    webviewProvider.refresh();
    statusBar.text = `$(history) ${store.count} captures`;
    refreshIdeSurfaces();
  };
  const codeLensProvider = new CaptureCodeLensProvider(store);
  const decorations = new CaptureDecorations(store);
  context.subscriptions.push(vscode.languages.registerCodeLensProvider({ scheme: 'file' }, codeLensProvider), vscode.languages.registerHoverProvider({ scheme: 'file' }, new CaptureHoverProvider(store)), decorations,);
  function refreshIdeSurfaces(): void {codeLensProvider.refresh(); decorations.apply(vscode.window.activeTextEditor);}
  let lastActiveTextEditor = vscode.window.activeTextEditor;
  context.subscriptions.push(vscode.window.onDidChangeActiveTextEditor(editor => {if (editor) { lastActiveTextEditor = editor; } decorations.apply(editor);}),);
  let ideDebounce: ReturnType<typeof setTimeout> | null = null;
  context.subscriptions.push(
    vscode.workspace.onDidChangeTextDocument(e => {if (e.document !== vscode.window.activeTextEditor?.document) { return; } if (ideDebounce !== null) { clearTimeout(ideDebounce); } ideDebounce = setTimeout(() => { ideDebounce = null; refreshIdeSurfaces(); }, 400);}),
    { dispose: () => { if (ideDebounce !== null) { clearTimeout(ideDebounce); } } },
  );
  decorations.apply(vscode.window.activeTextEditor);
  async function insertRecord(record: { insertedCode: string; fileName: string; filePath?: string }): Promise<void> {
    const target = resolveInsertTarget(record, lastActiveTextEditor);
    const editor = target.kind === 'none' ? undefined : target.editor;
    if (!editor) {
      if (!record.filePath) {vscode.window.showWarningMessage('LineageLens: No active editor — open a file first.'); return;}
      try {
        if (!await insertAtDocumentEnd(record.filePath, record.insertedCode)) {
          vscode.window.showWarningMessage(`LineageLens: Could not insert code into "${record.fileName}".`);
        }
      } catch {
        vscode.window.showWarningMessage(`LineageLens: Could not open ${record.filePath} — the file may have moved or been deleted.`);
      }
      return;
    }
    if (!await insertIntoEditor(editor, record.insertedCode)) {
      vscode.window.showWarningMessage(`LineageLens: Could not insert code into "${record.fileName}".`);
    }
  }
  function copyRecord(record: { insertedCode: string; fileName: string }): void {
    Promise.resolve(vscode.env.clipboard.writeText(record.insertedCode)).then(() => {
      vscode.window.showInformationMessage(`LineageLens: Copied code from "${record.fileName}".`);
    }).catch(() => {
      vscode.window.showWarningMessage('LineageLens: Copy failed — the clipboard is unavailable.');
    });
  }
  async function revealRecord(record: { filePath: string }): Promise<void> {
    if (!record.filePath) {vscode.window.showWarningMessage('LineageLens: This capture has no file path.'); return;}
    try {
      const doc = await vscode.workspace.openTextDocument(vscode.Uri.file(record.filePath));
      await vscode.window.showTextDocument(doc, { preview: true, viewColumn: vscode.ViewColumn.One });
    } catch {
      vscode.window.showWarningMessage(`LineageLens: Could not open ${record.filePath} — the file may have moved or been deleted.`);
    }
  }
  async function deleteRecord(id: string, fileName: string): Promise<boolean> {
    const answer = await vscode.window.showWarningMessage(
      `Delete this capture from "${fileName}"? This cannot be undone.`,
      { modal: true },
      'Delete',
    );
    if (answer !== 'Delete') { return false; }
    const removed = store.remove(id);
    if (removed) { syncUi(); }
    return removed;
  }
  const captureService = new CaptureService(store, statusBar, context, () => syncUi());
  captureService.start();
  captureService.retryOutbox().catch(() => {});
  context.subscriptions.push({ dispose: () => captureService.dispose() });
  context.subscriptions.push({ dispose: () => store.dispose() });
  context.subscriptions.push(
    vscode.commands.registerCommand('lineagelens.openCapture', (idOrItem: unknown) => {
      const id = resolveId(idOrItem);
      const record = id ? store.getById(id) : undefined;
      if (!record) {vscode.window.showErrorMessage('LineageLens: Capture not found.'); return;}
      const panel = vscode.window.createWebviewPanel(
        'lineagelens.captureDetail',
        `Capture: ${record.fileName}`,
        vscode.ViewColumn.Beside,
        { enableScripts: true, retainContextWhenHidden: true },
      );
      const instructionFiles = instructionFilesFor(record.filePath);
      buildDetailPanel(panel, record, instructionFiles);
      panel.webview.onDidReceiveMessage(async (msg: { type: string; source?: string; state?: string; note?: string }) => {
        const current = store.getById(id);
        if (!current) {if (msg.type !== 'delete') { vscode.window.showWarningMessage('LineageLens: This capture no longer exists.'); } panel.dispose(); return;}
        switch (msg.type) {
          case 'insert': await insertRecord(current); break;
          case 'copy':   copyRecord(current); break;
          case 'reveal': await revealRecord(current); break;
          case 'delete':
            if (await deleteRecord(id, current.fileName)) { panel.dispose(); }
            break;
          case 'reclassify': {
            const src = msg.source as CaptureSource;
            if (src === 'ai' || src === 'paste' || src === 'unknown') {
              const updated = store.setClassification(id, src);
              const note = typeof msg.note === 'string' ? msg.note : '';
              const withNote = updated && note !== (updated.reviewNote ?? '')
                ? (store.setReviewState(id, updated.reviewState ?? 'unreviewed', note) ?? updated)
                : updated;
              if (withNote) { syncUi(); buildDetailPanel(panel, withNote, instructionFiles); }
            }
            break;
          }
          case 'review': {
            const valid: ReviewState[] = ['unreviewed', 'reviewed', 'needs_changes', 'rejected', 'accepted'];
            const target = msg.state && valid.includes(msg.state as ReviewState)
              ? (msg.state as ReviewState)
              : (current.reviewState ?? 'unreviewed');
            const updated = store.setReviewState(id, target, msg.note);
            if (updated) { syncUi(); buildDetailPanel(panel, updated, instructionFiles); }
            break;
          }
          case 'recall': {
            const set = buildRecallSet(current, store.getAll());
            if (set.matches.length === 0) {vscode.window.showInformationMessage('LineageLens: no other captures resemble this block — nothing to recall.',); break;}
            const doc = await vscode.workspace.openTextDocument({content: buildRecallReport(set), language: 'markdown',});
            await vscode.window.showTextDocument(doc, { preview: false, viewColumn: vscode.ViewColumn.Beside });
            break;
          }
        }
      }, undefined, context.subscriptions);
    }),
  );
  context.subscriptions.push(vscode.commands.registerCommand('lineagelens.refreshSidebar', () => {webviewProvider.refresh(); captureService.updateStatusBar();}),);
  context.subscriptions.push(
    vscode.commands.registerCommand('lineagelens.diagnostics', async () => {
      const cfg = vscode.workspace.getConfiguration('lineagelensBase');
      const lines = [
        'LineageLens Base diagnostics',
        `version=${context.extension.packageJSON?.version ?? 'unknown'}`,
        `workspaceFolders=${(vscode.workspace.workspaceFolders ?? []).map(f => f.uri.fsPath).join('; ') || 'none'}`,
        `storePath=${store.getStoragePath()}`,
        `storeCount=${store.count}`,
        `captureEnabled=${cfg.get<boolean>('captureEnabled', true)}`,
        `minInsertionLines=${cfg.get<number>('minInsertionLines', 4)}`,
        `excludePatterns=${JSON.stringify(cfg.get<string[]>('excludePatterns', []))}`,
        webviewProvider.diagnostics(),
      ];
      const doc = await vscode.workspace.openTextDocument({ content: lines.join('\n'), language: 'plaintext' });
      await vscode.window.showTextDocument(doc, { preview: false, viewColumn: vscode.ViewColumn.Beside });
    }),
  );
  context.subscriptions.push(
    vscode.commands.registerCommand('lineagelens.ignoreFromCapture', async (uri?: vscode.Uri) => {
      const target = (uri instanceof vscode.Uri ? uri : undefined)
        ?? vscode.window.activeTextEditor?.document.uri;
      if (!target || target.scheme !== 'file') {vscode.window.showInformationMessage('LineageLens: Right-click a file or folder in the Explorer, or run this with a file open.',); return;}
      let isDir = false;
      try {
        const stat = await vscode.workspace.fs.stat(target);
        isDir = (stat.type & vscode.FileType.Directory) !== 0;
      } catch {
        vscode.window.showWarningMessage(`LineageLens: Could not read ${target.fsPath}.`);
        return;
      }
      const folder = vscode.workspace.getWorkspaceFolder(target);
      const scoped = vscode.workspace.getConfiguration('lineagelensBase', folder?.uri);
      const rel = folder
        ? path.relative(folder.uri.fsPath, target.fsPath).split(path.sep).join('/')
        : path.basename(target.fsPath);
      const pattern = isDir ? `**/${rel}/**` : `**/${rel}`;
      const current = scoped.get<string[]>('excludePatterns', []) ?? [];
      if (current.includes(pattern)) {
        vscode.window.showInformationMessage(`LineageLens: "${rel}" is already ignored.`);
        return;
      }
      await scoped.update('excludePatterns', [...current, pattern], folder ? vscode.ConfigurationTarget.WorkspaceFolder : vscode.ConfigurationTarget.Global,);
      vscode.window.showInformationMessage(
        `LineageLens: will no longer capture ${isDir ? 'anything under ' : ''}"${rel}".`,
      );
    }),
  );
  context.subscriptions.push(
    vscode.commands.registerCommand('lineagelens.searchCaptures', async () => {
      const records = store.getAll();
      if (records.length === 0) {vscode.window.showInformationMessage('LineageLens: No captures yet — copy or generate code to create one.'); return;}
      const pick = await vscode.window.showQuickPick(
        records.map(r => {
          const firstLine = (r.insertedCode ?? '').split('\n').map(l => l.trim()).find(Boolean) ?? '';
          return {
            label: r.fileName,
            description: `${r.language ?? 'text'} · +${r.linesAdded} · ${r.source ?? 'unknown'}`,
            detail: firstLine.slice(0, 120),
            id: r.id,
          };
        }),
        {placeHolder: 'Search captures by file, language, source, or code…', matchOnDescription: true, matchOnDetail: true,},
      );
      if (pick) {vscode.commands.executeCommand('lineagelens.openCapture', pick.id);}
    }),
  );
  context.subscriptions.push(
    vscode.commands.registerCommand('lineagelens.clearAll', async () => {
      const answer = await vscode.window.showWarningMessage(
        `Clear all ${store.count} captured records? This cannot be undone.`,
        { modal: true },
        'Clear All',
      );
      if (answer === 'Clear All') {store.clear(); syncUi(); vscode.window.showInformationMessage('LineageLens: All captures cleared.');}
    }),
  );
  context.subscriptions.push(
    vscode.commands.registerCommand('lineagelens.exportJson', async () => {
      const saveOptions: vscode.SaveDialogOptions = { filters: { JSON: ['json'] } };
      const defaultUri = defaultExportUri(`lineagelens-captures-${Date.now()}.json`);
      if (defaultUri) { saveOptions.defaultUri = defaultUri; }
      const uri = await vscode.window.showSaveDialog(saveOptions);
      if (!uri) return;
      const redact = shouldRedactOnEgress();
      const { records, total } = redact
        ? redactRecords(store.getAll())
        : { records: store.getAll(), total: 0 };
      const secretNote = total > 0 ? ` (${total} secret${total !== 1 ? 's' : ''} redacted)` : '';
      await saveAndOfferOpen(
        uri,
        JSON.stringify(records, null, 2),
        `LineageLens: Exported ${store.count} captures${secretNote}.`,
      );
    }),
  );
  context.subscriptions.push(
    vscode.commands.registerCommand('lineagelens.exportAgentTrace', async () => {
      const cfg = vscode.workspace.getConfiguration('lineagelensBase');
      const workspaceId = cfg.get<string>('workspaceId', 'vscode-capture') || 'vscode-capture';
      const saveOptions: vscode.SaveDialogOptions = { filters: { 'Agent Trace JSONL': ['jsonl'] } };
      const defaultUri = defaultExportUri(`lineagelens-agent-trace-${Date.now()}.jsonl`);
      if (defaultUri) { saveOptions.defaultUri = defaultUri; }
      const uri = await vscode.window.showSaveDialog(saveOptions);
      if (!uri) { return; }
      const redact = shouldRedactOnEgress();
      const { records, total } = redact
        ? redactRecords(store.getAll())
        : { records: store.getAll(), total: 0 };
      const jsonl = captureStoreTojsonl(records, workspaceId);
      const secretNote = total > 0 ? ` (${total} secret${total !== 1 ? 's' : ''} redacted)` : '';
      await saveAndOfferOpen(
        uri,
        jsonl,
        `LineageLens: Exported ${store.count} captures as Agent Trace${secretNote}.`,
      );
    }),
  );
  context.subscriptions.push(vscode.commands.registerCommand('lineagelens.insertAtCursor', async (idOrItem: unknown) => {const id = resolveId(idOrItem); const record = id ? store.getById(id) : undefined; if (!record) {vscode.window.showErrorMessage('LineageLens: Capture not found.'); return;} await insertRecord(record);}),);
  context.subscriptions.push(vscode.commands.registerCommand('lineagelens.copyCode', (idOrItem: unknown) => {const id = resolveId(idOrItem); const record = id ? store.getById(id) : undefined; if (!record) { return; } copyRecord(record);}),);
  context.subscriptions.push(vscode.commands.registerCommand('lineagelens.deleteCapture', async (idOrItem: unknown) => {const id = resolveId(idOrItem); const record = id ? store.getById(id) : undefined; if (!record) { return; } await deleteRecord(id, record.fileName);}),);
  context.subscriptions.push(vscode.commands.registerCommand('lineagelens.revealInFile', async (idOrItem: unknown) => {const id = resolveId(idOrItem); const record = id ? store.getById(id) : undefined; if (!record) { return; } await revealRecord(record);}),);
  context.subscriptions.push(vscode.commands.registerCommand('lineagelens.showFileTimeline', () => {openFileTimeline(store, context);}),);
  context.subscriptions.push(
    vscode.commands.registerCommand('lineagelens.toggleFocusMode', () => {
      const on = decorations.toggleFocusMode();
      decorations.apply(vscode.window.activeTextEditor);
      vscode.window.showInformationMessage(on ? 'LineageLens AI Focus Mode on — showing only drifted or needs-changes captures.' : 'LineageLens AI Focus Mode off — showing all captures.',);
    }),
  );
  context.subscriptions.push(
    vscode.commands.registerCommand('lineagelens.checkBeforeCommit', async () => {
      const folders = (vscode.workspace.workspaceFolders ?? []).map(f => f.uri.fsPath);
      const stagedByFolder = new Map<string, string[]>();
      for (const folder of folders) {const partial = await getStagedFiles(folder); if (partial !== null) { stagedByFolder.set(folder, partial); }}
      let staged: string[] | null = null;
      if (stagedByFolder.size === folders.length && folders.length > 0) {
        staged = [...stagedByFolder.values()].flat();
      } else if (stagedByFolder.size > 0) {
        const failedRoots = folders.filter(f => !stagedByFolder.has(f));
        const underFailedRoot = (p: string) => {const resolved = path.resolve(p); return failedRoots.some(r => resolved === path.resolve(r) || resolved.startsWith(path.resolve(r) + path.sep));};
        staged = [...stagedByFolder.values()].flat();
        for (const r of store.getAll()) {if (r.filePath && underFailedRoot(r.filePath) && !staged.includes(r.filePath)) {staged.push(r.filePath);}}
      }
      if (staged !== null && staged.length === 0) {vscode.window.showInformationMessage('LineageLens: no staged changes to check.'); return;}
      const targetPaths = staged ?? store.getAll().map(r => r.filePath);
      const scope = staged ? 'staged changes' : 'captured files (git unavailable)';
      const buckets = selectForGate(store.getAll(), targetPaths);
      if (!hasBlockingFindings(buckets)) {
        vscode.window.showInformationMessage(`LineageLens: ✓ ${gateSummaryLine(buckets)}`);
        return;
      }
      const action = await vscode.window.showWarningMessage(
        `LineageLens: ${gateSummaryLine(buckets)} in ${scope}.`,
        'Show captures',
      );
      if (action === 'Show captures') {void vscode.commands.executeCommand('lineagelens.captures.focus');}
    }),
  );
  context.subscriptions.push(vscode.commands.registerCommand('lineagelens.exportPrSummary', async () => {const summary = buildPrSummary(store.getAll()); const doc = await vscode.workspace.openTextDocument({ content: summary, language: 'markdown' }); await vscode.window.showTextDocument(doc, { preview: false });}),);
  context.subscriptions.push(
    vscode.commands.registerCommand('lineagelens.verifyEvidence', () => {
      void context.globalState.update('lineagelens.tour.verified', true);
      const report = verifyEvidence(store.getAll());
      if (report.ok) {
        vscode.window.showInformationMessage(`LineageLens: ${report.summary}`);
      } else {
        vscode.window.showWarningMessage(`LineageLens: ${report.summary}`);
      }
    }),
  );
  context.subscriptions.push(
    vscode.commands.registerCommand('lineagelens.exportCapsule', async () => {
      const records = store.getAll();
      if (records.length === 0) {vscode.window.showInformationMessage('LineageLens: no captures to export.'); return;}
      if (shouldRedactOnEgress() && records.some(r => containsSecret(r.insertedCode))) {
        const proceed = await vscode.window.showWarningMessage('This evidence capsule contains code with detected secrets. Redacting would break ' + 'verification, so the capsule keeps the original code. Export anyway?', { modal: true }, 'Export anyway',);
        if (proceed !== 'Export anyway') { return; }
      }
      const saveOptions: vscode.SaveDialogOptions = { filters: { 'LineageLens Capsule': ['llcapsule'] } };
      const defaultUri = defaultExportUri(`lineagelens-capsule-${Date.now()}.llcapsule`);
      if (defaultUri) { saveOptions.defaultUri = defaultUri; }
      const uri = await vscode.window.showSaveDialog(saveOptions);
      if (!uri) { return; }
      const cfg = vscode.workspace.getConfiguration('lineagelensBase');
      const workspaceId = cfg.get<string>('workspaceId', 'vscode-capture') || 'vscode-capture';
      const capsule = buildCapsule(records, workspaceId, new Date().toISOString());
      await saveAndOfferOpen(
        uri,
        JSON.stringify(capsule, null, 2),
        `LineageLens: Exported evidence capsule — ${capsule.verification.summary}`,
      );
    }),
  );
  async function checkMode(): Promise<void> {
    const cfg = vscode.workspace.getConfiguration('lineagelensBase');
    const proxyHealthUrl = (cfg.get<string>('proxyHealthUrl', 'http://localhost:8788/proxy-health') ?? '').trim();
    const backendUrl = (cfg.get<string>('backendUrl', '') ?? '').trim();
    if (await isProxyHealthy(proxyHealthUrl)) {modeBar.text = '$(shield) LL: Power'; modeBar.tooltip = 'LineageLens Power Mode — proxy is running, full prompt + model capture active'; return;}
    if (backendUrl) {
      modeBar.text = '$(zap) LL: Easy';
      modeBar.tooltip = 'LineageLens Easy Mode — file-level captures sent to backend (confidence ~0.35). Start the proxy for Power Mode.';
    } else {
      modeBar.text = '$(zap) LL: Easy (local)';
      modeBar.tooltip = 'LineageLens Easy Mode — captures stored locally only. Set lineagelensBase.backendUrl to sync to a backend.';
    }
  }
  checkMode().catch(() => {});
  const modeCheckInterval = setInterval(() => { checkMode().catch(() => {}); }, 30_000);
  context.subscriptions.push({ dispose: () => clearInterval(modeCheckInterval) });
  async function maybeShowUpgradeHint(): Promise<void> {
    const cfg = vscode.workspace.getConfiguration('lineagelensBase');
    const backendUrl = (cfg.get<string>('backendUrl', '') ?? '').trim();
    if (!backendUrl) { return; }
    const hasSeenHint = context.globalState.get<boolean>('lineagelens.proxyUpgradeHintShown', false);
    if (hasSeenHint) { return; }
    const proxyHealthUrl = (cfg.get<string>('proxyHealthUrl', 'http://localhost:8788/proxy-health') ?? '').trim();
    if (await isProxyHealthy(proxyHealthUrl)) { return; }
    context.globalState.update('lineagelens.proxyUpgradeHintShown', true);
    const action = await vscode.window.showInformationMessage('LineageLens Easy Mode: file-level captures are flowing. Start the proxy for full prompt + model lineage (Power Mode).', 'Learn how', 'Dismiss',);
    if (action === 'Learn how') {vscode.env.openExternal(vscode.Uri.parse('https://github.com/karnati-praveen/lineagelens#proxy'));}
  }
  setTimeout(() => { maybeShowUpgradeHint().catch(() => {}); }, 5000);
  context.subscriptions.push(vscode.commands.registerCommand('lineagelens.showModeInfo', () => {checkMode().then(() => {vscode.window.showInformationMessage(modeBar.tooltip as string ?? 'LineageLens mode status');}).catch(() => {});}),);
  void runWelcomeFlow(context);
  context.subscriptions.push(
    vscode.commands.registerCommand('lineagelens.openWelcome', () => {openWelcomePanel(context, store);}),
    vscode.commands.registerCommand('lineagelens.saveEmail', async () => {await promptAndSaveEmail(context, true);}),
    vscode.commands.registerCommand('lineagelens.removeEmail', async () => {await removeEmail(context);}),
    vscode.commands.registerCommand('lineagelensBase.connectToServer', async (opts?: import('./sync/connectWizard').BaseConnectWizardOptions) => {await runBaseConnectWizard(context, undefined, opts);}),
    vscode.commands.registerCommand('lineagelensBase.disconnectServer', async () => {await disconnectBaseServer(context);}),
    vscode.window.registerUriHandler({
      handleUri(uri: vscode.Uri) {
        const path = uri.path.replace(/^\/+/, '');
        if (path === 'connect') {const params = new URLSearchParams(uri.query); const code = params.get('code') || undefined; const server = params.get('server') || undefined; void runBaseConnectWizard(context, undefined, { prefilledCode: code, prefilledServer: server });}
      }
    }),
  );
}
export function deactivate(): void {}
