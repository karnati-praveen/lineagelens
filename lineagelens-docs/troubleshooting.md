# Troubleshooting

| Symptom | Fix |
|---|---|
| `400 Unknown provider path` on Codex | Set `OPENAI_BASE_URL=http://localhost:8788/v1` (include `/v1`). |
| Proxy exits on `0.0.0.0` | Ensure `PROXY_CONNECT_TOKEN` is set if using the `:8789` CONNECT tunnel; `:8788` reverse proxy works without it. |
| Backend redirects everything to `/setup` | Complete initial admin creation at `http://localhost:8787/setup` (or `POST /setup`). |
| Extension stays on `LL: Easy` | Verify proxy `/proxy-health` responds on `:8788`; extension polls every 30 s. |
| `alembic upgrade head` fails on missing `JWT_SECRET_KEY` | Export `JWT_SECRET_KEY` and `JWT_REFRESH_SECRET_KEY` (32+ chars) before running Alembic. |
| `lineagelens pr-review` finds no AI lines | Confirm `post-commit` hook ran (`git notes --ref=refs/notes/agent-trace list`) and notes were pushed (`git push origin refs/notes/agent-trace`). |
| `lineagelens-verify` returns `valid_unanchored` | Pass `--trusted-keys <key-registry.json>` from `lineagelens-scripts/export_key_registry.py`. |
