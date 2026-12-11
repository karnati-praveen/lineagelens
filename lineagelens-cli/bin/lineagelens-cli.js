#!/usr/bin/env node
'use strict';

const { Command } = require('commander');
const { start } = require('../src/commands/lineagelens-cli-start');
const { stop } = require('../src/commands/lineagelens-cli-stop');
const { status } = require('../src/commands/lineagelens-cli-status');
const { logs } = require('../src/commands/lineagelens-cli-logs');
const { restart } = require('../src/commands/lineagelens-cli-restart');
const { update } = require('../src/commands/lineagelens-cli-update');
const { backup } = require('../src/commands/lineagelens-cli-backup');
const { upgrade } = require('../src/commands/lineagelens-cli-upgrade');
const { rollback } = require('../src/commands/lineagelens-cli-rollback');
const { configCmd } = require('../src/commands/lineagelens-cli-config-cmd');
const { blame } = require('../src/commands/lineagelens-cli-blame');
const { report } = require('../src/commands/lineagelens-cli-report');
const { initCmd } = require('../src/commands/lineagelens-cli-init');
const { hookCmd } = require('../src/commands/lineagelens-cli-hook');
const { prReviewCmd } = require('../src/commands/lineagelens-cli-pr-review');
const { findGitContext, tryGit, markCommitReviewed, shareNotes } = require('../src/git/lineagelens-cli-git-notes');
const { setJsonMode, isJsonMode, out, err } = require('../src/utils/lineagelens-cli-output');
const { getActiveMode } = require('../src/utils/lineagelens-cli-config');
const pkg = require('../package.json');

const VALID_MODES = ['plus', 'max'];

function assertMode(mode) {
  if (!VALID_MODES.includes(mode)) {
    console.error(`Invalid mode "${mode}". Choose: ${VALID_MODES.join(', ')}`);
    process.exit(1);
  }
}

/**
 * Resolve mode: use explicitly provided value, or fall back to persisted active mode.
 * Exits with error if neither is available.
 * @param {string|undefined} provided - mode from CLI option
 * @param {string} [fallback] - default fallback if no active mode is saved
 * @returns {string}
 */
function resolveMode(provided, fallback) {
  if (provided) return provided;
  const active = getActiveMode();
  if (active && VALID_MODES.includes(active)) {
    if (!isJsonMode()) {
      console.log(`Using active mode: ${active}`);
    }
    return active;
  }
  if (active && !isJsonMode()) {
    console.warn(`Ignoring unsupported saved mode: ${active}`);
  }
  if (fallback) return fallback;
  console.error('No mode specified and no active mode is saved. Use --mode plus or --mode max.');
  process.exit(1);
}

const program = new Command();

program
  .name('lineagelens')
  .description('Know which lines AI wrote, which model and prompt produced them, and whether a human reviewed them.')
  .version(pkg.version)
  .option('--json', 'Output results as JSON', false)
  .option('-y, --yes', 'Non-interactive mode: answer all prompts with defaults', false)
  .hook('preAction', (thisCommand) => {
    const opts = thisCommand.opts();
    setJsonMode(!!opts.json);
  })
  .addHelpText('after', `
Get started (about a minute, no account, no server):
  $ lineagelens init                 hook Claude Code / Codex / Gemini CLI into git notes
  $ lineagelens blame src/app.py     which AI wrote each line, with model and prompt
  $ lineagelens report               how much of this repo AI wrote, and what is unreviewed
  $ lineagelens pr-review --base main   the PR comment, locally

start / stop / status / logs / restart / update / backup / upgrade / rollback
manage the optional self-hosted team server (Plus / Max, needs Docker).`);

program
  .command('blame <file>')
  .description('Per-line AI attribution for a file — git blame, but it tells you which AI')
  .option('-i, --input <records>', 'Record source: extension captures.json, agent-trace .jsonl, or saved /search response')
  .option('-u, --url <backendUrl>', 'LineageLens backend URL (or env LINEAGELENS_URL)')
  .option('-t, --token <jwt>', 'Backend access token (or env LINEAGELENS_TOKEN)')
  .option('-w, --workspace <id>', 'Workspace id for backend mode (or env LINEAGELENS_WORKSPACE)')
  .option('--review-status <status>', 'Filter by review status: unreviewed | pending | reviewed (backend mode only)')
  .option('--category <slug>', 'Filter by risk category: auth | secrets | sql | shell | dom | payments | eval | large-block (backend mode only)')
  .option('--stats', 'Print only the summary, not the annotated file', false)
  .option('--min-confidence <n>', 'Ignore records below this confidence (0–1)', parseFloat)
  .option('--no-color', 'Disable ANSI colors')
  .action(async (file, opts) => {
    await blame(file, opts);
  });

