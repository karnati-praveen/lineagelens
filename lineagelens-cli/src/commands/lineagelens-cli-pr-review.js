'use strict';

/**
 * `lineagelens pr-review` — Pull Request AI provenance & unreviewed-AI-code check.
 *
 * Reads Agent Trace entries from `git notes` (refs/notes/agent-trace), aligns
 * them with `git diff --unified=0 <base>...<head>`, checks human review
 * signals (commit trailers, note metadata, GitHub PR approvals), and outputs
 * or posts a crisp PR comment showing:
 *   - Which lines AI wrote
 *   - From which model, tool, and prompt
 *   - Which of those AI lines have NOT been reviewed by a human yet
 */

const fs = require('node:fs');
const path = require('node:path');
const {
  DEFAULT_NOTES_REF,
  tryGit,
  findGitContext,
  readNotesDocs,
  readCommitReviewTrailers,
  parseJsonlDocs,
  parseUnifiedZeroDiff,
} = require('../git/lineagelens-cli-git-notes');
const { evaluateLocalRisk } = require('../utils/lineagelens-cli-redact');
const { isJsonMode, out, err } = require('../utils/lineagelens-cli-output');

const COMMENT_MARKER = '<!-- lineagelens-pr-review -->';

function normRel(p) {
  return String(p || '').replace(/\\/g, '/').replace(/^\.\//, '');
}

/**
 * Match a trace doc to a changed file path in the PR.
 */
function docMatchesFile(doc, filePath) {
  const target = normRel(filePath).toLowerCase();
  const base = path.posix.basename(target);
  for (const f of doc.files || []) {
    const p = normRel(f.path).toLowerCase();
    if (!p) continue;
    if (p === target || p.endsWith('/' + target) || target.endsWith('/' + p)) return true;
    if (path.posix.basename(p) === base && target.split('/').length === 1) return true;
  }
  return false;
}

/**
 * Determine which line numbers from `addedLines: Map<lineNo, text>` a trace doc
 * covers, using exact range overlap first and normalized line-content matching
 * as fallback (in case subsequent edits shifted lines).
 *
 * @param {object} doc
 * @param {Map<number, string>} addedLines
 * @returns {number[]}
 */
function matchDocLines(doc, addedLines) {
  const matched = new Set();
  const meta = doc.metadata || {};
  const fullCode = meta['lineagelens.insertedCode'] || '';
  const codeLines = fullCode
    ? fullCode.split(/\r?\n/).map((l) => l.replace(/\s+/g, ' ').trim()).filter((l) => l.length >= 6)
    : [];
  const codeSet = new Set(codeLines);

  for (const f of doc.files || []) {
    for (const conv of f.conversations || []) {
      for (const r of conv.ranges || []) {
        if (typeof r.start_line === 'number' && typeof r.end_line === 'number') {
          for (let ln = r.start_line; ln <= r.end_line; ln++) {
            if (addedLines.has(ln)) {
              const lineText = addedLines.get(ln).replace(/\s+/g, ' ').trim();
              // If we have stored snippet lines and this line is non-trivial, verify or accept range match.
              if (codeSet.size === 0 || lineText.length < 6 || codeSet.has(lineText)) {
                matched.add(ln);
              }
            }
          }
        }
      }
    }
  }

  // Fallback: if lines shifted inside the PR, match significant added lines against stored code.
  if (matched.size === 0 && codeSet.size > 0) {
    for (const [ln, text] of addedLines.entries()) {
      const norm = text.replace(/\s+/g, ' ').trim();
      if (norm.length >= 8 && codeSet.has(norm)) {
        matched.add(ln);
      }
    }
  }

  return [...matched].sort((a, b) => a - b);
}

/**
 * Group sorted line numbers into compact range strings like "12-18, 24".
 */
function formatLineRanges(lineNums) {
  if (!lineNums || lineNums.length === 0) return '—';
  const sorted = [...new Set(lineNums)].sort((a, b) => a - b);
  const ranges = [];
  let start = sorted[0];
  let prev = sorted[0];
  for (let i = 1; i < sorted.length; i++) {
    if (sorted[i] === prev + 1) {
      prev = sorted[i];
    } else {
      ranges.push(start === prev ? `${start}` : `${start}-${prev}`);
      start = prev = sorted[i];
    }
  }
  ranges.push(start === prev ? `${start}` : `${start}-${prev}`);
  return ranges.join(', ');
}

/**
 * Query GitHub API for PR approvals when running inside GitHub Actions.
 */
async function fetchGitHubPrApprovals({ repo, prNumber, token, headSha }) {
  if (!repo || !prNumber || !token) return { approvedBy: [] };
  const url = `https://api.github.com/repos/${repo}/pulls/${prNumber}/reviews?per_page=100`;
  try {
    const resp = await fetch(url, {
      headers: {
        'Accept': 'application/vnd.github+json',
        'Authorization': `Bearer ${token}`,
        'X-GitHub-Api-Version': '2022-11-28',
      },
    });
    if (!resp.ok) return { approvedBy: [] };
    const reviews = await resp.json();
    if (!Array.isArray(reviews)) return { approvedBy: [] };

    // Keep latest state per reviewer login.
    const latestByUser = new Map();
    for (const rev of reviews) {
      const login = rev?.user?.login;
      if (!login) continue;
      latestByUser.set(login, rev);
    }
    const approvedBy = [];
    for (const [login, rev] of latestByUser.entries()) {
      if (rev.state === 'APPROVED' && (!headSha || !rev.commit_id || rev.commit_id === headSha)) {
        approvedBy.push(`@${login}`);
      }
    }
    return { approvedBy };
  } catch {
    return { approvedBy: [] };
  }
}

/**
 * Post or update the PR review comment on GitHub (idempotent via COMMENT_MARKER).
 */
async function upsertGitHubPrComment({ repo, prNumber, token, body }) {
  const headers = {
    'Accept': 'application/vnd.github+json',
    'Authorization': `Bearer ${token}`,
    'Content-Type': 'application/json',
    'X-GitHub-Api-Version': '2022-11-28',
  };
  const listUrl = `https://api.github.com/repos/${repo}/issues/${prNumber}/comments?per_page=100`;
  const listResp = await fetch(listUrl, { headers });
  let existingId = null;
  if (listResp.ok) {
    const comments = await listResp.json();
    if (Array.isArray(comments)) {
      const match = comments.find((c) => typeof c.body === 'string' && c.body.includes(COMMENT_MARKER));
      if (match) existingId = match.id;
    }
  }

  if (existingId) {
    const patchUrl = `https://api.github.com/repos/${repo}/issues/comments/${existingId}`;
    const r = await fetch(patchUrl, { method: 'PATCH', headers, body: JSON.stringify({ body }) });
    if (!r.ok) throw new Error(`Failed to update PR comment: HTTP ${r.status}`);
    return { action: 'updated', commentId: existingId };
  }

  const createUrl = `https://api.github.com/repos/${repo}/issues/${prNumber}/comments`;
  const r = await fetch(createUrl, { method: 'POST', headers, body: JSON.stringify({ body }) });
  if (!r.ok) throw new Error(`Failed to post PR comment: HTTP ${r.status}`);
  const created = await r.json();
  return { action: 'created', commentId: created.id };
}

/**
 * Pure PR analysis engine: combines parsed diff files, Agent Trace docs, and
 * human review signals into a structured review report.
 */
function analyzePrProvenance({ diffFiles, docs, reviewTrailers = new Map(), prApprovedBy = [] }) {
  const fileReports = [];
  let totalAddedLines = 0;
  let totalAiLines = 0;
  let totalUnreviewedAiLines = 0;
  let totalHighRiskUnreviewed = 0;
  const byModel = new Map();

  for (const df of diffFiles) {
    totalAddedLines += df.addedLines.size;
    const fileDocs = docs.filter((d) => docMatchesFile(d, df.filePath));
    if (fileDocs.length === 0) continue;

    // Map each added line to its latest matching trace doc + review state.
    const lineAttribution = new Map();
    const sortedDocs = fileDocs.slice().sort((a, b) =>
      String(a.timestamp || '').localeCompare(String(b.timestamp || '')),
    );

    for (const doc of sortedDocs) {
      const lines = matchDocLines(doc, df.addedLines);
      if (lines.length === 0) continue;

      const meta = doc.metadata || {};
      const commitSha = doc?.vcs?.revision || null;
      const trailerReviewers = commitSha ? (reviewTrailers.get(commitSha) || []) : [];
      const isReviewed =
        meta['lineagelens.reviewed'] === true ||
        trailerReviewers.length > 0 ||
        prApprovedBy.length > 0;
      const reviewedBy = meta['lineagelens.reviewedBy']
        ? [meta['lineagelens.reviewedBy']]
        : trailerReviewers.length > 0
          ? trailerReviewers
          : prApprovedBy;

      const conv = doc.files?.[0]?.conversations?.[0];
      const model = conv?.contributor?.model_id || 'unknown-ai';
      const tool = doc.tool?.name || meta['lineagelens.tool']?.name || 'ai-hook';
      const prompt = meta['lineagelens.promptSummary'] || null;
      const snippet = lines.map((ln) => df.addedLines.get(ln)).join('\n');
      const riskSignals = Array.isArray(meta['lineagelens.riskSignals']) && meta['lineagelens.riskSignals'].length > 0
        ? meta['lineagelens.riskSignals']
        : evaluateLocalRisk(df.filePath, snippet);

      for (const ln of lines) {
        lineAttribution.set(ln, {
          docId: doc.id,
          model,
          tool,
          prompt,
          isReviewed,
          reviewedBy,
          riskSignals,
        });
      }
    }

    if (lineAttribution.size === 0) continue;

    const aiLines = [...lineAttribution.keys()].sort((a, b) => a - b);
    const unreviewedLines = aiLines.filter((ln) => !lineAttribution.get(ln).isReviewed);
    const highRiskSignals = new Map();
    const prompts = [];
    const seenPrompts = new Set();
    const models = new Set();

    for (const ln of aiLines) {
      const info = lineAttribution.get(ln);
      models.add(`${info.model} (${info.tool})`);
      byModel.set(info.model, (byModel.get(info.model) || 0) + 1);
      if (info.prompt && !seenPrompts.has(info.prompt)) {
        seenPrompts.add(info.prompt);
        prompts.push({ model: info.model, tool: info.tool, prompt: info.prompt });
      }
      if (!info.isReviewed) {
        for (const sig of info.riskSignals) {
          highRiskSignals.set(sig.id, sig);
        }
      }
    }

    const signalsArr = [...highRiskSignals.values()];
    const hasHighRisk = signalsArr.some((s) => s.severity === 'high');
    if (hasHighRisk && unreviewedLines.length > 0) {
      totalHighRiskUnreviewed += unreviewedLines.length;
    }

    totalAiLines += aiLines.length;
    totalUnreviewedAiLines += unreviewedLines.length;

    fileReports.push({
      filePath: df.filePath,
      addedLinesCount: df.addedLines.size,
      aiLines,
      unreviewedLines,
      reviewedLinesCount: aiLines.length - unreviewedLines.length,
      models: [...models],
      prompts,
      riskSignals: signalsArr,
      hasHighRisk,
    });
  }

  // Sort highest risk + most unreviewed lines first.
  fileReports.sort((a, b) =>
    Number(b.hasHighRisk) - Number(a.hasHighRisk) ||
    b.unreviewedLines.length - a.unreviewedLines.length ||
    b.aiLines.length - a.aiLines.length,
  );

  return {
    totalAddedLines,
    totalAiLines,
    totalUnreviewedAiLines,
    totalHighRiskUnreviewed,
    aiPercent: totalAddedLines > 0 ? Math.round((totalAiLines / totalAddedLines) * 1000) / 10 : 0,
    byModel: [...byModel.entries()].map(([model, lines]) => ({ model, lines })).sort((a, b) => b.lines - a.lines),
    prApprovedBy,
    files: fileReports,
  };
}

/**
 * Render the Markdown PR comment.
 */
function renderPrComment(summary) {
  const lines = [COMMENT_MARKER, '## LineageLens AI Provenance Review', ''];

  if (summary.totalAiLines === 0) {
    lines.push(
      `No AI-attributed lines detected across **${summary.totalAddedLines}** added line(s) in this PR.`,
      '',
      '---',
      '*Powered by [LineageLens](https://github.com/karnati-praveen/lineagelens) — agent hooks + git notes.*',
    );
    return lines.join('\n');
  }

  const reviewBadge = summary.totalUnreviewedAiLines === 0
    ? `All **${summary.totalAiLines}** AI-generated lines have been human-reviewed` +
      (summary.prApprovedBy.length > 0 ? ` (${summary.prApprovedBy.join(', ')})` : '')
    : `**${summary.totalUnreviewedAiLines} of ${summary.totalAiLines}** AI-generated line(s) are **unreviewed**`;

  lines.push(
    `**${summary.totalAiLines}/${summary.totalAddedLines} added lines (${summary.aiPercent}%)** were written by AI. ${reviewBadge}.`,
    '',
  );

  if (summary.totalHighRiskUnreviewed > 0) {
    lines.push(
      `> [!WARNING]`,
      `> **${summary.totalHighRiskUnreviewed} unreviewed AI line(s)** touch high-risk areas (auth, secrets, crypto, shell, or eval). Review these carefully before merging.`,
      '',
    );
  }

  lines.push('| File | AI Lines | Unreviewed | Model / Tool | Risk Signals |');
  lines.push('|---|---|---|---|---|');
  for (const f of summary.files) {
    const aiRange = `${f.aiLines.length} (L${formatLineRanges(f.aiLines)})`;
    const unrev = f.unreviewedLines.length === 0
      ? 'Reviewed'
      : `**${f.unreviewedLines.length}** (L${formatLineRanges(f.unreviewedLines)})`;
    const models = f.models.join(', ');
    const risks = f.riskSignals.length > 0
      ? f.riskSignals.map((s) => `\`${s.id}\` (${s.severity})`).join(', ')
      : '—';
    lines.push(`| \`${f.filePath}\` | ${aiRange} | ${unrev} | ${models} | ${risks} |`);
  }

  const filesWithPrompts = summary.files.filter((f) => f.prompts.length > 0);
  if (filesWithPrompts.length > 0) {
    lines.push('', '<details><summary>Prompts that generated this code</summary>', '');
    for (const f of filesWithPrompts) {
      lines.push(`**\`${f.filePath}\`**`);
      for (const p of f.prompts) {
        lines.push(`- **${p.model}** (${p.tool}): \`${p.prompt.replace(/`/g, "'")}\``);
      }
      lines.push('');
    }
    lines.push('</details>');
  }

  lines.push('', '---', '*Powered by [LineageLens](https://github.com/karnati-praveen/lineagelens) — agent hooks + git notes.*');
  return lines.join('\n');
}

