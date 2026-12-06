# Offline / Air-Gapped Install

Every tagged release (`.github/workflows/release.yml`) bundles everything needed with zero runtime network dependencies:

- **Base VSIX** (`lineagelens-base-<ver>.vsix`): install offline with `code --install-extension <vsix>`.
- **Lite / Plus / Max `.zip` bundles**: contain full backend + proxy source, compose files, and quickstart scripts.
- **Standalone Verifier** (`lineagelens-verifier-<ver>.zip`): `pip install .` then `lineagelens-verify <capsule>.zip`.
- **Wheelhouse & SBOMs** (`lineagelens-wheelhouse-<ver>.zip`, `*.spdx.json`, `*.cdx.json`, `SHA256SUMS.txt`, SLSA attestations, optional `lineagelens-release-keys-<ver>.json`): `pip install --no-index --find-links wheelhouse/ -r requirements.txt` and `sha256sum -c SHA256SUMS.txt`.
- **Base Extension (`npm ci`):** offline-reproducible via `package-lock.json`.
- **Container images:** pull by `@sha256:<digest>`, `docker save postgres:16 neo4j:5 -o lineagelens-images.tar`, and `docker load -i lineagelens-images.tar`.
- **Continuity:** Perpetual licenses verify offline ([VENDOR_COVENANT.md](VENDOR_COVENANT.md)); PostgreSQL is the canonical ledger (Neo4j is optional/rebuildable and `/recall/preview` reports `coverageStatus: "unavailable"` when absent).
