import { randomBytes } from 'crypto';
import * as vscode from 'vscode';

/** Cryptographically random CSP nonce (144 bits, base64url). */
export function getNonce(): string {
  return randomBytes(18).toString('base64url');
}

/** Escape HTML special characters for safe interpolation into webview markup. */
export function escapeHtml(value: unknown): string {
  return String(value ?? '')
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;');
}

/** Strict webview Content-Security-Policy allowing only nonce-tagged inline scripts. */
export function buildWebviewCsp(webview: vscode.Webview, nonce: string): string {
  return [
    `default-src 'none'`,
    `style-src ${webview.cspSource} 'unsafe-inline'`,
    `script-src 'nonce-${nonce}'`,
  ].join('; ');
}
