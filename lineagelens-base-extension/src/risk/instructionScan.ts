import * as fs from 'fs';
import * as path from 'path';
export interface InstructionFile {path: string; tool: string;}
const PATTERNS: { test: (p: string) => boolean; tool: string }[] = [
  { test: (p) => /(^|\/)\.cursorrules$/.test(p), tool: 'Cursor' },
  { test: (p) => /(^|\/)\.cursor\/rules\//.test(p), tool: 'Cursor' },
  { test: (p) => /(^|\/)\.windsurfrules$/.test(p), tool: 'Windsurf' },
  { test: (p) => /(^|\/)\.github\/copilot-instructions\.md$/.test(p), tool: 'GitHub Copilot' },
  { test: (p) => /(^|\/)\.github\/instructions\//.test(p), tool: 'GitHub Copilot' },
  { test: (p) => /(^|\/)\.continue\/config\.(json|ya?ml)$/.test(p), tool: 'Continue' },
  { test: (p) => /(^|\/)\.clinerules$/.test(p), tool: 'Cline' },
  { test: (p) => /(^|\/)CLAUDE\.md$/.test(p), tool: 'Claude Code' },
  { test: (p) => /(^|\/)AGENTS\.md$/.test(p), tool: 'AI agents' },
];
export function classifyInstructionFiles(paths: string[]): InstructionFile[] {const out: InstructionFile[] = []; for (const p of paths) {const normalized = p.replace(/\\/g, '/'); const match = PATTERNS.find((rule) => rule.test(normalized)); if (match) {out.push({ path: p, tool: match.tool });}} return out;}
const FIXED_CANDIDATES = ['.cursorrules', '.windsurfrules', '.github/copilot-instructions.md', '.continue/config.json', '.continue/config.yaml', '.continue/config.yml', '.clinerules', 'CLAUDE.md', 'AGENTS.md',];
const SCAN_DIRS = ['.cursor/rules', '.github/instructions'];
export function scanInstructionFiles(root: string): InstructionFile[] {
  const found: string[] = [];
  for (const rel of FIXED_CANDIDATES) {const abs = path.join(root, rel); try {if (fs.existsSync(abs) && fs.statSync(abs).isFile()) { found.push(abs); }} catch {}}
  for (const dir of SCAN_DIRS) {const abs = path.join(root, dir); try {if (fs.statSync(abs).isDirectory()) {for (const entry of fs.readdirSync(abs)) {found.push(path.join(abs, entry));}}} catch {}}
  return classifyInstructionFiles(found);
}