/**
 * Execute `lineagelens pr-review`.
 */
async function prReviewCmd(opts = {}) {
  const ctx = findGitContext(opts.cwd || process.cwd());
  if (!ctx) {
    err('Not inside a git repository.');
    process.exit(1);
  }

  const base = opts.base || process.env.GITHUB_BASE_REF || 'origin/main';
  const head = opts.head || 'HEAD';
  const ref = opts.notesRef || DEFAULT_NOTES_REF;

  const resolvedBase = (tryGit(ctx.repoRoot, ['rev-parse', base]) || '').trim()
    || (tryGit(ctx.repoRoot, ['rev-parse', 'HEAD~1']) || '').trim();
  const resolvedHead = (tryGit(ctx.repoRoot, ['rev-parse', head]) || 'HEAD').trim();

  if (!resolvedBase) {
    err(`Could not resolve base ref "${base}". Pass --base <ref>.`);
    process.exit(1);
  }

  const diffRaw = tryGit(ctx.repoRoot, ['diff', '--unified=0', `${resolvedBase}...${resolvedHead}`])
    || tryGit(ctx.repoRoot, ['diff', '--unified=0', resolvedBase, resolvedHead])
    || '';
  const diffFiles = parseUnifiedZeroDiff(diffRaw);

  let docs = [];
  if (opts.input) {
    if (!fs.existsSync(opts.input)) {
      err(`Records file not found: ${opts.input}`);
      process.exit(1);
    }
    docs = parseJsonlDocs(fs.readFileSync(opts.input, 'utf8'));
  } else {
    docs = readNotesDocs(ctx.repoRoot, { ref, rangeSpec: `${resolvedBase}..${resolvedHead}` });
  }

  const reviewTrailers = readCommitReviewTrailers(ctx.repoRoot, `${resolvedBase}..${resolvedHead}`);
  const token = opts.githubToken || process.env.GITHUB_TOKEN || '';
  const repo = opts.repo || process.env.GITHUB_REPOSITORY || '';
  const prNumber = opts.pr || process.env.PR_NUMBER || '';

  let prApprovedBy = [];
  if (opts.reviewed) {
    prApprovedBy = ['manual-flag'];
  } else if (token && repo && prNumber) {
    const gh = await fetchGitHubPrApprovals({ repo, prNumber, token, headSha: resolvedHead });
    prApprovedBy = gh.approvedBy;
  }

  const summary = analyzePrProvenance({ diffFiles, docs, reviewTrailers, prApprovedBy });
  const markdown = renderPrComment(summary);

  let commentResult = null;
  if (opts.comment) {
    if (!token || !repo || !prNumber) {
      err('Cannot post PR comment: GITHUB_TOKEN, GITHUB_REPOSITORY, and --pr are required.');
      process.exit(1);
    }
    commentResult = await upsertGitHubPrComment({ repo, prNumber, token, body: markdown });
  }

  if (isJsonMode()) {
    out({ base: resolvedBase, head: resolvedHead, summary, commentResult });
  } else {
    out(markdown);
  }

  if (opts.failOnUnreviewed && summary.totalUnreviewedAiLines > 0) {
    process.exitCode = 1;
  }
  if (opts.failOnHighRisk && summary.totalHighRiskUnreviewed > 0) {
    process.exitCode = 1;
  }
}

module.exports = {
  prReviewCmd,
  analyzePrProvenance,
  renderPrComment,
  matchDocLines,
  formatLineRanges,
  COMMENT_MARKER,
};
