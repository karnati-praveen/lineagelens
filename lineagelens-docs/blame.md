# `lineagelens blame` & `report`

Per-line AI attribution on every tier (from local `refs/notes/agent-trace`, extension `captures.json`, agent-trace `.jsonl`, or backend API).

```bash
lineagelens blame src/users.py                               # hooks + git notes
lineagelens blame src/users.py --input captures.json         # local export
lineagelens report . --url https://ll.internal --token "$JWT" --workspace my-team --review-status unreviewed --category auth
lineagelens pr-review --base origin/main --head HEAD
```

- Flags: `-i/--input`, `-u/--url` (`LINEAGELENS_URL`), `-t/--token` (`LINEAGELENS_TOKEN`), `-w/--workspace` (`LINEAGELENS_WORKSPACE`), `--review-status <unreviewed|pending|reviewed>` (backend only), `--category <auth|secrets|sql|shell|dom|payments|eval|large-block>` (backend only), `--stats`, `--min-confidence <n>`, `--no-color`, `--md`, `--top <n>`, `--json`.
- `report` skips `node_modules`, `.git`, build outputs, binaries, and files >1 MB, and filters candidate files by recorded paths before attributing.
