'use strict';

/**
 * Parsers for Claude Code, OpenAI Codex CLI, and Gemini CLI hook payloads,
 * producing cursor/agent-trace 0.1.0 documents with redacted prompt context.
 */

const crypto = require('node:crypto');
const fs = require('node:fs');
const path = require('node:path');
const { redactSecrets, evaluateLocalRisk } = require('../utils/lineagelens-cli-redact');

const AGENT_TRACE_VERSION = '0.1.0';
const LINEAGELENS_SCHEMA_VERSION = 'lineagelens-agent-trace/1';
const MAX_STORED_CODE_CHARS = 8192;
const MAX_PROMPT_SUMMARY_CHARS = 300;

/**
 * Compute SHA-256 hex digest of a string (matches backend content_sha256).
 * @param {string} text
 * @returns {string}
 */
function sha256Hex(text) {
  return crypto.createHash('sha256').update(String(text || ''), 'utf8').digest('hex');
}

/**
 * Truncate and redact a prompt string for safe storage in git notes.
 * @param {string|null|undefined} prompt
 * @returns {string|null}
 */
function summarizePrompt(prompt) {
  if (!prompt || typeof prompt !== 'string') return null;
  const cleaned = redactSecrets(prompt).replace(/\s+/g, ' ').trim();
  if (!cleaned) return null;
  return cleaned.length > MAX_PROMPT_SUMMARY_CHARS
    ? cleaned.slice(0, MAX_PROMPT_SUMMARY_CHARS - 1) + '…'
    : cleaned;
}

/**
 * Extract the added/inserted text from an Edit/Write/replace tool input.
 */
function extractCodeFromToolInput(toolInput = {}) {
  if (!toolInput || typeof toolInput !== 'object') return '';
  if (typeof toolInput.new_string === 'string' && toolInput.new_string.length > 0) {
    return toolInput.new_string;
  }
  if (typeof toolInput.newText === 'string' && toolInput.newText.length > 0) {
    return toolInput.newText;
  }
  if (typeof toolInput.content === 'string' && toolInput.content.length > 0) {
    return toolInput.content;
  }
  if (Array.isArray(toolInput.edits)) {
    return toolInput.edits
      .map((e) => (e && (e.new_string || e.newText || e.content)) || '')
      .filter(Boolean)
      .join('\n');
  }
  if (typeof toolInput.patch === 'string' || typeof toolInput.input === 'string') {
    const parsed = parseApplyPatch(toolInput.patch || toolInput.input);
    if (parsed.length > 0) return parsed.map((p) => p.insertedCode).join('\n');
  }
  return '';
}

/**
 * Parse OpenAI Codex `apply_patch` DSL into [{ filePath, insertedCode }].
 * @param {string} patchText
 * @returns {Array<{ filePath: string, insertedCode: string }>}
 */
function parseApplyPatch(patchText) {
  if (!patchText || typeof patchText !== 'string') return [];
  const entries = [];
  let currentFile = null;
  let lines = [];

  const flush = () => {
    if (currentFile && lines.length > 0) {
      entries.push({ filePath: currentFile, insertedCode: lines.join('\n') });
    }
    lines = [];
  };

  for (const raw of patchText.split(/\r?\n/)) {
    // `\s*` then `\S`: disjoint tokens keep this linear on long lines.
    const fileMatch = raw.match(/^\*\*\*\s+(?:Update|Add)\s+File:\s*(\S.*)$/);
    if (fileMatch) {
      flush();
      currentFile = fileMatch[1].trim();
      continue;
    }
    if (/^\*\*\*\s+End Patch/.test(raw)) {
      flush();
      currentFile = null;
      continue;
    }
    if (currentFile && raw.startsWith('+') && !raw.startsWith('+++')) {
      lines.push(raw.slice(1));
    }
  }
  flush();
  return entries;
}

/**
 * Best-effort read of the latest user prompt and assistant model from a
 * Claude Code JSONL transcript file (reads only the tail up to 256 KB).
 * @param {string} transcriptPath
 * @returns {{ prompt: string|null, model: string|null }}
 */
