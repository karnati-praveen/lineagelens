'use strict';

/**
 * `lineagelens init` — one-command onboarding (<1 min, zero account, zero Docker).
 *
 * Detects installed AI coding agents (Claude Code, Codex CLI, Gemini CLI),
 * wires `lineagelens hook` non-destructively into their hook configs, installs
 * the git `post-commit` hook + `refs/notes/agent-trace` fetch refspec, and
 * drops `.github/workflows/lineagelens-pr-review.yml` into the repo.
 */

const { execFileSync } = require('node:child_process');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const { findGitContext, tryGit, DEFAULT_NOTES_REF, REMOTE_NOTES_REF } = require('../git/lineagelens-cli-git-notes');
const { isJsonMode, out } = require('../utils/lineagelens-cli-output');

// Matches every form resolveHookCommand emits (and older installs):
//   lineagelens hook …   npx --yes lineagelens-cli@2.0.0 hook …
//   node "/abs/lineagelens-cli/bin/lineagelens-cli.js" hook …
const HOOK_MARKER_RE = /lineagelens(?:-cli)?(?:@[\w.-]+|\.js"?)?\s+hook\b/;

function hasHookMarker(text) {
  return typeof text === 'string' && HOOK_MARKER_RE.test(text);
}

function commandExists(bin) {
  const tool = process.platform === 'win32' ? 'where' : 'which';
  try {
    execFileSync(tool, [bin], { stdio: 'ignore' });
    return true;
  } catch {
    return false;
  }
}

const BIN_PATH = path.resolve(__dirname, '../../bin/lineagelens-cli.js');
const PKG_VERSION = require('../../package.json').version;

function isEphemeralInstall(binPath) {
  // npx / pnpm dlx / yarn dlx caches are wiped at will; never pin hooks to them.
  return /[\\/](_npx|dlx-[^\\/]*|\.yarn[\\/]berry[\\/]cache)[\\/]/i.test(binPath);
}

/**
 * Resolve the shell command string used inside agent/git hooks.
 *
 * Order: `lineagelens` on PATH → `node "<this checkout's bin>"` (works for a
 * git clone or a global/local npm install without PATH set up) → pinned npx.
 * Paths use forward slashes so the same string works in sh, Git Bash and cmd.
 */
function resolveHookCommand(args, { binPath = BIN_PATH, hasGlobalBin = commandExists('lineagelens') } = {}) {
  if (hasGlobalBin) {
    return `lineagelens ${args}`;
  }
  if (!isEphemeralInstall(binPath) && fs.existsSync(binPath)) {
    return `node "${binPath.replace(/\\/g, '/')}" ${args}`;
  }
  return `npx --yes lineagelens-cli@${PKG_VERSION} ${args}`;
}

/**
 * Detect which supported AI agents are present on this machine or repo.
 */
function detectAgents(repoRoot, homeDir = os.homedir()) {
  const claude =
    commandExists('claude') ||
    fs.existsSync(path.join(homeDir, '.claude')) ||
    (repoRoot ? fs.existsSync(path.join(repoRoot, '.claude')) : false);
  const codex =
    commandExists('codex') ||
    fs.existsSync(path.join(homeDir, '.codex')) ||
    (repoRoot ? fs.existsSync(path.join(repoRoot, '.codex')) : false);
  const gemini =
    commandExists('gemini') ||
    fs.existsSync(path.join(homeDir, '.gemini')) ||
    (repoRoot ? fs.existsSync(path.join(repoRoot, '.gemini')) : false);

  return { claude, codex, gemini };
}

function readJsonSafe(filePath) {
  if (!fs.existsSync(filePath)) return {};
  try {
    const parsed = JSON.parse(fs.readFileSync(filePath, 'utf8'));
    return parsed && typeof parsed === 'object' ? parsed : {};
  } catch {
    return {};
  }
}

function writeJsonPretty(filePath, data) {
  fs.mkdirSync(path.dirname(filePath), { recursive: true });
  fs.writeFileSync(filePath, JSON.stringify(data, null, 2) + '\n', 'utf8');
}

function entryHasMarker(entry) {
  if (!entry || typeof entry !== 'object') return false;
  if (hasHookMarker(entry.command)) return true;
  if (Array.isArray(entry.hooks)) {
    return entry.hooks.some((h) => h && hasHookMarker(h.command));
  }
  return false;
}

function appendHookEntry(hooksObj, eventName, matcher, command) {
  if (!Array.isArray(hooksObj[eventName])) hooksObj[eventName] = [];
  if (hooksObj[eventName].some(entryHasMarker)) return false;

  const entry = {
    ...(matcher ? { matcher } : {}),
    hooks: [{ type: 'command', command }],
  };
  hooksObj[eventName].push(entry);
  return true;
}

/**
 * Configure Claude Code hooks (.claude/settings.json or ~/.claude/settings.json).
 */
function configureClaudeHooks(targetBaseDir, dryRun = false) {
  const settingsPath = path.join(targetBaseDir, '.claude', 'settings.json');
  const data = readJsonSafe(settingsPath);
  if (!data.hooks || typeof data.hooks !== 'object') data.hooks = {};

  const cmd = resolveHookCommand('hook --agent claude');
  const a = appendHookEntry(data.hooks, 'UserPromptSubmit', null, cmd);
  const b = appendHookEntry(data.hooks, 'PostToolUse', 'Write|Edit|MultiEdit|NotebookEdit', cmd);
  const changed = a || b;
  if (changed && !dryRun) writeJsonPretty(settingsPath, data);
  return { agent: 'claude', file: settingsPath, changed };
}

/**
 * Configure Gemini CLI hooks (.gemini/settings.json or ~/.gemini/settings.json).
 */
function configureGeminiHooks(targetBaseDir, dryRun = false) {
  const settingsPath = path.join(targetBaseDir, '.gemini', 'settings.json');
  const data = readJsonSafe(settingsPath);
  if (!data.hooks || typeof data.hooks !== 'object') data.hooks = {};

  const cmd = resolveHookCommand('hook --agent gemini');
  const a = appendHookEntry(data.hooks, 'BeforeAgent', null, cmd);
  const b = appendHookEntry(data.hooks, 'AfterTool', 'write_file|replace|edit_file|create_file', cmd);
  const changed = a || b;
  if (changed && !dryRun) writeJsonPretty(settingsPath, data);
  return { agent: 'gemini', file: settingsPath, changed };
}

/**
 * Configure Codex CLI hooks (.codex/hooks.json or ~/.codex/hooks.json).
 */
function configureCodexHooks(targetBaseDir, dryRun = false) {
  const hooksPath = path.join(targetBaseDir, '.codex', 'hooks.json');
  const data = readJsonSafe(hooksPath);
  if (!data.hooks || typeof data.hooks !== 'object') data.hooks = {};

  const cmd = resolveHookCommand('hook --agent codex');
  const changed = appendHookEntry(data.hooks, 'PostToolUse', 'apply_patch|write_file|edit_file', cmd);
  if (changed && !dryRun) writeJsonPretty(hooksPath, data);
  return { agent: 'codex', file: hooksPath, changed };
}

const LEGACY_FETCH_REFSPEC = `+${DEFAULT_NOTES_REF}:${DEFAULT_NOTES_REF}`;
// A wildcard refspec, unlike an exact one, does not make `git fetch` / `git pull`
// fail with "couldn't find remote ref" before anyone has pushed notes.
const FETCH_REFSPEC = '+refs/notes/*:refs/notes/remotes/origin/*';

function postCommitSnippet(cmd) {
  // Never block or spam a commit: the hook is best-effort by design.
  return [
    '',
    '# LineageLens: attach pending AI Agent Trace notes to the new commit',
    `${cmd} || true`,
    '',
  ].join('\n');
}

function prePushSnippet() {
  // Merge teammates' notes (JSONL lines, so cat_sort_uniq is lossless) and
  // push ours alongside the branch. Failures never block the push.
  return [
    '',
    '# LineageLens: share AI provenance notes (refs/notes/agent-trace) with the remote',
    `if [ -z "$LINEAGELENS_NOTES_PUSH" ] && git rev-parse -q --verify ${DEFAULT_NOTES_REF} >/dev/null 2>&1; then`,
    `  if git fetch -q "$1" "+${DEFAULT_NOTES_REF}:${REMOTE_NOTES_REF}" >/dev/null 2>&1; then`,
    `    git notes --ref=${DEFAULT_NOTES_REF} merge -q -s cat_sort_uniq ${REMOTE_NOTES_REF} >/dev/null 2>&1 || true`,
    '  fi',
    `  LINEAGELENS_NOTES_PUSH=1 git push -q --no-verify "$1" ${DEFAULT_NOTES_REF} >/dev/null 2>&1 || true`,
    'fi',
    '',
  ].join('\n');
}

function installHookSnippet(hookPath, snippet, marker, dryRun) {
  if (fs.existsSync(hookPath)) {
    const existing = fs.readFileSync(hookPath, 'utf8');
    if (marker.test(existing)) return false;
    if (!dryRun) fs.writeFileSync(hookPath, existing.replace(/\s*$/, '') + '\n' + snippet, 'utf8');
    return true;
  }
  if (!dryRun) {
    fs.mkdirSync(path.dirname(hookPath), { recursive: true });
    fs.writeFileSync(hookPath, `#!/bin/sh\n${snippet}`, 'utf8');
    try { fs.chmodSync(hookPath, 0o755); } catch { /* ignore on win32 */ }
  }
  return true;
}

/**
 * Install the git hooks and config that make provenance travel with the code:
 *  - post-commit: attach pending traces to the new commit as a git note
 *  - pre-push:    merge + push refs/notes/agent-trace with every push
 *  - notes.rewriteRef: keep notes on amend / rebase
 *  - origin fetch refspec into a tracking ref (never clobbers local notes)
 */
function configureGitIntegration(repoRoot, gitDir, dryRun = false, { hookCommand } = {}) {
  const hooksDir = path.join(gitDir, 'hooks');
  const hookPath = path.join(hooksDir, 'post-commit');
  const prePushPath = path.join(hooksDir, 'pre-push');
  const cmd = hookCommand || resolveHookCommand('hook --post-commit');

  const hookChanged = installHookSnippet(hookPath, postCommitSnippet(cmd), HOOK_MARKER_RE, dryRun);
  const prePushChanged = installHookSnippet(prePushPath, prePushSnippet(), /LineageLens: share AI provenance notes/, dryRun);

  let rewriteChanged = false;
  const rewriteRefs = tryGit(repoRoot, ['config', '--get-all', 'notes.rewriteRef']) || '';
  if (!rewriteRefs.includes(DEFAULT_NOTES_REF)) {
    rewriteChanged = true;
    if (!dryRun) tryGit(repoRoot, ['config', '--add', 'notes.rewriteRef', DEFAULT_NOTES_REF]);
  }

  let refspecChanged = false;
  const hasOrigin = tryGit(repoRoot, ['remote', 'get-url', 'origin']);
  if (hasOrigin) {
    const existingFetch = (tryGit(repoRoot, ['config', '--get-all', 'remote.origin.fetch']) || '')
      .split(/\r?\n/).map((l) => l.trim());
    if (!existingFetch.includes(FETCH_REFSPEC)) {
      refspecChanged = true;
      if (!dryRun) {
        if (existingFetch.includes(LEGACY_FETCH_REFSPEC)) {
          // Older installs force-fetched straight into the local ref, which
          // silently discarded unpushed local notes and broke `git pull` on
          // remotes without notes. Migrate.
          tryGit(repoRoot, ['config', '--fixed-value', '--unset', 'remote.origin.fetch', LEGACY_FETCH_REFSPEC]);
        }
        tryGit(repoRoot, ['config', '--add', 'remote.origin.fetch', FETCH_REFSPEC]);
      }
    }
  }

  return { hookPath, hookChanged, prePushPath, prePushChanged, rewriteChanged, refspecChanged };
}

/**
 * Install `.github/workflows/lineagelens-pr-review.yml` in the repository.
 */
function installPrWorkflow(repoRoot, dryRun = false) {
  const templatePath = path.resolve(__dirname, '../templates/pr-review-workflow.yml');
  const destPath = path.join(repoRoot, '.github', 'workflows', 'lineagelens-pr-review.yml');
  if (fs.existsSync(destPath)) {
    return { workflowPath: destPath, changed: false, alreadyExists: true };
  }
  const content = fs.readFileSync(templatePath, 'utf8');
  if (!dryRun) {
    fs.mkdirSync(path.dirname(destPath), { recursive: true });
    fs.writeFileSync(destPath, content, 'utf8');
  }
  return { workflowPath: destPath, changed: true, alreadyExists: false };
}

function displayPath(root, target) {
  return path.relative(root, target).split(path.sep).join('/');
}

/**
 * Execute `lineagelens init`.
 */
async function initCmd(opts = {}) {
  const cwd = opts.cwd || process.cwd();
  const gitCtx = findGitContext(cwd);
  const repoRoot = gitCtx?.repoRoot || cwd;
  const homeDir = opts.homeDir || os.homedir();
  const baseDir = opts.global ? homeDir : repoRoot;
  const dryRun = !!opts.dryRun;

  let requestedAgents;
  if (opts.agents) {
    requestedAgents = new Set(
      String(opts.agents).split(',').map((s) => s.trim().toLowerCase()).filter(Boolean),
    );
  } else {
    const detected = detectAgents(repoRoot, homeDir);
    requestedAgents = new Set(
      Object.entries(detected).filter(([, ok]) => ok).map(([name]) => name),
    );
    // If none were detected on PATH/home, default to Claude Code + Codex + Gemini
    // repo-local hook configs so the repo is ready for any collaborator.
    if (requestedAgents.size === 0) {
      requestedAgents = new Set(['claude', 'codex', 'gemini']);
    }
  }

  const hookResults = [];
  if (requestedAgents.has('claude')) hookResults.push(configureClaudeHooks(baseDir, dryRun));
  if (requestedAgents.has('codex')) hookResults.push(configureCodexHooks(baseDir, dryRun));
  if (requestedAgents.has('gemini')) hookResults.push(configureGeminiHooks(baseDir, dryRun));

  const gitResult = gitCtx && !opts.noGit
    ? configureGitIntegration(gitCtx.repoRoot, gitCtx.gitDir, dryRun)
    : null;

  const workflowResult = gitCtx && !opts.noAction
    ? installPrWorkflow(gitCtx.repoRoot, dryRun)
    : null;

  const summary = {
    ok: true,
    dryRun,
    scope: opts.global ? 'global' : 'repo',
    repoRoot: gitCtx?.repoRoot || null,
    agents: hookResults,
    git: gitResult,
    workflow: workflowResult,
  };

  if (isJsonMode()) {
    out(summary);
    return summary;
  }

  const lines = [
    dryRun ? '── lineagelens init (dry-run)' : '── lineagelens init — ready in seconds (no account or Docker needed)',
    '',
    'Agent hooks:',
  ];
  for (const r of hookResults) {
    const rel = displayPath(repoRoot, r.file) || r.file;
    const status = r.changed ? (dryRun ? 'would add' : 'configured') : 'already configured';
    lines.push(`  • ${r.agent.padEnd(7)} ${rel} (${status})`);
  }
  if (gitResult) {
    lines.push('', 'Git notes provenance (refs/notes/agent-trace):');
    const hookStatus = gitResult.hookChanged ? (dryRun ? 'would install' : 'installed') : 'already installed';
    lines.push(`  • post-commit hook: ${displayPath(repoRoot, gitResult.hookPath)} (${hookStatus})`);
    const pushStatus = gitResult.prePushChanged ? (dryRun ? 'would install' : 'installed') : 'already installed';
    lines.push(`  • pre-push hook:    ${displayPath(repoRoot, gitResult.prePushPath)} (${pushStatus}, shares notes on every push)`);
    if (gitResult.rewriteChanged) {
      lines.push(`  • notes.rewriteRef ${dryRun ? 'would be set' : 'set'} (notes survive amend and rebase)`);
    }
    if (gitResult.refspecChanged) {
      lines.push(`  • origin fetch refspec ${dryRun ? 'would configure' : 'configured'} (teammates' notes → ${REMOTE_NOTES_REF})`);
    }
  }
  if (workflowResult) {
    lines.push('', 'Pull request review GitHub Action:');
    const wfStatus = workflowResult.changed ? (dryRun ? 'would create' : 'created') : 'already exists';
    lines.push(`  • ${displayPath(repoRoot, workflowResult.workflowPath)} (${wfStatus})`);
  }
  lines.push(
    '',
    'Next:',
    '  1. Edit files with Claude Code, Codex, or Gemini CLI — hooks record prompt + model locally.',
    '  2. Commit and push normally — provenance notes travel with your commits.',
    '  3. See who wrote what:  lineagelens blame <file>',
    '  4. Before you merge:    lineagelens pr-review --base main',
  );
  out(lines.join('\n'));
  return summary;
}

module.exports = {
  initCmd,
  detectAgents,
  configureClaudeHooks,
  configureGeminiHooks,
  configureCodexHooks,
  configureGitIntegration,
  installPrWorkflow,
  resolveHookCommand,
  isEphemeralInstall,
  REMOTE_NOTES_REF,
};
