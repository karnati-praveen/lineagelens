'use strict';

/**
 * Git Notes provenance storage (refs/notes/agent-trace) + pending edit buffer.
 *
 * Uses execFileSync('git', ...) with argument arrays so file paths and user
 * data never pass through a shell.
 */

const { execFileSync } = require('node:child_process');
const fs = require('node:fs');
const path = require('node:path');

const DEFAULT_NOTES_REF = 'refs/notes/agent-trace';
// Teammates' notes fetched from origin land here (see `lineagelens init`), so a
// fetch never overwrites unpushed local notes. Readers merge both refs.
const REMOTE_NOTES_REF = 'refs/notes/remotes/origin/agent-trace';
const MAX_PENDING_AGE_MS = 7 * 24 * 60 * 60 * 1000;
const MAX_SESSION_AGE_MS = 24 * 60 * 60 * 1000;

function git(cwd, args, input = undefined) {
  return execFileSync('git', args, {
    cwd,
    input,
    encoding: 'utf8',
    stdio: ['pipe', 'pipe', 'pipe'],
    maxBuffer: 16 * 1024 * 1024,
  });
}

function tryGit(cwd, args, input = undefined) {
  try {
    return git(cwd, args, input);
  } catch {
    return null;
  }
}

/**
 * Resolve repoRoot and gitDir (works for both standard repos and worktrees).
 * @param {string} [cwd=process.cwd()]
 * @returns {{ repoRoot: string, gitDir: string } | null}
 */
function findGitContext(cwd = process.cwd()) {
  const start = fs.existsSync(cwd) && fs.statSync(cwd).isFile() ? path.dirname(cwd) : cwd;
  const top = tryGit(start, ['rev-parse', '--show-toplevel']);
  if (!top) return null;
  const repoRoot = top.trim();
  const rawGitDir = tryGit(repoRoot, ['rev-parse', '--git-dir']);
  if (!rawGitDir) return null;
  const gitDir = path.resolve(repoRoot, rawGitDir.trim());
  return { repoRoot, gitDir };
}

function ensureStoreDir(gitDir) {
  const dir = path.join(gitDir, 'lineagelens');
  fs.mkdirSync(dir, { recursive: true });
  return dir;
}

function safeSessionFilename(sessionId) {
  return String(sessionId || 'default').replace(/[^a-zA-Z0-9._-]/g, '_').slice(0, 80) + '.json';
}

function saveSessionMeta(gitDir, sessionId, meta) {
  if (!gitDir || !sessionId) return;
  const dir = path.join(ensureStoreDir(gitDir), 'sessions');
  fs.mkdirSync(dir, { recursive: true });
  const file = path.join(dir, safeSessionFilename(sessionId));
  const prev = loadSessionMeta(gitDir, sessionId) || {};
  const next = {
    ...prev,
    ...(meta.prompt ? { prompt: meta.prompt } : {}),
    ...(meta.model ? { model: meta.model } : {}),
    ...(meta.agent ? { agent: meta.agent } : {}),
    updatedAt: Date.now(),
  };
  fs.writeFileSync(file, JSON.stringify(next), 'utf8');
}

function loadSessionMeta(gitDir, sessionId) {
  if (!gitDir || !sessionId) return null;
  const file = path.join(gitDir, 'lineagelens', 'sessions', safeSessionFilename(sessionId));
  try {
    if (!fs.existsSync(file)) return null;
    const data = JSON.parse(fs.readFileSync(file, 'utf8'));
    if (data.updatedAt && Date.now() - data.updatedAt > MAX_SESSION_AGE_MS) {
      return null;
    }
    return data;
  } catch {
    return null;
  }
}

function appendPendingTrace(gitDir, doc) {
  const file = path.join(ensureStoreDir(gitDir), 'pending.jsonl');
  fs.appendFileSync(file, JSON.stringify(doc) + '\n', 'utf8');
}

function readPendingTraces(gitDir) {
  const file = path.join(gitDir, 'lineagelens', 'pending.jsonl');
  if (!fs.existsSync(file)) return [];
  const raw = fs.readFileSync(file, 'utf8');
  const docs = [];
  for (const line of raw.split(/\r?\n/)) {
    const trimmed = line.trim();
    if (!trimmed) continue;
    try {
      docs.push(JSON.parse(trimmed));
    } catch {
      // Skip malformed line.
    }
  }
  return docs;
}

function writePendingTraces(gitDir, docs) {
  const dir = ensureStoreDir(gitDir);
  const file = path.join(dir, 'pending.jsonl');
  if (docs.length === 0) {
    if (fs.existsSync(file)) fs.rmSync(file, { force: true });
    return;
  }
  fs.writeFileSync(file, docs.map((d) => JSON.stringify(d)).join('\n') + '\n', 'utf8');
}

