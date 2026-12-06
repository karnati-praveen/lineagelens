import { execFile } from 'child_process';
import { promisify } from 'util';
const execFileAsync = promisify(execFile);
export interface GitContext {available: boolean; branch: string | null; commit: string | null; dirty: boolean | null;}
export const GIT_UNAVAILABLE: GitContext = {available: false, branch: null, commit: null, dirty: null,};
export type GitRunner = (args: string[]) => Promise<string>;
function defaultRunner(cwd: string): GitRunner {return async (args) => (await execFileAsync('git', args, { cwd, windowsHide: true })).stdout;}
export function parseGitContext(branchOut: string, commitOut: string, statusOut: string): GitContext {const branch = branchOut.trim(); const commit = commitOut.trim(); return {available: true, branch: branch || null, commit: commit || null, dirty: statusOut.trim().length > 0,};}
export function parsePorcelainV2Branch(output: string): GitContext {
  let branch: string | null = null;
  let commit: string | null = null;
  let dirty = false;
  for (const rawLine of output.split(/\r?\n/)) {
    if (!rawLine) { continue; }
    if (rawLine.startsWith('# branch.oid ')) {
      const oid = rawLine.slice('# branch.oid '.length).trim();
      commit = oid && oid !== '(initial)' ? oid : null;
    } else if (rawLine.startsWith('# branch.head ')) {
      const head = rawLine.slice('# branch.head '.length).trim();
      branch = !head ? null : head === '(detached)' ? 'HEAD' : head;
    } else if (!rawLine.startsWith('#')) {
      dirty = true;
    }
  }
  return { available: true, branch, commit, dirty };
}
export async function captureGitContext(
  cwd: string,
  run?: GitRunner,
): Promise<GitContext> {
  try {
    if (run) {const [branch, commit, status] = await Promise.all([run(['rev-parse', '--abbrev-ref', 'HEAD']), run(['rev-parse', 'HEAD']), run(['status', '--porcelain']),]); return parseGitContext(branch, commit, status);}
    const out = (await execFileAsync('git', ['status', '--porcelain=v2', '--branch'], { cwd, windowsHide: true },)).stdout;
    return parsePorcelainV2Branch(out);
  } catch {
    return GIT_UNAVAILABLE;
  }
}
