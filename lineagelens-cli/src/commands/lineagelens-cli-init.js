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
const { findGitContext, tryGit, DEFAULT_NOTES_REF } = require('../git/lineagelens-cli-git-notes');
const { isJsonMode, out } = require('../utils/lineagelens-cli-output');

const HOOK_MARKER_RE = /lineagelens(?:-cli)?\s+hook\b/;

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

/**
 * Resolve the shell command string used inside agent/git hooks.
 */
function resolveHookCommand(args) {
  if (commandExists('lineagelens')) {
    return `lineagelens ${args}`;
  }
  return `npx --yes lineagelens-cli ${args}`;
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

/**
 * Install or append the git `post-commit` hook and configure git notes fetch refspec.
 */
function configureGitIntegration(repoRoot, gitDir, dryRun = false) {
  const hookPath = path.join(gitDir, 'hooks', 'post-commit');
  const cmd = resolveHookCommand('hook --post-commit');
  const snippet = `\n# LineageLens: attach pending AI Agent Trace notes to commit\n${cmd} || true\n`;

  let hookChanged = false;
  if (fs.existsSync(hookPath)) {
    const existing = fs.readFileSync(hookPath, 'utf8');
    if (!hasHookMarker(existing)) {
      hookChanged = true;
      if (!dryRun) {
        fs.writeFileSync(hookPath, existing.replace(/\s*$/, '') + snippet, 'utf8');
      }
    }
  } else {
    hookChanged = true;
    if (!dryRun) {
      fs.mkdirSync(path.dirname(hookPath), { recursive: true });
      fs.writeFileSync(hookPath, `#!/bin/sh${snippet}`, 'utf8');
      try { fs.chmodSync(hookPath, 0o755); } catch { /* ignore on win32 */ }
    }
  }

  let refspecChanged = false;
  const hasOrigin = tryGit(repoRoot, ['remote', 'get-url', 'origin']);
  if (hasOrigin) {
    const existingFetch = tryGit(repoRoot, ['config', '--get-all', 'remote.origin.fetch']) || '';
    const notesRefspec = `+${DEFAULT_NOTES_REF}:${DEFAULT_NOTES_REF}`;
    if (!existingFetch.includes(DEFAULT_NOTES_REF)) {
      refspecChanged = true;
      if (!dryRun) {
        tryGit(repoRoot, ['config', '--add', 'remote.origin.fetch', notesRefspec]);
      }
    }
  }

  return { hookPath, hookChanged, refspecChanged };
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
    const rel = path.relative(repoRoot, r.file) || r.file;
    const status = r.changed ? (dryRun ? 'would add' : 'configured') : 'already configured';
    lines.push(`  • ${r.agent.padEnd(7)} ${rel} (${status})`);
  }
  if (gitResult) {
    lines.push('', 'Git notes provenance (refs/notes/agent-trace):');
    const hookStatus = gitResult.hookChanged ? (dryRun ? 'would install' : 'installed') : 'already installed';
    lines.push(`  • post-commit hook: ${path.relative(repoRoot, gitResult.hookPath)} (${hookStatus})`);
    if (gitResult.refspecChanged) {
      lines.push(`  • origin fetch refspec ${dryRun ? 'would configure' : 'configured'} for refs/notes/agent-trace`);
    }
  }
  if (workflowResult) {
    lines.push('', 'Pull request review GitHub Action:');
    const wfStatus = workflowResult.changed ? (dryRun ? 'would create' : 'created') : 'already exists';
    lines.push(`  • ${path.relative(repoRoot, workflowResult.workflowPath)} (${wfStatus})`);
  }
  lines.push(
    '',
    'Next:',
    '  1. Edit files with Claude Code, Codex, or Gemini CLI — hooks record prompt + model locally.',
    '  2. Commit normally — post-commit attaches Agent Trace entries to git notes.',
    '  3. Push notes with: git push origin refs/notes/agent-trace',
    '  4. Run locally anytime: lineagelens blame <file>  or  lineagelens pr-review --base main',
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
};
