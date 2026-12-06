import * as path from 'path';
import * as vscode from 'vscode';
export function sameFile(editor: vscode.TextEditor | undefined, filePath: string | undefined): boolean {
  if (!editor || !filePath || editor.document.uri.scheme !== 'file') { return false; }
  const left = path.resolve(editor.document.uri.fsPath);
  const right = path.resolve(filePath);
  return process.platform === 'win32' ? left.toLowerCase() === right.toLowerCase() : left === right;
}
export function isLiveEditor(editor: vscode.TextEditor | undefined): editor is vscode.TextEditor {return !!editor && !editor.document.isClosed && vscode.window.visibleTextEditors.includes(editor);}
export type InsertTarget =
  | { kind: 'matchedFile'; editor: vscode.TextEditor }
  | { kind: 'active'; editor: vscode.TextEditor }
  | { kind: 'lastActive'; editor: vscode.TextEditor }
  | { kind: 'none' };
export function resolveInsertTarget(
  record: { filePath?: string },
  lastActiveTextEditor: vscode.TextEditor | undefined,
): InsertTarget {
  const matched = vscode.window.visibleTextEditors.find(e => sameFile(e, record.filePath));
  if (matched) { return { kind: 'matchedFile', editor: matched }; }
  if (isLiveEditor(vscode.window.activeTextEditor)) {return { kind: 'active', editor: vscode.window.activeTextEditor };}
  if (isLiveEditor(lastActiveTextEditor)) {return { kind: 'lastActive', editor: lastActiveTextEditor };}
  return { kind: 'none' };
}
export async function insertIntoEditor(editor: vscode.TextEditor, text: string): Promise<boolean> {return editor.edit(editBuilder => {for (const sel of editor.selections) {editBuilder.insert(sel.active, text);}});}
export async function insertAtDocumentEnd(filePath: string, text: string): Promise<boolean> {
  const doc = await vscode.workspace.openTextDocument(vscode.Uri.file(filePath));
  const editor = await vscode.window.showTextDocument(doc, { preview: false, viewColumn: vscode.ViewColumn.One });
  const lastLine = doc.lineAt(Math.max(0, doc.lineCount - 1));
  const prefix = lastLine.text.length > 0 ? (doc.eol === vscode.EndOfLine.CRLF ? '\r\n' : '\n') : '';
  return editor.edit(editBuilder => { editBuilder.insert(lastLine.range.end, prefix + text); });
}
