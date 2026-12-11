'use strict';

/**
 * Property-based tests derived from git bug-fix history in lineagelens-cli
 * and lineagelens-scripts. Each test is named after the commit hash whose
 * regression class it pins.
 */

const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const fc = require('fast-check');

const { lockFilePermissions } = require('../src/utils/lineagelens-cli-fsperm');
const { parseEnv, ensureEnv } = require('../src/utils/lineagelens-cli-env');
const { filterRecordsForFile } = require('../src/blame/lineagelens-cli-blame-engine');
const { recordsByBasename } = require('../src/commands/lineagelens-cli-report');

// Commit 2805678 / 7209ff2 (+ upgrade.js dump lock):
// Secret-bearing files (.dump, .env, config.json) must have lockFilePermissions
// applied without corrupting bytes or throwing, and enforce 0600 on POSIX.
test('commit_2805678_7209ff2_lockFilePermissions_preserves_bytes_and_restricts_mode', () => {
  const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), 'll-perm-prop-'));
  try {
    fc.assert(
      fc.property(fc.uint8Array({ minLength: 0, maxLength: 256 }), (bytes) => {
        const target = path.join(tmpDir, 'artifact.dump');
        const buf = Buffer.from(bytes);
        fs.writeFileSync(target, buf);
        lockFilePermissions(target);

        const readBack = fs.readFileSync(target);
        assert.equal(Buffer.compare(readBack, buf), 0);

        if (process.platform !== 'win32') {
          const mode = fs.statSync(target).mode & 0o777;
          assert.equal(mode, 0o600);
        }
      }),
      { numRuns: 20 },
    );
  } finally {
    fs.rmSync(tmpDir, { recursive: true, force: true });
  }
});

// Commit 7209ff2: ensureEnv must generate an independent FIELD_ENCRYPTION_KEY
// (distinct from JWT_SECRET_KEY) and non-empty secrets while preserving
// existing non-empty values across re-runs.
test('commit_7209ff2_ensureEnv_independent_keys_and_existing_secret_preservation', async () => {
  const safeHex = fc.string({
    unit: fc.constantFrom(...'0123456789abcdef'.split('')),
    minLength: 32,
    maxLength: 64,
  });
  await fc.assert(
    fc.asyncProperty(safeHex, safeHex, async (existingJwt, existingPg) => {
      const tmpHome = fs.mkdtempSync(path.join(os.tmpdir(), 'll-env-prop-'));
      const origHome = os.homedir;
      // Temporarily override USERPROFILE / HOME so os.homedir() points at tmpHome.
      const prevHome = process.env.HOME;
      const prevUserProfile = process.env.USERPROFILE;
      process.env.HOME = tmpHome;
      process.env.USERPROFILE = tmpHome;
      try {
        const plusDir = path.join(tmpHome, '.lineagelens', 'plus');
        fs.mkdirSync(plusDir, { recursive: true });
        const envPath = path.join(plusDir, '.env');
        fs.writeFileSync(
          envPath,
          `POSTGRES_PASSWORD=${existingPg}\nJWT_SECRET_KEY=${existingJwt}\n`,
          'utf8',
        );

        await ensureEnv('plus', { nonInteractive: true });
        const parsed = parseEnv(envPath);

        assert.equal(parsed.POSTGRES_PASSWORD, existingPg);
        assert.equal(parsed.JWT_SECRET_KEY, existingJwt);
        assert.ok(parsed.JWT_REFRESH_SECRET_KEY && parsed.JWT_REFRESH_SECRET_KEY.length >= 64);
        assert.ok(parsed.FIELD_ENCRYPTION_KEY && parsed.FIELD_ENCRYPTION_KEY.length >= 64);
        assert.notEqual(parsed.FIELD_ENCRYPTION_KEY, parsed.JWT_SECRET_KEY);
        assert.ok(parsed.PROXY_INGEST_TOKEN && parsed.PROXY_INGEST_TOKEN.length >= 64);
      } finally {
        if (prevHome === undefined) delete process.env.HOME;
        else process.env.HOME = prevHome;
        if (prevUserProfile === undefined) delete process.env.USERPROFILE;
        else process.env.USERPROFILE = prevUserProfile;
        void origHome;
        fs.rmSync(tmpHome, { recursive: true, force: true });
      }
    }),
    { numRuns: 10 },
  );
});

// Commit fd8195d: cross-platform path normalization in filterRecordsForFile
// and recordsByBasename handles mixed slashes and case differences without
// dropping matching records or leaking empty-path records.
test('commit_fd8195d_cross_platform_path_filtering_property', () => {
  const segArb = fc.string({
    unit: fc.constantFrom(...'abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-'.split('')),
    minLength: 1,
    maxLength: 10,
  });
  const baseArb = fc.tuple(segArb, fc.constantFrom('.py', '.ts', '.js')).map(([n, ext]) => `${n}${ext}`);

  fc.assert(
    fc.property(
      fc.array(segArb, { minLength: 1, maxLength: 3 }),
      fc.array(segArb, { minLength: 1, maxLength: 3 }),
      baseArb,
      fc.boolean(),
      (dirsA, dirsB, base, flipCase) => {
        const recBase = flipCase ? base.toUpperCase() : base.toLowerCase();
        const winPath = ['C:', ...dirsA, recBase].join('\\');
        const posixPath = ['', ...dirsB, base.toLowerCase()].join('/');

        const records = [
          { id: 'match', filePath: winPath, insertedCode: 'const x = 1;' },
          { id: 'other', filePath: `${dirsA.join('/')}/completely_different_name.go`, insertedCode: 'x' },
          { id: 'empty', filePath: '', insertedCode: 'x' },
        ];

        const filtered = filterRecordsForFile(records, posixPath);
        assert.deepEqual(filtered.map((r) => r.id), ['match']);

        const grouped = recordsByBasename(records);
        assert.equal(grouped.has(''), false);
        assert.equal(grouped.get(base.toLowerCase()).length, 1);
      },
    ),
  );
});