program
  .command('report [dir]')
  .description('Repo-wide AI attribution report — how much of this codebase did AI write?')
  .option('-i, --input <records>', 'Record source: extension captures.json, agent-trace .jsonl, or saved /search response')
  .option('-u, --url <backendUrl>', 'LineageLens backend URL (or env LINEAGELENS_URL)')
  .option('-t, --token <jwt>', 'Backend access token (or env LINEAGELENS_TOKEN)')
  .option('-w, --workspace <id>', 'Workspace id for backend mode (or env LINEAGELENS_WORKSPACE)')
  .option('--review-status <status>', 'Filter by review status: unreviewed | pending | reviewed (backend mode only)')
  .option('--category <slug>', 'Filter by risk category: auth | secrets | sql | shell | dom | payments | eval | large-block (backend mode only)')
  .option('--md', 'Output a paste-ready markdown report (for READMEs and PRs)', false)
  .option('--top <n>', 'Show at most n files in the table', '25')
  .option('--min-confidence <n>', 'Ignore records below this confidence (0–1)', parseFloat)
  .option('--no-color', 'Disable ANSI colors')
  .action(async (dir, opts) => {
    await report(dir, opts);
  });

program
  .command('init')
  .description('Detect AI agents, wire hooks into git notes, and add the PR review GitHub Action')
  .option('--global', 'Install agent hooks into your home directory (~/.claude, ~/.codex, ~/.gemini)', false)
  .option('--agents <list>', 'Comma-separated agents to configure: claude,codex,gemini')
  .option('--no-action', 'Skip creating .github/workflows/lineagelens-pr-review.yml')
  .option('--no-git', 'Skip the git hooks (post-commit, pre-push) and notes config')
  .option('--dry-run', 'Show what would be configured without writing files', false)
  .action(async (opts) => {
    await initCmd(opts);
  });

program
  .command('hook')
  .description('Record AI edits from Claude Code, Codex CLI, or Gemini CLI hooks into git notes')
  .option('--agent <name>', 'Agent hint: auto | claude | codex | gemini', 'auto')
  .option('--post-commit', 'Flush pending AI traces onto the new commit via git notes', false)
  .option('--commit <sha>', 'Attach directly to a specific git commit SHA')
  .option('--file <path>', 'Record a file manually without stdin JSON')
  .option('--prompt <text>', 'Prompt text for manual hook capture')
  .option('--model <name>', 'Model name for manual hook capture')
  .option('--payload <json>', 'Explicit JSON hook payload instead of stdin')
  .option('--strict', 'Exit non-zero on invalid JSON payload', false)
  .action(async (opts) => {
    await hookCmd(opts);
  });

program
  .command('pr-review')
  .description('Report AI-generated and unreviewed AI lines in a PR from git notes')
  .option('--base <ref>', 'Base git ref or commit SHA', 'origin/main')
  .option('--head <ref>', 'Head git ref or commit SHA', 'HEAD')
  .option('--pr <number>', 'GitHub Pull Request number')
  .option('--repo <owner/repo>', 'GitHub repository (default: GITHUB_REPOSITORY)')
  .option('--input <jsonl>', 'Optional Agent Trace JSONL file instead of git notes')
  .option('--comment', 'Post or update the PR review comment via GITHUB_TOKEN', false)
  .option('--reviewed', 'Treat all AI lines in this PR as human-reviewed', false)
  .option('--fail-on-unreviewed', 'Exit with code 1 if any AI lines are unreviewed', false)
  .option('--fail-on-high-risk', 'Exit with code 1 if unreviewed AI lines trigger high-risk rules', false)
  .action(async (opts) => {
    await prReviewCmd(opts);
  });

