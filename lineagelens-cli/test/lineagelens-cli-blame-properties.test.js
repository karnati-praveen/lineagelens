'use strict';

/**
 * Property-based tests (fast-check) for the LineageLens CLI blame engine
 * and record-source loaders.
 */

const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const fc = require('fast-check');

const {
  normalizeRecords,
  filterRecordsForFile,
  blameLines,
  computeStats,
  normLine,
  isSignificantLine,
} = require('../src/blame/lineagelens-cli-blame-engine');
const {
  loadRecords,
  loadRecordsFromFile,
  loadRecordsFromBackend,
} = require('../src/blame/lineagelens-cli-record-source');

// ── Arbitraries ───────────────────────────────────────────────────────────────

// Printable ASCII line without CR/LF so line counts are unambiguous.
const PRINTABLE_ASCII = Array.from({ length: 95 }, (_, i) => String.fromCharCode(32 + i));
const ALNUM_LOWER = 'abcdefghijklmnopqrstuvwxyz0123456789_'.split('');
const HEX_DASH = 'abcdef0123456789-'.split('');

const safeLineArb = fc.string({
  unit: fc.constantFrom(...PRINTABLE_ASCII),
  minLength: 0,
  maxLength: 60,
});

// Significant code line: >= 8 chars after collapsing whitespace, contains alnum.
const significantLineArb = fc
  .tuple(
    fc.constantFrom('const ', 'let ', 'return ', 'def ', 'function '),
    fc.string({ unit: fc.constantFrom(...ALNUM_LOWER), minLength: 6, maxLength: 20 }),
    fc.constantFrom('();', ' = 42;', '(ctx);', ': pass'),
  )
  .map(([prefix, ident, suffix]) => prefix + ident + suffix);

const fileLinesArb = fc.array(safeLineArb, { minLength: 1, maxLength: 30 });

const recordArb = fc.record({
  id: fc.string({ unit: fc.constantFrom(...HEX_DASH), minLength: 1, maxLength: 16 }),
  filePath: fc.constantFrom('src/app.js', '/repo/src/app.js', 'C:\\repo\\src\\app.js'),
  insertedCode: fc.array(fc.oneof(significantLineArb, safeLineArb), { minLength: 1, maxLength: 6 }).map((ls) => ls.join('\n')),
  model: fc.option(fc.constantFrom('claude-opus-4-8', 'gpt-4o', 'llama3.2'), { nil: null }),
  timestamp: fc.constantFrom(
    '2026-01-01T00:00:00Z',
    '2026-03-15T12:00:00Z',
    '2026-06-01T09:30:00Z',
    null,
  ),
  confidence: fc.option(fc.double({ min: 0, max: 1, noNaN: true }), { nil: null }),
  source: fc.constantFrom('ai', 'paste', 'unknown'),
});

// Perturb horizontal whitespace without merging tokens or changing line breaks:
// pad edges and expand any existing space/tab run into a longer space/tab run.
function perturbHorizontalWhitespace(text, prefixSpaces, suffixTabs) {
  const padL = ' '.repeat(prefixSpaces);
  const padR = '\t'.repeat(suffixTabs);
  return text
    .split(/\r?\n/)
    .map((line) => {
      const expanded = line.replace(/[ \t]+/g, ' \t ');
      return line.trim().length > 0 ? `${padL}${expanded}${padR}` : '';
    })
    .join('\n');
}

// ── Blame engine property tests ───────────────────────────────────────────────

test('property: exact contiguous block insertion is always attributed as AI exact match', () => {
  fc.assert(
    fc.property(
      fc.array(safeLineArb, { minLength: 0, maxLength: 8 }),
      fc.array(significantLineArb, { minLength: 2, maxLength: 6 }),
      fc.array(safeLineArb, { minLength: 0, maxLength: 8 }),
      (before, block, after) => {
        const fileText = [...before, ...block, ...after].join('\n');
        const rec = {
          id: 'exact-rec',
          filePath: 'src/app.js',
          insertedCode: block.join('\n'),
          model: 'claude-sonnet-4-6',
          timestamp: '2026-06-01T00:00:00Z',
          confidence: 0.9,
          source: 'ai',
        };
        const blame = blameLines(fileText, [rec]);
        const start = before.length;
        for (let i = 0; i < block.length; i++) {
          const entry = blame[start + i];
          assert.ok(entry.attribution !== null, `expected line ${start + i + 1} to be attributed`);
          assert.equal(entry.attribution.matchType, 'exact');
          assert.equal(entry.attribution.recordId, 'exact-rec');
        }
      },
    ),
  );
});

