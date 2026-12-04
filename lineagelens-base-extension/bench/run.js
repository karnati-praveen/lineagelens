const path = require('path');
const fs = require('fs');
const os = require('os');
const Module = require('module');
const esbuild = require('esbuild');

const extRoot = path.resolve(__dirname, '..');
const tmpMock = path.join(os.tmpdir(), `ll-vscode-mock-${process.pid}.cjs`);
const tmpOut = path.join(os.tmpdir(), `ll-bench-bundle-${process.pid}.cjs`);

esbuild.buildSync({
  entryPoints: [path.join(extRoot, '__mocks__', 'vscode.ts')],
  bundle: true,
  platform: 'node',
  format: 'cjs',
  outfile: tmpMock,
});

esbuild.buildSync({
  entryPoints: [path.join(__dirname, 'capture-bench.ts')],
  bundle: true,
  platform: 'node',
  format: 'cjs',
  external: ['vscode'],
  outfile: tmpOut,
});

const origResolve = Module._resolveFilename;
Module._resolveFilename = function (request, parent, isMain, options) {
  if (request === 'vscode') { return tmpMock; }
  return origResolve.call(this, request, parent, isMain, options);
};

process.on('exit', () => {
  try { fs.unlinkSync(tmpMock); } catch {}
  try { fs.unlinkSync(tmpOut); } catch {}
});

const vscodeMock = require('vscode');
if (!vscodeMock.Range) {
  vscodeMock.Range = class {
    constructor(sl, sc, el, ec) {
      this.start = { line: sl, character: sc };
      this.end = { line: el, character: ec };
    }
  };
}

require(tmpOut);