function readClaudeTranscriptMeta(transcriptPath) {
  if (!transcriptPath || typeof transcriptPath !== 'string') return { prompt: null, model: null };
  try {
    if (!fs.existsSync(transcriptPath)) return { prompt: null, model: null };
    const stat = fs.statSync(transcriptPath);
    const maxBytes = 256 * 1024;
    const start = Math.max(0, stat.size - maxBytes);
    const fd = fs.openSync(transcriptPath, 'r');
    let chunk;
    try {
      const len = stat.size - start;
      const buf = Buffer.allocUnsafe(len);
      fs.readSync(fd, buf, 0, len, start);
      chunk = buf.toString('utf8');
    } finally {
      fs.closeSync(fd);
    }

    let prompt = null;
    let model = null;
    const rows = chunk.split(/\r?\n/);
    for (let i = rows.length - 1; i >= 0; i--) {
      const line = rows[i].trim();
      if (!line) continue;
      let obj;
      try {
        obj = JSON.parse(line);
      } catch {
        continue;
      }
      const msg = obj.message || obj;
      if (!model && msg && typeof msg.model === 'string' && msg.model) {
        model = msg.model;
      }
      if (!prompt && (obj.type === 'user' || msg?.role === 'user')) {
        const content = msg?.content;
        if (typeof content === 'string' && content.trim()) {
          prompt = content;
        } else if (Array.isArray(content)) {
          const textPart = content.find((p) => p && p.type === 'text' && typeof p.text === 'string');
          if (textPart) prompt = textPart.text;
        }
      }
      if (prompt && model) break;
    }
    return { prompt, model };
  } catch {
    return { prompt: null, model: null };
  }
}

/**
 * Locate the 1-indexed [startLine, endLine] of `insertedCode` inside a file on disk.
 * Falls back to [1, lineCount] if the file isn't found or lines shifted.
 */
function locateLineRange(filePath, insertedCode, cwd) {
  const codeLines = String(insertedCode || '').split(/\r?\n/);
  const count = Math.max(1, codeLines.length);
  const absPath = path.isAbsolute(filePath) ? filePath : path.resolve(cwd || process.cwd(), filePath);
  try {
    if (!fs.existsSync(absPath)) return { startLine: 1, endLine: count };
    const text = fs.readFileSync(absPath, 'utf8');
    const idx = text.indexOf(insertedCode);
    if (idx !== -1) {
      const before = text.slice(0, idx);
      const startLine = before.split(/\r?\n/).length;
      return { startLine, endLine: startLine + count - 1 };
    }
  } catch {
    // Ignore read failures.
  }
  return { startLine: 1, endLine: count };
}

/**
 * Normalize a file path relative to `repoRoot` (forward slashes) when inside it.
 */
function toRepoRelativePath(filePath, repoRoot) {
  if (!filePath) return '';
  const abs = path.isAbsolute(filePath) ? filePath : path.resolve(repoRoot || process.cwd(), filePath);
  if (repoRoot) {
    const rel = path.relative(repoRoot, abs);
    if (rel && !rel.startsWith('..') && !path.isAbsolute(rel)) {
      return rel.replace(/\\/g, '/');
    }
  }
  return String(filePath).replace(/\\/g, '/');
}

const CLAUDE_EDIT_TOOLS = new Set(['Write', 'Edit', 'MultiEdit', 'NotebookEdit', 'write', 'edit']);
const GEMINI_EDIT_TOOLS = new Set(['write_file', 'replace', 'edit_file', 'create_file', 'WriteFile', 'EditFile']);
const CODEX_EDIT_TOOLS = new Set(['apply_patch', 'write_file', 'edit_file', 'patch_file', 'Write', 'Edit']);

/**
 * Parse a raw hook payload into structured action(s):
 *   { kind: 'prompt', agent, sessionId, prompt, model, cwd }
 *   { kind: 'edits', agent, sessionId, cwd, prompt, model, edits: [{ filePath, insertedCode, operationType }] }
 *   { kind: 'ignore', reason }
 *
 * @param {object} payload - Parsed JSON from stdin or argv
 * @param {string} [agentHint='auto'] - 'auto' | 'claude' | 'codex' | 'gemini'
 */
