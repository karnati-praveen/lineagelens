import { getNonce, escapeHtml, buildWebviewCsp } from '../webviewUtils';
import { buildDetailPanel } from '../sidebar';
import { CaptureWebviewProvider } from '../webviewSidebar';
import { openWelcomePanel } from '../welcome';

describe('webviewUtils', () => {
  it('getNonce produces cryptographically random nonces even when Math.random is constant', () => {
    const spy = jest.spyOn(Math, 'random').mockReturnValue(0);
    try {
      const seen = new Set<string>();
      for (let i = 0; i < 64; i++) {
        const n = getNonce();
        expect(n).toMatch(/^[A-Za-z0-9_-]{24}$/);
        seen.add(n);
      }
      expect(seen.size).toBe(64);
    } finally {
      spy.mockRestore();
    }
  });

  it('sidebar detail and webviewSidebar do not rely on Math.random for CSP nonces', () => {
    const spy = jest.spyOn(Math, 'random').mockReturnValue(0.5);
    try {
      const p1 = { webview: { cspSource: 'vscode-webview://t', html: '' } } as any;
      const p2 = { webview: { cspSource: 'vscode-webview://t', html: '' } } as any;
      const rec = {
        id: '1', timestamp: '2026-01-01T00:00:00Z', filePath: '/a.ts', fileName: 'a.ts',
        language: 'ts', insertedCode: 'x', linesAdded: 1, workspaceFolder: null, confidence: 0.5, source: 'ai' as const,
      };
      buildDetailPanel(p1, rec);
      buildDetailPanel(p2, rec);
      const n1 = p1.webview.html.match(/nonce-([A-Za-z0-9_-]+)/)?.[1];
      const n2 = p2.webview.html.match(/nonce-([A-Za-z0-9_-]+)/)?.[1];
      expect(n1).toBeTruthy();
      expect(n2).toBeTruthy();
      expect(n1).not.toBe(n2);

      const provider = new CaptureWebviewProvider({} as any, () => {});
      const s1 = (provider as any).html({ cspSource: 'vscode-webview://t' }).match(/nonce-([A-Za-z0-9_-]+)/)?.[1];
      const s2 = (provider as any).html({ cspSource: 'vscode-webview://t' }).match(/nonce-([A-Za-z0-9_-]+)/)?.[1];
      expect(s1).not.toBe(s2);
      expect(typeof openWelcomePanel).toBe('function');
    } finally {
      spy.mockRestore();
    }
  });

  it('escapeHtml escapes &, <, >, " safely', () => {
    expect(escapeHtml(`<script a="1">&</script>`)).toBe('&lt;script a=&quot;1&quot;&gt;&amp;&lt;/script&gt;');
  });

  it('buildWebviewCsp locks default-src none and scopes scripts to nonce', () => {
    const csp = buildWebviewCsp({ cspSource: 'vscode-webview://x' } as any, 'abc');
    expect(csp).toContain("default-src 'none'");
    expect(csp).toContain("script-src 'nonce-abc'");
  });
});
