'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const fc = require('fast-check');

const { redactSecrets, containsSecret, evaluateLocalRisk } = require('../src/utils/lineagelens-cli-redact');
const { buildAgentTraceDocument, parseApplyPatch } = require('../src/hooks/lineagelens-cli-hook-parsers');
const { parseJsonlDocs, parseUnifiedZeroDiff } = require('../src/git/lineagelens-cli-git-notes');
const { formatLineRanges, analyzePrProvenance } = require('../src/commands/lineagelens-cli-pr-review');

test('property: redactSecrets removes generated API key formats so containsSecret is false', () => {
  const tokenArb = fc.oneof(
    fc.stringMatching(/^[A-Za-z0-9]{16,32}$/).map((s) => `sk-${s}`),
    fc.stringMatching(/^[A-Za-z0-9]{14,28}$/).map((s) => `sk-ant-${s}`),
    fc.stringMatching(/^[A-Za-z0-9]{20,30}$/).map((s) => `ghp_${s}`),
    fc.stringMatching(/^[0-9A-Z]{16}$/).map((s) => `AKIA${s}`),
    fc.stringMatching(/^[A-Za-z0-9]{20,30}$/).map((s) => `AIza${s}`),
  );
  fc.assert(
    fc.property(
      fc.string({ maxLength: 40 }),
      tokenArb,
      fc.string({ maxLength: 40 }),
      (prefix, secret, suffix) => {
        const redacted = redactSecrets(`${prefix} ${secret} ${suffix}`);
        assert.ok(redacted.includes('[REDACTED]'));
        assert.equal(containsSecret(redacted), false);
      },
    ),
    { numRuns: 100 },
  );
});

test('property: formatLineRanges always preserves exact line count and strictly increasing ranges', () => {
  fc.assert(
    fc.property(
      fc.uniqueArray(fc.integer({ min: 1, max: 5000 }), { minLength: 1, maxLength: 50 }),
      (nums) => {
        const formatted = formatLineRanges(nums);
        let expandedCount = 0;
        let lastEnd = 0;
        for (const part of formatted.split(', ')) {
          const [aStr, bStr] = part.split('-');
          const a = Number(aStr);
          const b = bStr ? Number(bStr) : a;
          assert.ok(a <= b);
          assert.ok(a > lastEnd);
          lastEnd = b;
          expandedCount += b - a + 1;
        }
        assert.equal(expandedCount, nums.length);
      },
    ),
    { numRuns: 150 },
  );
});

test('property: parseJsonlDocs never throws and roundtrips buildAgentTraceDocument', () => {
  fc.assert(
    fc.property(
      fc.stringMatching(/^[a-zA-Z0-9_./-]{1,40}\.(js|py|ts)$/),
      fc.stringMatching(/^[a-zA-Z0-9_ =()'\n;]{10,120}$/),
      fc.stringMatching(/^[a-zA-Z0-9 -]{3,30}$/),
      (filePath, code, model) => {
        const doc = buildAgentTraceDocument({
          filePath,
          insertedCode: code,
          model,
          toolName: 'claude-code',
          prompt: 'implement helper function',
        });
        const parsed = parseJsonlDocs(JSON.stringify(doc) + '\nnot-json\n');
        assert.equal(parsed.length, 1);
        assert.equal(parsed[0].id, doc.id);
        assert.equal(parsed[0].version, '0.1.0');
        assert.equal(parsed[0].files[0].conversations[0].contributor.model_id, model);
      },
    ),
    { numRuns: 100 },
  );
});

test('property: unreviewed AI lines never exceed total AI lines, and total AI lines never exceed added lines', () => {
  fc.assert(
    fc.property(
      fc.array(fc.stringMatching(/^[a-zA-Z0-9_ =();]{8,40}$/), { minLength: 1, maxLength: 20 }),
      fc.boolean(),
      (lines, reviewed) => {
        const addedLines = new Map(lines.map((l, idx) => [idx + 1, l]));
        const doc = buildAgentTraceDocument({
          filePath: 'src/mod.js',
          insertedCode: lines.join('\n'),
          model: 'gemini-4-hydrogen',
          toolName: 'gemini-cli',
        });
        doc.files[0].conversations[0].ranges[0] = { start_line: 1, end_line: lines.length };
        if (reviewed) doc.metadata['lineagelens.reviewed'] = true;

        const summary = analyzePrProvenance({
          diffFiles: [{ filePath: 'src/mod.js', addedLines }],
          docs: [doc],
        });
        assert.ok(summary.totalAiLines <= summary.totalAddedLines);
        assert.ok(summary.totalUnreviewedAiLines <= summary.totalAiLines);
        if (reviewed) assert.equal(summary.totalUnreviewedAiLines, 0);
      },
    ),
    { numRuns: 100 },
  );
});

test('property: parseUnifiedZeroDiff tracks exact added line numbers', () => {
  fc.assert(
    fc.property(
      fc.integer({ min: 1, max: 200 }),
      fc.array(fc.stringMatching(/^[a-zA-Z0-9_ ]{1,30}$/), { minLength: 1, maxLength: 10 }),
      (startLine, added) => {
        const diff = [
          'diff --git a/src/f.js b/src/f.js',
          '--- a/src/f.js',
          '+++ b/src/f.js',
          `@@ -1,0 +${startLine},${added.length} @@`,
          ...added.map((l) => `+${l}`),
        ].join('\n');
        const files = parseUnifiedZeroDiff(diff);
        assert.equal(files.length, 1);
        assert.equal(files[0].addedLines.size, added.length);
        for (let i = 0; i < added.length; i++) {
          assert.equal(files[0].addedLines.get(startLine + i), added[i]);
        }
      },
    ),
    { numRuns: 100 },
  );
});

test('property: parseApplyPatch extracts every added line per file', () => {
  fc.assert(
    fc.property(
      fc.stringMatching(/^[a-z0-9_./]{3,25}\.py$/),
      fc.array(fc.stringMatching(/^[a-zA-Z0-9_ =()]{1,25}$/), { minLength: 1, maxLength: 8 }),
      (filePath, codeLines) => {
        const patch = [
          '*** Begin Patch',
          `*** Update File: ${filePath}`,
          ...codeLines.map((l) => `+${l}`),
          '*** End Patch',
        ].join('\n');
        const parsed = parseApplyPatch(patch);
        assert.equal(parsed.length, 1);
        assert.equal(parsed[0].filePath, filePath);
        assert.equal(parsed[0].insertedCode, codeLines.join('\n'));
      },
    ),
    { numRuns: 100 },
  );
});

test('evaluateLocalRisk returns deterministic sorted severity order', () => {
  const hits = evaluateLocalRisk('src/auth/login.js', 'eval(x); execSync("y"); SELECT * FROM users;');
  assert.ok(hits.length >= 3);
  assert.equal(hits[0].severity, 'high');
});