function parseHookPayload(payload, agentHint = 'auto') {
  if (!payload || typeof payload !== 'object') {
    return { kind: 'ignore', reason: 'empty-payload' };
  }

  const eventName = String(payload.hook_event_name || payload.event || payload.type || '');
  const toolName = String(payload.tool_name || payload.tool || '');
  const sessionId = payload.session_id || payload.sessionId || payload['thread-id'] || payload.thread_id || 'default';
  const cwd = payload.cwd || payload.workspace || process.cwd();

  let agent = agentHint && agentHint !== 'auto' ? agentHint : null;
  if (!agent) {
    if (eventName === 'BeforeAgent' || eventName === 'AfterTool' || GEMINI_EDIT_TOOLS.has(toolName)) {
      agent = 'gemini';
    } else if (
      payload['thread-id'] ||
      payload['turn-id'] ||
      payload['input-messages'] ||
      payload.type === 'agent-turn-complete' ||
      CODEX_EDIT_TOOLS.has(toolName)
    ) {
      agent = 'codex';
    } else {
      agent = 'claude';
    }
  }

  // Prompt capture events (Claude UserPromptSubmit, Gemini BeforeAgent)
  if (eventName === 'UserPromptSubmit' || eventName === 'BeforeAgent') {
    const prompt = typeof payload.prompt === 'string'
      ? payload.prompt
      : (typeof payload.user_prompt === 'string' ? payload.user_prompt : null);
    return {
      kind: 'prompt',
      agent: agent === 'claude' ? 'claude-code' : agent === 'gemini' ? 'gemini-cli' : 'codex',
      sessionId: String(sessionId),
      prompt,
      model: payload.model || null,
      cwd,
    };
  }

  // Codex notify / agent-turn-complete payload
  if (payload.type === 'agent-turn-complete' || Array.isArray(payload.changes)) {
    const inputMsgs = payload['input-messages'] || payload.input_messages || [];
    const prompt = payload.prompt || (Array.isArray(inputMsgs) ? inputMsgs.filter((m) => typeof m === 'string').join(' | ') : null);
    const model = payload.model || null;
    const edits = [];
    if (Array.isArray(payload.changes)) {
      for (const ch of payload.changes) {
        if (!ch || !ch.path) continue;
        const code = ch.insertedCode || ch.diff || ch.content || '';
        if (code) edits.push({ filePath: ch.path, insertedCode: code, operationType: ch.kind || 'edit' });
      }
    }
    if (typeof payload.patch === 'string') {
      for (const p of parseApplyPatch(payload.patch)) {
        edits.push({ filePath: p.filePath, insertedCode: p.insertedCode, operationType: 'patch' });
      }
    }
    if (edits.length === 0) return { kind: 'ignore', reason: 'no-edits-in-turn' };
    return {
      kind: 'edits',
      agent: 'codex',
      sessionId: String(sessionId),
      cwd,
      prompt: prompt || null,
      model,
      edits,
    };
  }

  // Tool edit events (Claude PostToolUse, Gemini AfterTool, Codex PostToolUse)
  const isEditEvent =
    eventName === 'PostToolUse' ||
    eventName === 'AfterTool' ||
    eventName === 'AfterToolUse' ||
    !!toolName;

  if (!isEditEvent) {
    return { kind: 'ignore', reason: `unhandled-event:${eventName}` };
  }

  const allowed =
    CLAUDE_EDIT_TOOLS.has(toolName) ||
    GEMINI_EDIT_TOOLS.has(toolName) ||
    CODEX_EDIT_TOOLS.has(toolName);
  if (!allowed) {
    return { kind: 'ignore', reason: `non-edit-tool:${toolName}` };
  }

  const toolInput = payload.tool_input || payload.input || {};
  const filePath =
    toolInput.file_path ||
    toolInput.filePath ||
    toolInput.path ||
    toolInput.target_file ||
    toolInput.notebook_path ||
    payload.file_path ||
    payload.filePath ||
    '';

  let edits = [];
  if ((toolName === 'apply_patch' || toolName === 'patch_file') && (toolInput.patch || toolInput.input)) {
    edits = parseApplyPatch(toolInput.patch || toolInput.input).map((p) => ({
      filePath: p.filePath,
      insertedCode: p.insertedCode,
      operationType: 'patch',
    }));
  } else if (filePath) {
    const insertedCode = extractCodeFromToolInput(toolInput);
    if (insertedCode) {
      edits.push({
        filePath,
        insertedCode,
        operationType: toolName.toLowerCase().includes('write') || toolName.toLowerCase().includes('create')
          ? 'write'
          : 'edit',
      });
    }
  }

  if (edits.length === 0) {
    return { kind: 'ignore', reason: 'empty-edit' };
  }

  let prompt = payload.prompt || payload.user_prompt || null;
  let model = payload.model || payload.model_id || null;
  if ((!prompt || !model) && payload.transcript_path) {
    const meta = readClaudeTranscriptMeta(payload.transcript_path);
    if (!prompt && meta.prompt) prompt = meta.prompt;
    if (!model && meta.model) model = meta.model;
  }

  const normalizedAgent =
    agent === 'claude' ? 'claude-code' : agent === 'gemini' ? 'gemini-cli' : agent;

  return {
    kind: 'edits',
    agent: normalizedAgent,
    sessionId: String(sessionId),
    cwd,
    prompt,
    model,
    edits,
  };
}