program
  .command('mark-reviewed [commit]')
  .description('Mark the AI code in a commit (default HEAD) as human-reviewed and share it with the team')
  .option('--reviewer <name>', 'Reviewer identity (default: git config user.name)')
  .option('--remote <name>', 'Remote to share the review mark with', 'origin')
  .option('--no-push', 'Only record the review locally')
  .action((commit, opts) => {
    const ctx = findGitContext(process.cwd());
    if (!ctx) {
      err('Not inside a git repository.');
      process.exit(1);
    }
    const sha = commit || 'HEAD';
    const reviewer = opts.reviewer
      || (tryGit(ctx.repoRoot, ['config', 'user.name']) || '').trim()
      || process.env.USER || process.env.USERNAME || 'human';
    const count = markCommitReviewed(ctx.repoRoot, sha, reviewer);
    const shared = count > 0 && opts.push ? shareNotes(ctx.repoRoot, opts.remote) : null;
    if (isJsonMode()) {
      out({ ok: true, commit: sha, updatedNotes: count, reviewer, shared });
      return;
    }
    if (count === 0) {
      out(`No AI provenance notes on ${sha}; nothing to mark. (Run \`git fetch\` to get teammates' notes.)`);
      return;
    }
    out(`Marked ${count} AI trace(s) on ${sha} as reviewed by ${reviewer}.`);
    if (shared?.pushed) out(`Shared with ${opts.remote}; the PR check will pick it up on its next run.`);
    else if (shared) out(`Not shared (${shared.error}). Run \`git push ${opts.remote} refs/notes/agent-trace\` later.`);
  });

// Self-hosted team server (Plus / Max, Docker)

program
  .command('start')
  .description('[server] Start the LineageLens backend')
  .option('-m, --mode <mode>', 'Backend mode: plus | max')
  .action(async (opts) => {
    const globalOpts = program.opts();
    const mode = resolveMode(opts.mode, 'plus');
    assertMode(mode);
    await start(mode, { nonInteractive: !!globalOpts.yes });
  });

program
  .command('stop')
  .description('[server] Stop the LineageLens backend')
  .option('-m, --mode <mode>', 'Backend mode: plus | max')
  .option('-v, --volumes', 'Also remove persistent volumes (wipes data)', false)
  .option('--confirm-wipe', 'Required when using --volumes: confirms permanent data deletion', false)
  .action((opts) => {
    const mode = resolveMode(opts.mode, 'plus');
    assertMode(mode);
    stop(mode, opts);
  });

program
  .command('status')
  .description('[server] Show running container status for all configured modes')
  .option('-m, --mode <mode>', 'Limit to a specific mode: plus | max')
  .action((opts) => {
    if (opts.mode) assertMode(opts.mode);
    status(opts);
  });

program
  .command('logs')
  .description('[server] Tail logs from a running backend')
  .option('-m, --mode <mode>', 'Backend mode: plus | max')
  .option('-s, --service <service>', 'Filter to one service: backend | proxy | postgres | neo4j')
  .option('-n, --tail <lines>', 'Number of lines to show from the end', '100')
  .action((opts) => {
    const mode = resolveMode(opts.mode, 'plus');
    assertMode(mode);
    opts.mode = mode;
    logs(opts);
  });

program
  .command('restart')
  .description('[server] Stop then start the LineageLens backend (data preserved)')
  .option('-m, --mode <mode>', 'Backend mode: plus | max')
  .action(async (opts) => {
    const mode = resolveMode(opts.mode, 'plus');
    assertMode(mode);
    await restart(mode, opts);
  });

program
  .command('update')
  .description('[server] Pull latest images and recreate containers (data preserved)')
  .option('-m, --mode <mode>', 'Backend mode: plus | max')
  .action(async (opts) => {
    const mode = resolveMode(opts.mode, 'plus');
    assertMode(mode);
    await update(mode);
  });

program
  .command('backup')
  .description('[server] Dump the Postgres database to a local file')
  .option('-m, --mode <mode>', 'Backend mode: plus | max')
  .option('-o, --output <file>', 'Output file path (default: lineagelens-backup-<mode>-<timestamp>.dump)')
  .action((opts) => {
    const mode = resolveMode(opts.mode, 'plus');
    assertMode(mode);
    backup(mode, opts);
  });

program
  .command('upgrade')
  .description('[server] Safely upgrade: backup DB, pull new images, force-recreate containers, health check')
  .option('-m, --mode <mode>', 'Backend mode: plus | max')
  .action(async (opts) => {
    const globalOpts = program.opts();
    const mode = resolveMode(opts.mode, 'plus');
    assertMode(mode);
    await upgrade(mode, { nonInteractive: !!globalOpts.yes });
  });

program
  .command('rollback')
  .description('[server] Restore database from a dump file: stop backend, pg_restore, restart, health check')
  .option('-m, --mode <mode>', 'Backend mode: plus | max')
  .option('-f, --file <file>', 'Path to the .dump file to restore from')
  .action(async (opts) => {
    const mode = resolveMode(opts.mode, 'plus');
    assertMode(mode);
    await rollback(mode, opts);
  });

program
  .command('config')
  .description('Print the current LineageLens CLI config (~/.lineagelens/config.json)')
  .action(() => {
    configCmd();
  });

program.parse(process.argv);