/**
 * Parse AgentTraceDocument JSONL text into an array of objects.
 */
function parseJsonlDocs(text) {
  if (!text) return [];
  const docs = [];
  for (const line of String(text).split(/\r?\n/)) {
    const t = line.trim();
    if (!t) continue;
    try {
      const obj = JSON.parse(t);
      if (obj && typeof obj === 'object') docs.push(obj);
    } catch {
      // Skip non-JSON lines.
    }
  }
  return docs;
}

/**
 * Read Agent Trace notes attached to a specific commit SHA.
 */
function readNotesForCommit(repoRoot, commitSha, ref = DEFAULT_NOTES_REF) {
  const raw = tryGit(repoRoot, ['notes', `--ref=${ref}`, 'show', commitSha]);
  if (!raw) return [];
  return parseJsonlDocs(raw);
}

/**
 * Attach AgentTraceDocument(s) to a commit's git note (merging with existing
 * notes and deduplicating by doc.id).
 */
function attachTracesToCommit(repoRoot, commitSha, newDocs, ref = DEFAULT_NOTES_REF) {
  if (!newDocs || newDocs.length === 0) return;
  const fullSha = (tryGit(repoRoot, ['rev-parse', commitSha]) || commitSha).trim();
  const existing = readNotesForCommit(repoRoot, fullSha, ref);
  const byId = new Map();
  for (const doc of existing) {
    if (doc.id) byId.set(doc.id, doc);
  }
  for (const doc of newDocs) {
    const stamped = { ...doc, vcs: { type: 'git', revision: fullSha } };
    if (stamped.id) byId.set(stamped.id, stamped);
  }
  const merged = [...byId.values()];
  const payload = merged.map((d) => JSON.stringify(d)).join('\n') + '\n';
  git(repoRoot, ['notes', `--ref=${ref}`, 'add', '-f', '-F', '-', fullSha], payload);
}

/**
 * Locate exact 1-indexed [start_line, end_line] of `snippet` in `fileText`.
 */
function findRangeInText(fileText, snippet) {
  if (!fileText || !snippet) return null;
  const idx = fileText.indexOf(snippet);
  if (idx !== -1) {
    const start = fileText.slice(0, idx).split(/\r?\n/).length;
    const count = Math.max(1, snippet.split(/\r?\n/).length);
    return { start_line: start, end_line: start + count - 1 };
  }
  // Whitespace-normalized fallback: find first non-empty significant line.
  const norm = (s) => s.replace(/\s+/g, ' ').trim();
  const snippetLines = snippet.split(/\r?\n/).map(norm).filter((l) => l.length >= 8);
  if (snippetLines.length === 0) return null;
  const fileLines = fileText.split(/\r?\n/);
  const matchedIndices = [];
  const wanted = new Set(snippetLines);
  for (let i = 0; i < fileLines.length; i++) {
    if (wanted.has(norm(fileLines[i]))) matchedIndices.push(i + 1);
  }
  if (matchedIndices.length === 0) return null;
  return {
    start_line: matchedIndices[0],
    end_line: matchedIndices[matchedIndices.length - 1],
  };
}

/**
 * Flush matching pending traces onto `commitSha` as git notes.
 * Returns { attachedCount, remainingCount, commitSha }.
 */
function flushPendingTracesToCommit(repoRoot, gitDir, commitSha = 'HEAD', ref = DEFAULT_NOTES_REF) {
  const pending = readPendingTraces(gitDir);
  if (pending.length === 0) return { attachedCount: 0, remainingCount: 0, commitSha: null };

  const fullSha = (tryGit(repoRoot, ['rev-parse', commitSha]) || '').trim();
  if (!fullSha) return { attachedCount: 0, remainingCount: pending.length, commitSha: null };

  const changedRaw = tryGit(repoRoot, ['diff-tree', '--no-commit-id', '--name-only', '-r', fullSha]) || '';
  const changedFiles = new Set(
    changedRaw.split(/\r?\n/).map((s) => s.trim().replace(/\\/g, '/')).filter(Boolean),
  );

  const fileContentCache = new Map();
  const getCommittedFile = (relPath) => {
    if (fileContentCache.has(relPath)) return fileContentCache.get(relPath);
    const content = tryGit(repoRoot, ['show', `${fullSha}:${relPath}`]);
    fileContentCache.set(relPath, content);
    return content;
  };

  const now = Date.now();
  const toAttach = [];
  const remaining = [];

  for (const doc of pending) {
    const docFile = doc?.files?.[0]?.path ? String(doc.files[0].path).replace(/\\/g, '/') : '';
    const matchedPath = findMatchingChangedPath(docFile, changedFiles);

    if (matchedPath) {
      const committedText = getCommittedFile(matchedPath);
      const snippet = doc?.metadata?.['lineagelens.insertedCode'] || '';
      const range = committedText && snippet ? findRangeInText(committedText, snippet) : null;
      if (range || !snippet) {
        const updated = cloneDocWithCommitAndRange(doc, fullSha, matchedPath, range);
        toAttach.push(updated);
        continue;
      }
    }

    // Drop stale pending entries older than 7 days.
    const ts = doc.timestamp ? Date.parse(doc.timestamp) : now;
    if (!Number.isNaN(ts) && now - ts <= MAX_PENDING_AGE_MS) {
      remaining.push(doc);
    }
  }

  if (toAttach.length > 0) {
    attachTracesToCommit(repoRoot, fullSha, toAttach, ref);
  }
  writePendingTraces(gitDir, remaining);

  return {
    attachedCount: toAttach.length,
    remainingCount: remaining.length,
    commitSha: fullSha,
  };
}