/**
 * Build a cursor/agent-trace 0.1.0 document for a captured edit.
 */
function buildAgentTraceDocument({
  filePath,
  insertedCode,
  model = null,
  toolName = 'claude-code',
  prompt = null,
  sessionId = null,
  operationType = 'edit',
  commitSha = null,
  repoRoot = null,
  cwd = null,
  timestamp = null,
  id = null,
}) {
  const relPath = toRepoRelativePath(filePath, repoRoot);
  const redactedCode = redactSecrets(insertedCode);
  const { startLine, endLine } = locateLineRange(filePath, insertedCode, cwd || repoRoot);
  const preview = redactedCode.slice(0, 120).replace(/\n/g, '↵');
  const storedSnippet =
    redactedCode.length > MAX_STORED_CODE_CHARS
      ? redactedCode.slice(0, MAX_STORED_CODE_CHARS)
      : redactedCode;
  const contentSha = sha256Hex(insertedCode);
  const promptSummary = summarizePrompt(prompt);
  const riskSignals = evaluateLocalRisk(relPath, insertedCode);

  const metadata = {
    'lineagelens.schemaVersion': LINEAGELENS_SCHEMA_VERSION,
    'lineagelens.captureMethod': 'agent-hook',
    'lineagelens.confidence': { score: 0.95, level: 'very_high' },
    'lineagelens.insertedCodePreview': preview,
    'lineagelens.insertedCode': storedSnippet,
    'lineagelens.netAddedLines': Math.max(1, endLine - startLine + 1),
    'lineagelens.reviewed': false,
    'lineagelens.tool': {
      name: toolName,
      operationType,
      ...(sessionId ? { sessionId } : {}),
    },
  };
  if (promptSummary) {
    metadata['lineagelens.promptSummary'] = promptSummary;
    metadata['lineagelens.promptSha256'] = sha256Hex(prompt);
  }
  if (riskSignals.length > 0) {
    metadata['lineagelens.riskSignals'] = riskSignals;
  }

  return {
    version: AGENT_TRACE_VERSION,
    id: id || crypto.randomUUID(),
    timestamp: timestamp || new Date().toISOString(),
    vcs: commitSha ? { type: 'git', revision: commitSha } : null,
    tool: { name: toolName },
    files: [
      {
        path: relPath,
        conversations: [
          {
            url: null,
            contributor: {
              type: 'ai',
              model_id: model || null,
            },
            ranges: [
              {
                start_line: startLine,
                end_line: endLine,
                content_hash: `sha256:${contentSha}`,
              },
            ],
          },
        ],
      },
    ],
    metadata,
  };
}

module.exports = {
  AGENT_TRACE_VERSION,
  LINEAGELENS_SCHEMA_VERSION,
  parseHookPayload,
  parseApplyPatch,
  buildAgentTraceDocument,
  summarizePrompt,
  sha256Hex,
  toRepoRelativePath,
  readClaudeTranscriptMeta,
};
