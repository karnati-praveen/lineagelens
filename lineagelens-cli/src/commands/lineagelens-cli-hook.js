'use strict';

/**
 * `lineagelens hook` — capture AI code edits directly from agent hooks
 * (Claude Code, Codex CLI, Gemini CLI) into local git notes (refs/notes/agent-trace)
 * with zero proxy, zero Docker, and zero account required.
 */

const fs = require('node:fs');
const {
  parseHookPayload,
  buildAgentTraceDocument,
} = require('../hooks/lineagelens-cli-hook-parsers');
const {
  findGitContext,
  saveSessionMeta,
  loadSessionMeta,
  appendPendingTrace,
  attachTracesToCommit,
  flushPendingTracesToCommit,
  DEFAULT_NOTES_REF,
} = require('../git/lineagelens-cli-git-notes');
const { isJsonMode, out, err } = require('../utils/lineagelens-cli-output');

/**
 * Read stdin synchronously when piped (returns '' for an interactive TTY).
 */
function readStdinSync() {
  if (process.stdin.isTTY) return '';
  try {
    return fs.readFileSync(0, 'utf8');
  } catch {
    return '';
  }
}

/**
 * Best-effort optional sync to a LineageLens backend when configured.
 * Never throws or blocks the hook for more than 1.5s.
 */
async function maybeForwardToBackend(doc, opts = {}) {
  const backendUrl = opts.url || process.env.LINEAGELENS_URL || '';
  const token = opts.token || process.env.LINEAGELENS_INGEST_TOKEN || process.env.LINEAGELENS_TOKEN || '';
  if (!backendUrl || !token) return false;

  const fileEntry = doc.files?.[0];
  const conv = fileEntry?.conversations?.[0];
  const range = conv?.ranges?.[0];
  const meta = doc.metadata || {};

  const body = {
    uuid: doc.id,
    timestampIso: doc.timestamp,
    filePath: fileEntry?.path || '',
    insertedCode: meta['lineagelens.insertedCode'] || '',
    modelName: conv?.contributor?.model_id || null,
    cursorLine: range ? Math.max(0, range.start_line - 1) : 0,
    workspaceId: opts.workspace || process.env.LINEAGELENS_WORKSPACE || 'default',
    provenancePayload: { agentTrace: doc },
  };

  try {
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), 1500);
    await fetch(backendUrl.replace(/\/$/, '') + '/ingest', {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        'Authorization': `Bearer ${token}`,
      },
      body: JSON.stringify(body),
      signal: controller.signal,
    });
    clearTimeout(timer);
    return true;
  } catch {
    return false;
  }
}

/**
 * Execute `lineagelens hook`.
 * Accepts either:
 *   - `--post-commit` (flush pending traces onto HEAD / `--commit <sha>`)
 *   - `--file <path>` (manual/scripted capture)
 *   - JSON payload on stdin (or `--payload <json>`) from Claude Code / Codex / Gemini CLI
 */
async function hookCmd(opts = {}, extraArg = undefined) {
  const ref = opts.notesRef || DEFAULT_NOTES_REF;

  if (opts.postCommit) {
    const ctx = findGitContext(opts.cwd || process.cwd());
    if (!ctx) {
      if (isJsonMode()) out({ ok: true, skipped: 'not-a-git-repo' });
      return;
    }
    const res = flushPendingTracesToCommit(ctx.repoRoot, ctx.gitDir, opts.commit || 'HEAD', ref);
    if (isJsonMode()) out({ ok: true, mode: 'post-commit', ...res });
    return;
  }

  // Manual scripted capture (--file + --code / --prompt / --model)
  if (opts.file) {
    const ctx = findGitContext(opts.file) || findGitContext(process.cwd());
    const code = opts.code || (fs.existsSync(opts.file) ? fs.readFileSync(opts.file, 'utf8') : '');
    if (!code) {
      if (isJsonMode()) out({ ok: true, skipped: 'empty-code' });
      return;
    }
    const doc = buildAgentTraceDocument({
      filePath: opts.file,
      insertedCode: code,
      model: opts.model || null,
      toolName: opts.agent && opts.agent !== 'auto' ? opts.agent : 'manual-hook',
      prompt: opts.prompt || null,
      commitSha: opts.commit || null,
      repoRoot: ctx?.repoRoot || null,
      cwd: ctx?.repoRoot || process.cwd(),
    });
    if (ctx) {
      if (opts.commit) {
        attachTracesToCommit(ctx.repoRoot, opts.commit, [doc], ref);
      } else {
        appendPendingTrace(ctx.gitDir, doc);
      }
    }
    await maybeForwardToBackend(doc, opts);
    if (isJsonMode()) out({ ok: true, recorded: 1, ids: [doc.id], commit: opts.commit || null });
    return;
  }

  const rawText = opts.payload || extraArg || readStdinSync();
  if (!rawText || !String(rawText).trim()) {
    if (isJsonMode()) out({ ok: true, skipped: 'empty-stdin' });
    return;
  }

  let payload;
  try {
    payload = JSON.parse(String(rawText).trim());
  } catch (e) {
    if (opts.strict) {
      err(`Invalid hook JSON payload: ${e.message}`);
      process.exit(1);
    }
    if (isJsonMode()) out({ ok: true, skipped: 'invalid-json' });
    return;
  }

  const parsed = parseHookPayload(payload, opts.agent || 'auto');
  if (parsed.kind === 'ignore') {
    if (isJsonMode()) out({ ok: true, skipped: parsed.reason });
    return;
  }

  const ctx = findGitContext(parsed.cwd || process.cwd());

  if (parsed.kind === 'prompt') {
    if (ctx) {
      saveSessionMeta(ctx.gitDir, parsed.sessionId, {
        prompt: parsed.prompt,
        model: parsed.model,
        agent: parsed.agent,
      });
    }
    if (isJsonMode()) out({ ok: true, cachedPrompt: true, sessionId: parsed.sessionId });
    return;
  }

  // kind === 'edits'
  const session = ctx ? loadSessionMeta(ctx.gitDir, parsed.sessionId) : null;
  const effectivePrompt = parsed.prompt || session?.prompt || null;
  const effectiveModel = parsed.model || session?.model || null;

  const docs = [];
  for (const edit of parsed.edits) {
    const doc = buildAgentTraceDocument({
      filePath: edit.filePath,
      insertedCode: edit.insertedCode,
      model: effectiveModel,
      toolName: parsed.agent,
      prompt: effectivePrompt,
      sessionId: parsed.sessionId,
      operationType: edit.operationType,
      commitSha: opts.commit || null,
      repoRoot: ctx?.repoRoot || null,
      cwd: parsed.cwd || ctx?.repoRoot || process.cwd(),
    });
    docs.push(doc);

    if (ctx) {
      if (opts.commit) {
        attachTracesToCommit(ctx.repoRoot, opts.commit, [doc], ref);
      } else {
        appendPendingTrace(ctx.gitDir, doc);
      }
    }
    await maybeForwardToBackend(doc, opts);
  }

  if (isJsonMode()) {
    out({
      ok: true,
      agent: parsed.agent,
      recorded: docs.length,
      ids: docs.map((d) => d.id),
    });
  }
}

module.exports = { hookCmd };