function findMatchingChangedPath(docFile, changedFiles) {
  if (!docFile) return null;
  if (changedFiles.has(docFile)) return docFile;
  const docLower = docFile.toLowerCase();
  for (const cf of changedFiles) {
    const cfLower = cf.toLowerCase();
    if (cfLower === docLower || docLower.endsWith('/' + cfLower) || cfLower.endsWith('/' + docLower)) {
      return cf;
    }
  }
  return null;
}

function cloneDocWithCommitAndRange(doc, fullSha, relPath, range) {
  const clone = JSON.parse(JSON.stringify(doc));
  clone.vcs = { type: 'git', revision: fullSha };
  if (Array.isArray(clone.files) && clone.files[0]) {
    clone.files[0].path = relPath;
    if (range && Array.isArray(clone.files[0].conversations) && clone.files[0].conversations[0]) {
      const existingRange = clone.files[0].conversations[0].ranges?.[0] || {};
      clone.files[0].conversations[0].ranges = [{ ...existingRange, ...range }];
    }
  }
  return clone;
}

/**
 * Read Agent Trace documents across git notes for commits in `rangeSpec`
 * (or all noted commits when rangeSpec is null).
 */
function listNotedCommits(repoRoot, ref) {
  const listOut = tryGit(repoRoot, ['notes', `--ref=${ref}`, 'list']);
  if (!listOut) return [];
  return listOut
    .split(/\r?\n/)
    .map((l) => l.trim().split(/\s+/)[1])
    .filter(Boolean);
}

function isReviewedDoc(doc) {
  return doc?.metadata?.['lineagelens.reviewed'] === true;
}

function readNotesDocs(repoRoot, { ref = DEFAULT_NOTES_REF, rangeSpec = null, maxCommits = 500 } = {}) {
  // Local notes first, then teammates' notes fetched into the tracking ref.
  const refs = ref === DEFAULT_NOTES_REF ? [DEFAULT_NOTES_REF, REMOTE_NOTES_REF] : [ref];

  let commits = [];
  if (rangeSpec) {
    const logOut = tryGit(repoRoot, ['rev-list', `--max-count=${maxCommits}`, rangeSpec]);
    if (logOut) {
      commits = logOut.split(/\r?\n/).map((s) => s.trim()).filter(Boolean);
    }
  } else {
    commits = [...new Set(refs.flatMap((r) => listNotedCommits(repoRoot, r)))].slice(0, maxCommits);
  }

  const docs = [];
  for (const sha of commits) {
    const byId = new Map();
    const anonymous = [];
    for (const r of refs) {
      for (const d of readNotesForCommit(repoRoot, sha, r)) {
        if (!d.vcs) d.vcs = { type: 'git', revision: sha };
        if (!d.id) { anonymous.push(d); continue; }
        const prev = byId.get(d.id);
        // A human review mark wins over an unreviewed copy of the same trace.
        if (!prev || (!isReviewedDoc(prev) && isReviewedDoc(d))) byId.set(d.id, d);
      }
    }
    docs.push(...byId.values(), ...anonymous);
  }
  return docs;
}

/**
 * Check commit trailers (Reviewed-by: / Acked-by:) in a commit range.
 * @returns {Map<string, string[]>} commitSha -> reviewer strings
 */
