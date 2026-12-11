'use strict';

/**
 * Zero-dependency secret redaction and local risk signal evaluation for
 * hook-captured prompts, snippets, and PR review analysis.
 */

const SECRET_PATTERNS = [
  /-----BEGIN (?:RSA |EC |DSA |OPENSSH |PGP )?PRIVATE KEY-----[\s\S]*?-----END (?:RSA |EC |DSA |OPENSSH |PGP )?PRIVATE KEY-----/g,
  /\bsk-ant-[A-Za-z0-9_-]{12,}\b/g,
  /\bsk-[A-Za-z0-9_-]{16,}\b/g,
  /\bAIza[0-9A-Za-z_-]{20,}\b/g,
  /\bya29\.[0-9A-Za-z_-]{20,}\b/g,
  /\bgh[pousr]_[A-Za-z0-9]{20,}\b/g,
  /\bgithub_pat_[A-Za-z0-9_]{20,}\b/g,
  /\bxox[baprs]-[A-Za-z0-9-]{10,}\b/g,
  /\bAKIA[0-9A-Z]{16}\b/g,
  /\bllk_[A-Za-z0-9_-]{12,}\b/g,
  /\bBearer\s+[A-Za-z0-9._-]{16,}\b/gi,
  /\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b/g,
];

/**
 * Replace obvious secret/token material with [REDACTED] so prompts stored in
 * git notes never leak credentials.
 * @param {string} text
 * @returns {string}
 */
function redactSecrets(text) {
  if (!text) return '';
  let out = String(text);
  for (const re of SECRET_PATTERNS) {
    out = out.replace(re, '[REDACTED]');
  }
  return out;
}

/**
 * Check if text contains an unredacted secret pattern.
 * @param {string} text
 * @returns {boolean}
 */
function containsSecret(text) {
  if (!text) return false;
  const s = String(text);
  return SECRET_PATTERNS.some((re) => {
    re.lastIndex = 0;
    return re.test(s);
  });
}

const RISK_RULES = [
  {
    id: 'secrets',
    severity: 'high',
    message: 'Appears to contain a hardcoded secret or token',
    test: (_path, code) => containsSecret(code),
  },
  {
    id: 'auth',
    severity: 'high',
    message: 'Authentication / session / authorization logic',
    pathRe: /(?:^|\/)(?:auth|session|login|jwt|oauth|rbac|permission)[^/]*$/i,
    codeRe: /\b(authenticate|authorize|jwt|bcrypt|passport|set-cookie|access[_-]?token|verify[_-]?token)\b/i,
  },
  {
    id: 'crypto',
    severity: 'high',
    message: 'Cryptographic primitive or key handling',
    codeRe: /\b(createcipher|createhash|crypto\.|hashlib|aes-|rsa|encrypt\(|decrypt\(|secretbox|pbkdf2)\b/i,
  },
  {
    id: 'shell',
    severity: 'high',
    message: 'Process / shell execution',
    codeRe: /\b(child_process|execSync|spawnSync|execFileSync|os\.system|subprocess\.(run|call|popen)|Runtime\.getRuntime)\b/i,
  },
  {
    id: 'eval',
    severity: 'high',
    message: 'Dynamic code execution (eval / new Function)',
    codeRe: /(\beval\s*\(|\bnew\s+Function\s*\(|\bexec\s*\()/,
  },
  {
    id: 'sql',
    severity: 'medium',
    message: 'Raw SQL query construction',
    codeRe: /\b(select\s+[\s\S]*\bfrom\b|insert\s+into|update\s+\w+\s+set|delete\s+from)\b/i,
  },
  {
    id: 'bypass',
    severity: 'medium',
    message: 'Disables or suppresses a security/lint check',
    codeRe: /\b(nosec|noqa|eslint-disable|@ts-ignore|InsecureSkipVerify|verify\s*=\s*False|rejectUnauthorized\s*:\s*false|NODE_TLS_REJECT_UNAUTHORIZED)\b/i,
  },
  {
    id: 'ci',
    severity: 'medium',
    message: 'CI/CD workflow configuration',
    pathRe: /(?:^|\/)(?:\.github\/workflows\/|\.gitlab-ci\.yml|Jenkinsfile|\.circleci\/)/i,
  },
  {
    id: 'deps',
    severity: 'medium',
    message: 'Dependency manifest or lockfile change',
    pathRe: /(?:^|\/)(?:package\.json|package-lock\.json|yarn\.lock|pnpm-lock\.yaml|requirements.*\.txt|pyproject\.toml|Cargo\.toml|go\.mod)$/i,
  },
];

const SEVERITY_RANK = { high: 3, medium: 2, low: 1 };

/**
 * Evaluate lightweight local risk signals for an AI-generated code change.
 * @param {string} filePath
 * @param {string} code
 * @returns {Array<{ id: string, severity: string, message: string }>}
 */
function evaluateLocalRisk(filePath, code) {
  const norm = String(filePath || '').replace(/\\/g, '/');
  const text = String(code || '');
  const hits = [];
  for (const rule of RISK_RULES) {
    const matched =
      (rule.test && rule.test(norm, text)) ||
      (rule.pathRe && rule.pathRe.test(norm)) ||
      (rule.codeRe && rule.codeRe.test(text));
    if (matched) {
      hits.push({ id: rule.id, severity: rule.severity, message: rule.message });
    }
  }
  return hits.sort((a, b) => SEVERITY_RANK[b.severity] - SEVERITY_RANK[a.severity] || a.id.localeCompare(b.id));
}

module.exports = { redactSecrets, containsSecret, evaluateLocalRisk };
