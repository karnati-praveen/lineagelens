# lineagelens-verifier

Standalone offline verifier for a LineageLens **Evidence Capsule**. This is
the one artifact meant to outlive the company: it has no dependency on the
LineageLens backend, no database, no network call, no license check, and no
shared secret. Everything needed to verify a capsule travels *inside* the
capsule — the signed document, its content-addressed manifest, and a
snapshot of the signing-key registry at the time the capsule was built.

## Install

```sh
pip install .
```

Only third-party dependency: `cryptography` (for Ed25519 signature
verification). Everything else is Python stdlib (`json`, `hashlib`,
`zipfile`, `argparse`).

## Usage

```sh
# Authenticated verification: pin the vendor's release key registry
# (obtained out-of-band, e.g. from the signed release assets).
lineagelens-verify path/to/capsule.zip --trusted-keys release-key-registry.json
export LINEAGELENS_TRUSTED_KEYS=release-key-registry.json   # same, via env
lineagelens-verify path/to/capsule.zip --json

# Standalone AI-BOM (Ed25519 block only; the HMAC block needs the server secret)
lineagelens-verify path/to/aibom.json --aibom --trusted-keys release-key-registry.json
```

`--trusted-keys` accepts the release export (`{"schemaVersion", "keys": [...]}`),
a bare list of registry records, or a `{publicKeyId: publicKeyHex}` mapping.

**Integrity is not authenticity.** Anyone can mint a key, embed it in a
capsule's own `keyRegistry` and self-sign. Only an out-of-band anchor
establishes *who* signed. Without one the verifier still checks every
integrity property but answers `valid_unanchored` — never `valid` — and exits
`2` (`--allow-unanchored` turns that into `0` for local/dev use).

Exit codes: `0` = `valid` / `valid_with_redactions` (anchored); `2` = integrity
ok but unanchored; `1` = anything else — safe to use in a CI gate.

## What it checks

1. **Schema version** — refuses to guess at an unfamiliar `capsuleSchemaVersion`
   (`unsupported_schema`) rather than silently attempting a best-effort parse.
2. **Archive** — member-count and declared-size caps are enforced *before*
   anything is inflated; duplicate member names are rejected (two unzip tools
   could otherwise disagree on which copy is "the" file).
3. **Manifest** — recomputes the SHA-256 and size of every member and requires
   the archive and manifest to describe exactly the same set of files (extra,
   missing and modified members are all flagged).
4. **Signature** — verifies the Ed25519 signature over the canonical
   `capsule.json` content. With an anchor, the verifying key is the anchor's,
   never the capsule's embedded copy (`untrusted_key` if it is not anchored or
   the embedded copy disagrees).
5. **Key trust** — checks the signing key's status (valid / not-yet-valid /
   expired / compromised / retired) *at the capsule's own generation time*. The
   anchor is authoritative; the embedded registry may only make the verdict
   worse. A key whose status is `compromised` but has no timestamp is
   compromised for all time.
6. **Hash chain** — recomputes every active *and redacted* record's chain hash
   (redaction keeps `inserted_code` and the committed prompt digest) and the
   `prevHash` linkage. Deleted records cannot be recomputed, so they are
   trusted only through their lifecycle event.
7. **Lifecycle events** — the verifier checks each redaction/deletion event's
   Ed25519 signature itself (it never trusts the capsule's own
   `signatureValid` flag) and that the *signed statement* binds this exact
   record: subject id, workspace, chain hash, event type and content
   commitments. A genuine event cannot be replayed for another record.

Possible `status` values: `valid`, `valid_with_redactions`,
`valid_but_incomplete` (declared partial scope — date range / record subset —
whose chain is only verified within the records present), `valid_unanchored`,
`untrusted_key`, `unverifiable`, `tampered`, `unsupported_schema`,
`expired_or_compromised_key`.

### Known limits (stated, not hidden)

* The manifest is a content-address list, not a signature: it detects accident
  and unsynchronised edits, but an attacker who rewrites a vendored
  `verifier/` file *and* the manifest is only stopped by the signature over
  `capsule.json`. Do not run the vendored `verifier/` copy of an untrusted
  capsule; install the verifier from a source you trust.
* `generatedAt` / event `issued_at` are signer-asserted. A holder of a
  compromised key can backdate them; only an external timestamp/witness
  anchors time.

## Why the Ed25519/hash-chain logic is duplicated here

`app.core.attestation` and `app.services.integrity_service` on the backend
implement the same primitives. This package intentionally does **not**
import them — any dependency on the backend package tree would defeat the
point of a verifier that has to keep working after the backend is gone. The
backend's test suite includes a round-trip test
(`tests/test_capsule_verifier_roundtrip.py`) that builds a real capsule with
the backend and verifies it with this package, so the two independent
implementations are checked against each other on every test run.

## Scoped follow-ups (not built here)

- **WASM / browser build.** A Pyodide or Rust/Go port that runs a static
  verify page in-browser would add convenience, not a new trust guarantee
  over this CLI — the CLI is the primary, fully-built differentiator.
- **Frozen, reproducible single-binary.** Shipped today as a plain Python
  source package (verifiable via `pip install .` + a checksum of the
  sdist). A reproducible PyInstaller/static build is more CI investment than
  a solo maintainer should take on before it's asked for.