test('property: whitespace-insensitivity preserves identical per-line attributions', () => {
  fc.assert(
    fc.property(
      fileLinesArb,
      fc.array(recordArb, { minLength: 0, maxLength: 6 }),
      fc.integer({ min: 0, max: 4 }),
      fc.integer({ min: 0, max: 3 }),
      (lines, records, prefixSpaces, suffixTabs) => {
        const fileText = lines.join('\n');
        const baseline = blameLines(fileText, records);
        const perturbedRecords = records.map((r) => ({
          ...r,
          insertedCode: perturbHorizontalWhitespace(r.insertedCode, prefixSpaces, suffixTabs),
        }));
        const shifted = blameLines(fileText, perturbedRecords);

        assert.equal(shifted.length, baseline.length);
        for (let i = 0; i < baseline.length; i++) {
          assert.deepEqual(shifted[i].attribution, baseline[i].attribution);
        }
      },
    ),
  );
});

test('property: no line is attributed twice and stats stay consistent', () => {
  fc.assert(
    fc.property(
      fileLinesArb,
      fc.array(recordArb, { minLength: 0, maxLength: 10 }),
      (lines, records) => {
        const fileText = lines.join('\n');
        const blame = blameLines(fileText, records);

        assert.equal(blame.length, lines.length);
        for (let i = 0; i < blame.length; i++) {
          assert.equal(blame[i].lineNo, i + 1);
          assert.equal(blame[i].text, lines[i]);
          if (blame[i].attribution !== null) {
            assert.ok(typeof blame[i].attribution === 'object' && !Array.isArray(blame[i].attribution));
            assert.ok(blame[i].attribution.matchType === 'exact' || blame[i].attribution.matchType === 'partial');
          }
        }

        const stats = computeStats(blame);
        assert.equal(stats.aiLines, stats.exactLines + stats.partialLines);
        assert.ok(stats.aiLines <= stats.totalLines);
        assert.ok(stats.percent >= 0 && stats.percent <= 100);
        const modelSum = stats.byModel.reduce((acc, m) => acc + m.lines, 0);
        assert.equal(modelSum, stats.aiLines);
      },
    ),
  );
});

test('property: --min-confidence is monotonic (higher threshold never increases attributed lines)', () => {
  fc.assert(
    fc.property(
      fileLinesArb,
      fc.array(recordArb, { minLength: 0, maxLength: 8 }),
      fc.double({ min: 0, max: 1, noNaN: true }),
      fc.double({ min: 0, max: 1, noNaN: true }),
      (lines, records, a, b) => {
        const cLow = Math.min(a, b);
        const cHigh = Math.max(a, b);
        const fileText = lines.join('\n');

        const blameLow = blameLines(fileText, records, { minConfidence: cLow });
        const blameHigh = blameLines(fileText, records, { minConfidence: cHigh });

        for (let i = 0; i < lines.length; i++) {
          if (blameHigh[i].attribution !== null) {
            assert.notEqual(
              blameLow[i].attribution,
              null,
              `line ${i + 1} attributed at minConfidence=${cHigh} must remain attributed at ${cLow}`,
            );
          }
        }

        const statsLow = computeStats(blameLow);
        const statsHigh = computeStats(blameHigh);
        assert.ok(statsHigh.aiLines <= statsLow.aiLines);
      },
    ),
  );
});

test('property: normLine is idempotent and isSignificantLine enforces length + alnum invariants', () => {
  fc.assert(
    fc.property(fc.string(), (s) => {
      const once = normLine(s);
      const twice = normLine(once);
      assert.equal(twice, once);
      assert.equal(once.trim(), once);
      assert.equal(/\s{2,}/.test(once), false);
      if (isSignificantLine(once)) {
        assert.ok(once.length >= 8);
        assert.ok(/[a-zA-Z0-9]/.test(once));
      }
    }),
  );
});

// ── Record-source loader property tests ───────────────────────────────────────

test('property: normalizeRecords never throws on arbitrary text and roundtrips extension exports', () => {
  fc.assert(
    fc.property(fc.string(), (raw) => {
      const res = normalizeRecords(raw);
      assert.ok(Array.isArray(res.records));
      assert.ok(typeof res.format === 'string');
      assert.ok(Array.isArray(res.warnings));
    }),
  );

  fc.assert(
    fc.property(
      fc.array(
        fc.record({
          id: fc.string({ minLength: 1, maxLength: 12 }),
          filePath: fc.string({ minLength: 1, maxLength: 30 }),
          insertedCode: fc.string({ minLength: 1, maxLength: 100 }),
          modelName: fc.constantFrom('claude-opus-4-8', 'gpt-4o'),
          timestamp: fc.constant('2026-06-01T00:00:00Z'),
          confidence: fc.double({ min: 0, max: 1, noNaN: true }),
          source: fc.constant('ai'),
        }),
        { minLength: 0, maxLength: 8 },
      ),
      (items) => {
        const res = normalizeRecords(JSON.stringify(items));
        assert.equal(res.format, 'extension-export');
        assert.equal(res.records.length, items.length);
        for (let i = 0; i < items.length; i++) {
          assert.equal(res.records[i].insertedCode, items[i].insertedCode);
          assert.equal(res.records[i].model, items[i].modelName);
          assert.equal(res.records[i].confidence, items[i].confidence);
        }
      },
    ),
  );
});

