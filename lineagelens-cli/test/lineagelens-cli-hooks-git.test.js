'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const { execFileSync } = require('node:child_process');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');

const { redactSecrets, evaluateLocalRisk } = require('../src/utils/lineagelens-cli-redact');
const {
  parseHookPayload,
  parseApplyPatch,
  buildAgentTraceDocument,
} = require('../src/hooks/lineagelens-cli-hook-parsers');
const {
  DEFAULT_NOTES_REF,
  flushPendingTracesToCommit,
  readNotesForCommit,
  markCommitReviewed,
  parseUnifiedZeroDiff,
} = require('../src/git/lineagelens-cli-git-notes');
const { hookCmd } = require('../src/commands/lineagelens-cli-hook');
const {
  analyzePrProvenance,
  renderPrComment,
  formatLineRanges,
  COMMENT_MARKER,
} = require('../src/commands/lineagelens-cli-pr-review');
const {
  initCmd,
  configureClaudeHooks,
  configureGeminiHooks,
  configureCodexHooks,
} = require('../src/commands/lineagelens-cli-init');
const { loadRecords } = require('../src/blame/lineagelens-cli-record-source');
const { blameLines } = require('../src/blame/lineagelens-cli-blame-engine');

function gitRun(cwd, args) {
  return execFileSync('git', args, { cwd, encoding: 'utf8', stdio: ['pipe', 'pipe', 'pipe'] }).trim();
}

function makeTempRepo() {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'll-hooks-repo-'));
  gitRun(dir, ['init']);
  gitRun(dir, ['config', 'user.email', 'dev@example.com']);
  gitRun(dir, ['config', 'user.name', 'Dev']);
  fs.writeFileSync(path.join(dir, 'README.md'), '# demo\n', 'utf8');
  gitRun(dir, ['add', 'README.md']);
  gitRun(dir, ['commit', '-m', 'init']);
  return dir;
}

test('redactSecrets strips API keys, tokens, and private keys', () => {
  const raw = 'use sk-ant-api03-secretvalue12345 and ghp_abcdefghijklmnopqrstuv123456 with Bearer eyJhbGciOiJIUzI1NiJ9.abcdef123456.xyz789012345';
  const clean = redactSecrets(raw);
  assert.ok(!clean.includes('sk-ant-'));
  assert.ok(!clean.includes('ghp_'));
  assert.ok(!clean.includes('eyJhbGci'));
  assert.ok(clean.includes('[REDACTED]'));
});

test('evaluateLocalRisk flags auth, sql, shell, and secrets', () => {
  const hits = evaluateLocalRisk('src/auth/login.js', 'const res = eval(userInput); execSync("id");');
  const ids = hits.map((h) => h.id);
  assert.ok(ids.includes('auth'));
  assert.ok(ids.includes('eval'));
  assert.ok(ids.includes('shell'));
});

test('parseApplyPatch extracts updated and added files from Codex apply_patch DSL', () => {
  const patch = [
    '*** Begin Patch',
    '*** Update File: src/app.py',
    '@@ -1,2 +1,4 @@',
    ' import os',
    '+def greet(name):',
    '+    return f"hi {name}"',
    '*** Add File: src/new.py',
    '+print("hello")',
    '*** End Patch',
  ].join('\n');
  const parsed = parseApplyPatch(patch);
  assert.equal(parsed.length, 2);
  assert.equal(parsed[0].filePath, 'src/app.py');
  assert.ok(parsed[0].insertedCode.includes('def greet(name):'));
  assert.equal(parsed[1].filePath, 'src/new.py');
  assert.equal(parsed[1].insertedCode, 'print("hello")');
});

