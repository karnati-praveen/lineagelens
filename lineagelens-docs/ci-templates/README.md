# LineageLens CI Workflow Templates

Drop-in GitHub Actions workflows for repositories monitored by a self-hosted LineageLens Plus or Max backend.

> These are **customer templates** — copy the workflow(s) you want into your repository's `.github/workflows/` directory (and any matching helper scripts into `.github/scripts/`). They are kept here rather than in LineageLens's own `.github/workflows/` so they don't run against LineageLens's own PRs without a configured backend.

## Configuration (consistent across all templates)

In your repository **Settings → Secrets and variables → Actions**:

- **Variable:** `LINEAGELENS_BACKEND_URL` — base URL of your LineageLens backend (e.g. `https://lineagelens.example.com`)
- **Secret:** `LINEAGELENS_API_KEY` — API key minted in the LineageLens dashboard (`llk_...`, with `read` / `write` scope as needed) or a bearer token
- **Variable (optional, `provenance-review.yml`):** `LINEAGELENS_WORKSPACE_ID` — workspace slug to scope file searches
- **Variable (optional, `pr-policy-check.yml`):** `LINEAGELENS_FAIL_ON_VIOLATION` — set to `"true"` to fail the job on high-risk violations

## Zero-backend template (Hooks + `git notes`)

| Workflow | Script dependency | What it does |
|---|---|---|
| [`lineagelens-pr-review.yml`](lineagelens-pr-review.yml) | *(none — uses `GITHUB_TOKEN` only)* | Reads `refs/notes/agent-trace` from git notes and comments on PRs with AI-generated lines, prompts, risk signals, and **unreviewed AI code** |

It is a two-line workflow around the `karnati-praveen/lineagelens/lineagelens-cli@v2` Action. `lineagelens init` installs it for you along with the agent hooks. Fork PRs, whose token cannot comment, still get the report in the job summary.

## Templates (Plus / Max backend)

| Workflow | Script dependency | What it does |
|---|---|---|
| [`lineagelens-annotate.yml`](lineagelens-annotate.yml) | [`scripts/lineagelens-annotate.mjs`](scripts/lineagelens-annotate.mjs) | Posts a PR comment summarizing AI-generated blocks found in changed files |
| [`lineagelens-risk-check.yml`](lineagelens-risk-check.yml) | *(none)* | Scans changed source files via `POST /github/check` and comments max risk score |
| [`pr-policy-check.yml`](pr-policy-check.yml) | *(none)* | Checks `/diff/file/{path}` for risk ≥ 80, creates a GitHub Check Run with file/line annotations, and comments on the PR |
| [`provenance-review.yml`](provenance-review.yml) | [`scripts/provenance_pr_review.py`](scripts/provenance_pr_review.py) | Matches PR diffs to provenance UUIDs / file search and posts prompt + lineage excerpts |

## Installation in your repository

```bash
mkdir -p .github/workflows .github/scripts
cp lineagelens-docs/ci-templates/*.yml .github/workflows/
cp lineagelens-docs/ci-templates/scripts/* .github/scripts/
```