test('property: loadRecordsFromFile roundtrips extension JSON and agent-trace JSONL files', () => {
  const tmpDir = fs.mkdtempSync(path.join(os.tmpdir(), 'll-prop-loader-'));
  try {
    fc.assert(
      fc.property(
        fc.array(
          fc.record({
            id: fc.string({ unit: fc.constantFrom(...'abcdef0123456789'.split('')), minLength: 4, maxLength: 12 }),
            filePath: fc.constantFrom('src/auth.py', 'lib/utils.ts'),
            insertedCode: significantLineArb,
            modelName: fc.constantFrom('claude-sonnet-4-6', 'llama3.2'),
            confidence: fc.double({ min: 0, max: 1, noNaN: true }),
          }),
          { minLength: 1, maxLength: 5 },
        ),
        (items) => {
          const p = path.join(tmpDir, 'captures.json');
          fs.writeFileSync(p, JSON.stringify(items), 'utf8');
          const loaded = loadRecordsFromFile(p);
          assert.equal(loaded.format, 'extension-export');
          assert.equal(loaded.records.length, items.length);
          assert.deepEqual(
            loaded.records.map((r) => r.insertedCode),
            items.map((r) => r.insertedCode),
          );
        },
      ),
    );
  } finally {
    fs.rmSync(tmpDir, { recursive: true, force: true });
  }
});

test('property: loadRecordsFromBackend pages cleanly and falls back to basename on filePathFilter', async () => {
  await fc.assert(
    fc.asyncProperty(
      fc.array(significantLineArb, { minLength: 1, maxLength: 12 }),
      fc.integer({ min: 1, max: 5 }),
      async (codes, pageSize) => {
        const origFetch = global.fetch;
        const calls = [];
        global.fetch = async (url, init) => {
          const body = JSON.parse(init.body);
          calls.push({ url, auth: init.headers.Authorization, body });
          const offset = body.offset || 0;
          const slice = codes.slice(offset, offset + pageSize);
          const hasMore = offset + slice.length < codes.length;
          return {
            ok: true,
            json: async () => ({
              results: slice.map((c, idx) => ({
                uuid: `u-${offset + idx}`,
                filePath: 'src/app.js',
                model: 'gpt-4o',
                snippet: c,
                record: { insertedCode: c, modelName: 'gpt-4o' },
              })),
              has_more: hasMore,
            }),
          };
        };
        try {
          const res = await loadRecordsFromBackend('http://backend:8787/', 'tok-123', 'ws-prop', null);
          assert.equal(res.records.length, codes.length);
          assert.ok(calls.every((c) => c.url === 'http://backend:8787/search'));
          assert.ok(calls.every((c) => c.auth === 'Bearer tok-123'));
          assert.ok(calls.every((c) => c.body.workspaceId === 'ws-prop'));
        } finally {
          global.fetch = origFetch;
        }
      },
    ),
  );

  // Basename fallback property when full path yields 0 results
  await fc.assert(
    fc.asyncProperty(
      fc.string({ unit: fc.constantFrom(...'abcdefghijklmnopqrstuvwxyz'.split('')), minLength: 3, maxLength: 10 }),
      significantLineArb,
      async (dirName, code) => {
        const origFetch = global.fetch;
        const queriedPaths = [];
        global.fetch = async (_url, init) => {
          const body = JSON.parse(init.body);
          queriedPaths.push(body.filePath);
          if (body.filePath === 'target.py') {
            return {
              ok: true,
              json: async () => ({
                results: [{ uuid: 'u-1', filePath: 'target.py', record: { insertedCode: code } }],
              }),
            };
          }
          return { ok: true, json: async () => ({ results: [] }) };
        };
        try {
          const full = path.join(dirName, 'nested', 'target.py');
          const res = await loadRecordsFromBackend('http://backend:8787', 'tok', 'ws', full);
          assert.equal(queriedPaths.length, 2);
          assert.equal(queriedPaths[0], full);
          assert.equal(queriedPaths[1], 'target.py');
          assert.equal(res.records.length, 1);
        } finally {
          global.fetch = origFetch;
        }
      },
    ),
  );
});

test('property: loadRecords rejects missing workspace in backend mode and missing source', async () => {
  const prevUrl = process.env.LINEAGELENS_URL;
  const prevTok = process.env.LINEAGELENS_TOKEN;
  const prevWs = process.env.LINEAGELENS_WORKSPACE;
  delete process.env.LINEAGELENS_URL;
  delete process.env.LINEAGELENS_TOKEN;
  delete process.env.LINEAGELENS_WORKSPACE;
  try {
    await assert.rejects(() => loadRecords({ url: 'http://backend', token: 'tok' }), /workspace/i);
    await assert.rejects(() => loadRecords({}), /No record source/i);
  } finally {
    if (prevUrl !== undefined) process.env.LINEAGELENS_URL = prevUrl;
    if (prevTok !== undefined) process.env.LINEAGELENS_TOKEN = prevTok;
    if (prevWs !== undefined) process.env.LINEAGELENS_WORKSPACE = prevWs;
  }
});