test('parseHookPayload supports Claude Code, Gemini CLI, and Codex CLI formats', () => {
  const claudePrompt = parseHookPayload({
    hook_event_name: 'UserPromptSubmit',
    session_id: 's1',
    prompt: 'add login rate limit',
  }, 'claude');
  assert.equal(claudePrompt.kind, 'prompt');
  assert.equal(claudePrompt.agent, 'claude-code');
  assert.equal(claudePrompt.prompt, 'add login rate limit');

  const claudeEdit = parseHookPayload({
    hook_event_name: 'PostToolUse',
    session_id: 's1',
    tool_name: 'Edit',
    tool_input: { file_path: 'src/auth.py', new_string: 'def limit():\n    return True' },
  }, 'claude');
  assert.equal(claudeEdit.kind, 'edits');
  assert.equal(claudeEdit.edits[0].filePath, 'src/auth.py');

  const geminiEdit = parseHookPayload({
    hook_event_name: 'AfterTool',
    session_id: 'g1',
    tool_name: 'replace',
    model: 'gemini-2.5-pro',
    tool_input: { file_path: 'src/pay.ts', new_string: 'export const ok = true;' },
  }, 'auto');
  assert.equal(geminiEdit.kind, 'edits');
  assert.equal(geminiEdit.agent, 'gemini-cli');
  assert.equal(geminiEdit.model, 'gemini-2.5-pro');

  const codexTurn = parseHookPayload({
    type: 'agent-turn-complete',
    'thread-id': 't-1',
    model: 'gpt-5-codex',
    'input-messages': ['refactor db helper'],
    changes: [{ path: 'src/db.js', kind: 'update', diff: 'const db = connect();' }],
  }, 'auto');
  assert.equal(codexTurn.kind, 'edits');
  assert.equal(codexTurn.agent, 'codex');
  assert.equal(codexTurn.prompt, 'refactor db helper');
});