function readCommitReviewTrailers(repoRoot, rangeSpec) {
  const map = new Map();
  const raw = tryGit(repoRoot, ['log', '--format=%H%n%B%n---END-COMMIT---', rangeSpec]);
  if (!raw) return map;
  for (const chunk of raw.split('---END-COMMIT---')) {
    const lines = chunk.trim().split(/\r?\n/);
    if (lines.length === 0 || !lines[0]) continue;
    const sha = lines[0].trim();
    const reviewers = [];
    for (const line of lines.slice(1)) {
      const m = line.match(/^(?:Reviewed-by|Acked-by):\s*(.+)$/i);
      if (m) reviewers.push(m[1].trim());
    }
    if (reviewers.length > 0) map.set(sha, reviewers);
  }
  return map;
}

/**
 * Mark all Agent Trace notes on `commitSha` as human-reviewed.
 */
function markCommitReviewed(repoRoot, commitSha, reviewer = 'human', ref = DEFAULT_NOTES_REF) {
  const fullSha = (tryGit(repoRoot, ['rev-parse', commitSha]) || commitSha).trim();
  // Reviewers usually mark a teammate's commit, whose notes only exist in the
  // fetched tracking ref, so read the merged view and write it locally.
  const docs = ref === DEFAULT_NOTES_REF
    ? readNotesDocs(repoRoot, { rangeSpec: `${fullSha}^!` })
    : readNotesForCommit(repoRoot, fullSha, ref);
  if (docs.length === 0) return 0;
  const now = new Date().toISOString();
  const updated = docs.map((d) => ({
    ...d,
    metadata: {
      ...(d.metadata || {}),
      'lineagelens.reviewed': true,
      'lineagelens.reviewedBy': reviewer,
      'lineagelens.reviewedAt': now,
    },
  }));
  const payload = updated.map((d) => JSON.stringify(d)).join('\n') + '\n';
  git(repoRoot, ['notes', `--ref=${ref}`, 'add', '-f', '-F', '-', fullSha], payload);
  return updated.length;
}

/**
 * Share local notes with `remote`: fetch theirs, merge (notes are JSONL, so
 * cat_sort_uniq never conflicts and loses nothing), then push ours.
 * Same steps as the pre-push hook that `lineagelens init` installs.
 * @returns {{ pushed: boolean, error?: string }}
 */
function shareNotes(repoRoot, remote = 'origin', ref = DEFAULT_NOTES_REF) {
  if (!tryGit(repoRoot, ['remote', 'get-url', remote])) {
    return { pushed: false, error: `no remote named "${remote}"` };
  }
  if (tryGit(repoRoot, ['fetch', '-q', remote, `+${ref}:${REMOTE_NOTES_REF}`]) !== null) {
    tryGit(repoRoot, ['notes', `--ref=${ref}`, 'merge', '-q', '-s', 'cat_sort_uniq', REMOTE_NOTES_REF]);
  }
  try {
    execFileSync('git', ['push', '-q', '--no-verify', remote, ref], {
      cwd: repoRoot, stdio: ['ignore', 'ignore', 'pipe'], encoding: 'utf8',
      env: { ...process.env, LINEAGELENS_NOTES_PUSH: '1' },
    });
    return { pushed: true };
  } catch (e) {
    return { pushed: false, error: String(e.stderr || e.message).trim().split('\n').pop() };
  }
}

/**
 * Parse `git diff --unified=0 <base>...<head>` output into per-file added line numbers.
 * @returns {Array<{ filePath: string, addedLines: Map<number, string> }>}
 */
function parseUnifiedZeroDiff(diffText) {
  const files = [];
  let current = null;
  let nextNewLine = 0;

  for (const line of String(diffText || '').split(/\r?\n/)) {
    if (line.startsWith('+++ b/')) {
      const fp = line.slice(6).trim();
      current = { filePath: fp, addedLines: new Map() };
      files.push(current);
      nextNewLine = 0;
      continue;
    }
    if (line.startsWith('+++ /dev/null')) {
      current = null;
      continue;
    }
    if (!current) continue;
    const hunkMatch = line.match(/^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@/);
    if (hunkMatch) {
      nextNewLine = Number.parseInt(hunkMatch[1], 10);
      continue;
    }
    if (line.startsWith('+') && !line.startsWith('+++')) {
      current.addedLines.set(nextNewLine, line.slice(1));
      nextNewLine++;
    }
  }
  return files;
}

module.exports = {
  DEFAULT_NOTES_REF,
  REMOTE_NOTES_REF,
  git,
  tryGit,
  findGitContext,
  saveSessionMeta,
  loadSessionMeta,
  appendPendingTrace,
  readPendingTraces,
  writePendingTraces,
  parseJsonlDocs,
  readNotesForCommit,
  attachTracesToCommit,
  flushPendingTracesToCommit,
  readNotesDocs,
  readCommitReviewTrailers,
  markCommitReviewed,
  shareNotes,
  parseUnifiedZeroDiff,
  findRangeInText,
};