test('end-to-end: hook captures prompt+model, post-commit attaches git note, blame + pr-review read it', async () => {
  const repo = makeTempRepo();
  try {
    const baseSha = gitRun(repo, ['rev-parse', 'HEAD']);
    const authFile = path.join(repo, 'src', 'auth.js');
    fs.mkdirSync(path.dirname(authFile), { recursive: true });
    const aiCode = [
      'function verifyJwt(token) {',
      '  if (!token) throw new Error("missing");',
      '  return token.startsWith("Bearer ");',
      '}',
    ].join('\n');
    fs.writeFileSync(authFile, '// header\n' + aiCode + '\n', 'utf8');

    // 1. UserPromptSubmit caches prompt
    await hookCmd({
      agent: 'claude',
      payload: JSON.stringify({
        hook_event_name: 'UserPromptSubmit',
        session_id: 'sess-e2e',
        cwd: repo,
        prompt: 'add verifyJwt helper for auth middleware',
      }),
    });

    // 2. PostToolUse records pending trace
    await hookCmd({
      agent: 'claude',
      payload: JSON.stringify({
        hook_event_name: 'PostToolUse',
        session_id: 'sess-e2e',
        cwd: repo,
        model: 'claude-opus-4-5',
        tool_name: 'Write',
        tool_input: {
          file_path: authFile,
          content: '// header\n' + aiCode + '\n',
        },
      }),
    });

    // 3. Commit and flush pending traces to git notes
    gitRun(repo, ['add', 'src/auth.js']);
    gitRun(repo, ['commit', '-m', 'add auth helper']);
    const headSha = gitRun(repo, ['rev-parse', 'HEAD']);

    const flush = flushPendingTracesToCommit(repo, path.join(repo, '.git'), headSha, DEFAULT_NOTES_REF);
    assert.equal(flush.attachedCount, 1);
    assert.equal(flush.remainingCount, 0);

    const notes = readNotesForCommit(repo, headSha, DEFAULT_NOTES_REF);
    assert.equal(notes.length, 1);
    assert.equal(notes[0].vcs.revision, headSha);
    assert.equal(notes[0].metadata['lineagelens.promptSummary'], 'add verifyJwt helper for auth middleware');
    assert.equal(notes[0].files[0].conversations[0].contributor.model_id, 'claude-opus-4-5');

    // 4. Zero-config `loadRecords` + `blameLines` works with no --input or --url
    const loaded = await loadRecords({}, authFile);
    assert.equal(loaded.format, 'git-notes');
    const blamed = blameLines(fs.readFileSync(authFile, 'utf8'), loaded.records);
    assert.equal(blamed.filter((l) => l.attribution).length, 5);

    // 5. PR review detects unreviewed AI lines + high-risk auth warning
    const diffRaw = gitRun(repo, ['diff', '--unified=0', `${baseSha}..${headSha}`]);
    const diffFiles = parseUnifiedZeroDiff(diffRaw);
    const analysis = analyzePrProvenance({ diffFiles, docs: notes });
    assert.equal(analysis.totalAiLines, 5);
    assert.equal(analysis.totalUnreviewedAiLines, 5);
    assert.ok(analysis.totalHighRiskUnreviewed > 0);
    const md = renderPrComment(analysis);
    assert.ok(md.includes(COMMENT_MARKER));
    assert.ok(md.includes('5 of 5'));
    assert.ok(md.includes('claude-opus-4-5'));
    assert.ok(md.includes('add verifyJwt helper for auth middleware'));
    // Reviewer gets a concrete question for the auth risk and instructions to clear it.
    assert.match(md, /### Reviewer checklist[\s\S]*- \[ \] \*\*`src\/auth\.js`\*\*.*skip the check/);
    assert.ok(md.includes('lineagelens mark-reviewed <commit>'));
    // With repo + head SHA, line ranges become links to the exact lines.
    const linked = renderPrComment(analysis, { repo: 'acme/app', headSha });
    assert.ok(linked.includes(`](https://github.com/acme/app/blob/${headSha}/src/auth.js#L1-L5)`));

    // 6. Marking commit reviewed clears unreviewed lines
    const updated = markCommitReviewed(repo, headSha, 'alice');
    assert.equal(updated, 1);
    const notesAfter = readNotesForCommit(repo, headSha, DEFAULT_NOTES_REF);
    const analysisReviewed = analyzePrProvenance({ diffFiles, docs: notesAfter });
    assert.equal(analysisReviewed.totalUnreviewedAiLines, 0);
  } finally {
    fs.rmSync(repo, { recursive: true, force: true });
  }
});

test('initCmd configures agents, preserves existing settings/hooks, and is idempotent', async () => {
  const repo = makeTempRepo();
  try {
    // Pre-seed existing Claude settings and existing post-commit hook
    const claudeDir = path.join(repo, '.claude');
    fs.mkdirSync(claudeDir, { recursive: true });
    fs.writeFileSync(
      path.join(claudeDir, 'settings.json'),
      JSON.stringify({ permissions: { allow: ['Read'] }, hooks: { PreToolUse: [{ matcher: 'Bash', hooks: [] }] } }),
      'utf8',
    );
    const postCommit = path.join(repo, '.git', 'hooks', 'post-commit');
    fs.mkdirSync(path.dirname(postCommit), { recursive: true });
    fs.writeFileSync(postCommit, '#!/bin/sh\necho existing-hook\n', 'utf8');

    const res1 = await initCmd({ cwd: repo, homeDir: repo, agents: 'claude,codex,gemini' });
    assert.equal(res1.agents.length, 3);
    assert.ok(res1.agents.every((a) => a.changed === true));
    assert.equal(res1.git.hookChanged, true);
    assert.equal(res1.workflow.changed, true);

    const claudeJson = JSON.parse(fs.readFileSync(path.join(claudeDir, 'settings.json'), 'utf8'));
    assert.deepEqual(claudeJson.permissions.allow, ['Read']);
    assert.equal(claudeJson.hooks.PreToolUse.length, 1);
    assert.equal(claudeJson.hooks.UserPromptSubmit.length, 1);
    assert.equal(claudeJson.hooks.PostToolUse.length, 1);

    const hookScript = fs.readFileSync(postCommit, 'utf8');
    assert.ok(hookScript.includes('echo existing-hook'));
    assert.match(hookScript, /lineagelens(?:-cli)?(?:@[\w.-]+|\.js"?)? hook --post-commit \|\| true/);
    // Must never depend on an unpublished npm package being fetchable.
    assert.doesNotMatch(hookScript, /npx --yes lineagelens-cli hook/);

    const prePush = fs.readFileSync(path.join(repo, '.git', 'hooks', 'pre-push'), 'utf8');
    assert.match(prePush, /git push -q --no-verify "\$1" refs\/notes\/agent-trace/);
    assert.match(prePush, /merge -q -s cat_sort_uniq/);
    assert.equal(
      execFileSync('git', ['config', '--get', 'notes.rewriteRef'], { cwd: repo, encoding: 'utf8' }).trim(),
      'refs/notes/agent-trace',
    );

    assert.ok(fs.existsSync(path.join(repo, '.codex', 'hooks.json')));
    assert.ok(fs.existsSync(path.join(repo, '.gemini', 'settings.json')));
    assert.ok(fs.existsSync(path.join(repo, '.github', 'workflows', 'lineagelens-pr-review.yml')));

    // Running init a second time must be a no-op (no duplicate entries)
    const res2 = await initCmd({ cwd: repo, homeDir: repo, agents: 'claude,codex,gemini' });
    assert.ok(res2.agents.every((a) => a.changed === false));
    assert.equal(res2.git.hookChanged, false);
    assert.equal(res2.git.prePushChanged, false);
    assert.equal(res2.git.rewriteChanged, false);
    assert.equal(res2.workflow.changed, false);
    const claudeAgain = JSON.parse(fs.readFileSync(path.join(claudeDir, 'settings.json'), 'utf8'));
    assert.equal(claudeAgain.hooks.PostToolUse.length, 1);
  } finally {
    fs.rmSync(repo, { recursive: true, force: true });
  }
});

test('formatLineRanges compacts contiguous line numbers cleanly', () => {
  assert.equal(formatLineRanges([1, 2, 3, 7, 9, 10]), '1-3, 7, 9-10');
  assert.equal(formatLineRanges([]), '—');
});

test('configureClaudeHooks / Gemini / Codex work outside a git repo', () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'll-cfg-'));
  try {
    assert.equal(configureClaudeHooks(dir).changed, true);
    assert.equal(configureGeminiHooks(dir).changed, true);
    assert.equal(configureCodexHooks(dir).changed, true);
    assert.equal(configureClaudeHooks(dir).changed, false);
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

test('readNotesDocs merges local and teammate (tracking-ref) notes; a review mark wins', () => {
  const { readNotesDocs, REMOTE_NOTES_REF } = require('../src/git/lineagelens-cli-git-notes');
  const repo = makeTempRepo();
  try {
    const sha = gitRun(repo, ['rev-parse', 'HEAD']);
    const mine = { id: 'trace-a', metadata: {} };
    const theirsSame = { id: 'trace-a', metadata: { 'lineagelens.reviewed': true } };
    const theirsOther = { id: 'trace-b', metadata: {} };
    const addNote = (ref, docs) => execFileSync(
      'git', ['notes', `--ref=${ref}`, 'add', '-f', '-F', '-', sha],
      { cwd: repo, input: docs.map((d) => JSON.stringify(d)).join('\n') + '\n' },
    );
    addNote(DEFAULT_NOTES_REF, [mine]);
    addNote(REMOTE_NOTES_REF, [theirsSame, theirsOther]);

    const docs = readNotesDocs(repo);
    const byId = Object.fromEntries(docs.map((d) => [d.id, d]));
    assert.deepEqual(Object.keys(byId).sort(), ['trace-a', 'trace-b']);
    assert.equal(byId['trace-a'].metadata['lineagelens.reviewed'], true);

    // A range query sees the same merged view.
    assert.equal(readNotesDocs(repo, { rangeSpec: 'HEAD' }).length, 2);
  } finally {
    fs.rmSync(repo, { recursive: true, force: true });
  }
});

test('resolveHookCommand never pins hooks to an npx cache and the marker recognises every form', () => {
  const { resolveHookCommand } = require('../src/commands/lineagelens-cli-init');
  const marker = /lineagelens(?:-cli)?(?:@[\w.-]+|\.js"?)?\s+hook\b/;

  assert.equal(resolveHookCommand('hook --post-commit', { hasGlobalBin: true }), 'lineagelens hook --post-commit');

  const local = resolveHookCommand('hook --post-commit', { hasGlobalBin: false });
  assert.match(local, /^node ".*\/bin\/lineagelens-cli\.js" hook --post-commit$/);
  assert.ok(!local.includes('\\'), 'paths must use forward slashes');

  const cached = resolveHookCommand('hook --agent claude', {
    hasGlobalBin: false,
    binPath: path.join(os.tmpdir(), '_npx', 'abc', 'node_modules', 'lineagelens-cli', 'bin', 'lineagelens-cli.js'),
  });
  assert.match(cached, /^npx --yes lineagelens-cli@\d+\.\d+\.\d+ hook --agent claude$/);

  for (const cmd of ['lineagelens hook --x', local, cached, 'npx --yes lineagelens-cli hook --x']) {
    assert.match(cmd, marker);
  }
});

test('post-commit and pre-push hooks run end to end: notes attach, push to the remote, survive amend', async () => {
  const { configureGitIntegration } = require('../src/commands/lineagelens-cli-init');
  const repo = makeTempRepo();
  const remote = fs.mkdtempSync(path.join(os.tmpdir(), 'll-remote-'));
  try {
    gitRun(remote, ['init', '--bare']);
    gitRun(repo, ['remote', 'add', 'origin', remote]);
    const res = configureGitIntegration(repo, path.join(repo, '.git'));
    assert.equal(res.prePushChanged, true);
    assert.equal(res.rewriteChanged, true);
    assert.equal(res.refspecChanged, true);

    fs.mkdirSync(path.join(repo, 'src'), { recursive: true });
    const code = 'def login(user, pw):\n    return check_password(user, pw)\n';
    fs.writeFileSync(path.join(repo, 'src', 'auth.py'), code, 'utf8');
    await hookCmd({
      file: path.join(repo, 'src', 'auth.py'), code, model: 'claude-test', prompt: 'add login', agent: 'claude',
    });
    gitRun(repo, ['add', '.']);
    gitRun(repo, ['commit', '-m', 'add login']);
    const sha = gitRun(repo, ['rev-parse', 'HEAD']);
    assert.equal(readNotesForCommit(repo, sha).length, 1, 'post-commit hook attached the note');

    gitRun(repo, ['commit', '--amend', '-m', 'add login (amended)']);
    const amended = gitRun(repo, ['rev-parse', 'HEAD']);
    assert.notEqual(amended, sha);
    assert.equal(readNotesForCommit(repo, amended).length, 1, 'notes.rewriteRef carried the note across amend');

    const branch = gitRun(repo, ['rev-parse', '--abbrev-ref', 'HEAD']);
    gitRun(repo, ['push', 'origin', branch]);
    const remoteNotes = gitRun(remote, ['notes', '--ref=agent-trace', 'list']);
    assert.ok(remoteNotes.includes(amended), 'pre-push hook pushed refs/notes/agent-trace');
  } finally {
    fs.rmSync(repo, { recursive: true, force: true });
    fs.rmSync(remote, { recursive: true, force: true });
  }
});

test("mark-reviewed works on a teammate's commit whose notes were only fetched, and shareNotes pushes it", () => {
  const { REMOTE_NOTES_REF, shareNotes, readNotesDocs } = require('../src/git/lineagelens-cli-git-notes');
  const repo = makeTempRepo();
  const remote = fs.mkdtempSync(path.join(os.tmpdir(), 'll-remote-'));
  try {
    gitRun(remote, ['init', '--bare']);
    gitRun(repo, ['remote', 'add', 'origin', remote]);
    const sha = gitRun(repo, ['rev-parse', 'HEAD']);
    // Teammate's note exists only in the fetched tracking ref.
    execFileSync('git', ['notes', `--ref=${REMOTE_NOTES_REF}`, 'add', '-f', '-F', '-', sha], {
      cwd: repo, input: JSON.stringify({ id: 'teammate-trace', metadata: {} }) + '\n',
    });

    assert.equal(markCommitReviewed(repo, sha, 'alice'), 1);
    const [doc] = readNotesDocs(repo);
    assert.equal(doc.metadata['lineagelens.reviewed'], true);
    assert.equal(doc.metadata['lineagelens.reviewedBy'], 'alice');

    assert.deepEqual(shareNotes(repo, 'origin'), { pushed: true });
    const pushed = gitRun(remote, ['notes', '--ref=agent-trace', 'show', sha]);
    assert.match(pushed, /"lineagelens.reviewed":true/);
  } finally {
    fs.rmSync(repo, { recursive: true, force: true });
    fs.rmSync(remote, { recursive: true, force: true });
  }
});
