# LineageLens Trust-Core Formal Proofs & Property-Based Verification

This directory contains machine-checked proofs, bounded/inductive SMT checks, exhaustive model checks, and Hypothesis property-based tests for the LineageLens trust core (`lineagelens-backend` and `lineagelens-verifier`).

Install the proof tooling alongside the dev dependencies:

```bash
pip install -r requirements-proofs.txt
```

Run the proof & regression suite and standalone CrossHair check from `lineagelens-backend/`:

```bash
python -m pytest -q tests/proofs/ tests/test_capsule_verifier_roundtrip.py
python -m crosshair check --report_all --per_condition_timeout=60 tests/proofs/crosshair_targets.py
```

---

## Cryptographic & System Assumptions

| ID | Assumption | Where used |
|---|---|---|
| **A1** | **SHA-256 collision resistance** — distinct canonical byte strings do not share a 256-bit digest. | Chain hash injectivity (`compute_record_hash`), prompt/content commitments, Merkle roots. |
| **A2** | **Ed25519 EUF-CMA** — without the 32-byte private key, an attacker cannot forge a valid signature over a new canonical JSON payload. | Capsule signatures, AI-BOM detached signatures, attestation statements, `RecordLifecycleEvent` tombstones/redactions. |
| **A3** | **Out-of-band trust anchor integrity** — the `trusted_keys` registry supplied to `lineagelens-verifier` was obtained independently of the untrusted capsule/AI-BOM. | `verify_capsule`, `verify_aibom`, `verify_key_trust`. |
| **A4** | **Unicode scalar domain (no lone surrogates) for JSON/PostgreSQL inputs** — JSON parsers join surrogate pairs and PostgreSQL rejects invalid UTF-8; SQLite can still store lone surrogates (documented counterexample **C2**). | `test_proof_canonicalization.py` theorem **T1**. |
| **M1–M4** | **PostgreSQL `READ COMMITTED` semantics** — uncommitted inserts invisible; sequence `id` assigned at `INSERT`; `SELECT ... FOR UPDATE` EvalPlanQual re-checks only already-locked rows; `pg_advisory_xact_lock(k)` blocks until commit/rollback. | `test_proof_chain_concurrency_model.py`. |
| **M5** | **SQLite single-writer lock** — `INSERT` acquires the DB write lock until commit, serialising appends. | `test_proof_chain_concurrency_model.py`. |

---

## Proved Invariants & Counterexamples

### 1. Canonicalisation & Signature Binding (`test_proof_canonicalization.py`)

| ID | Invariant / Counterexample | Method | Assumptions | Result |
|---|---|---|---|---|
| **T1** | `json.dumps(ensure_ascii=True)` per-code-point escape `E(cp)` matches `json.dumps(chr(cp))` for all `0..0x10FFFF` (`1,114,112` code points) and forms a **prefix code** over all `1,112,064` non-surrogate Unicode scalar values; the 8-key fixed template decodes uniquely via `json.loads` and is injective on normalized tuples `(uuid, workspace_id, file_path, inserted_code or "", model_name or "", prompt_sha256 or "", timestamp_iso, prev_hash or "")`. | Exhaustive enumeration + Hypothesis (`max_examples=500`, including delimiter-smuggling examples) | **A1**, **A4** | **Proved** (prefix code exhaustive; template + non-collision checked) |
| **—** | Backend `compute_record_hash` and verifier `_compute_record_hash` are byte-identical across all `str` inputs (including lone surrogates); backend-signed canonical JSON verifies under `lineagelens_verifier.verify.verify_signature` before and after `json.loads(json.dumps(doc))`. | Hypothesis (`max_examples=600` / `300`) | **A2** | **Pass** |
| **—** | Ed25519 attestation round-trip binds every leaf path (`_mutate_leaf`), detects extra/missing fields, and rejects flipped signatures. | Hypothesis (`max_examples=200`) | **A2** | **Pass** |
| **C1** | `None` and `""` normalize to the same hash input for `inserted_code`, `model_name`, `prompt_sha256`, `prev_hash` (by design for tombstones). | Concrete check | — | **Documented & asserted** |
| **C2** | Lone surrogates break prefix-freeness (`E(0xD83D) + E(0xDE00) == E(0x1F600)`), so `"\ud83d\ude00"` and `"\U0001f600"` collide. | Concrete counterexample | — | **Documented & asserted** |
| **C3** | Python-type erasure in canonical JSON: `{1: "a"}` ~ `{"1": "a"}`, `(1, 2)` ~ `[1, 2]`, `datetime` ~ `str(dt)`. Mitigated in `capsule_service` by signing after JSON round-trip. | Concrete counterexample | — | **Documented & asserted** |

### 2. Hash-Chain Walk Control Flow (`test_proof_chain_logic.py`)

| ID | Invariant / Counterexample | Method | Assumptions | Result |
|---|---|---|---|---|
| **P1** | `verify_chain_rows` returns `None` (`ok=True`) iff every row is consistent with its actual predecessor, and otherwise returns the **least** inconsistent index. | Z3 SMT (unrolled `n=1..6`, uninterpreted injective `H` with left inverses `Hf`, `Hp`) + Z3 inductive step (`n` unbounded) | **A1** (injective `H`) | **Proved (`unsat`)** |
| **P2** | Mutating any hashed field of an active or redacted row (`record_hash` fixed) causes failure at index `<= k`. | Z3 SMT (`n=1..6`) + non-vacuity check (dropping injectivity yields `sat`) | **A1** | **Proved (`unsat`)** |
| **P3** | Rewriting the stored `record_hash` of any non-final row, or any active/redacted final row, is detected at index `<= k + 1`. | Z3 SMT (`n=1..6`) + Z3 inductive step | **A1** | **Proved (`unsat`)** |
| **—** | Real `verify_chain_rows` matches independent `_spec_first_inconsistent` under random single-row corruption (`file_path`, `code`, `model`, `record_hash`, `prev_hash`, `state`) and arbitrary `lifecycle_valid`. | Differential Hypothesis (`max_examples=400`, free-term injective hash `_free_hash`) | — | **Pass** |
| **P4** | Truncating the **tail** of a valid chain leaves a valid prefix (undetectable by the chain walk alone; requires external witness / RFC 3161 TSA). Non-final deletions are caught. | Concrete counterexample | — | **Documented & asserted** |

### 3. Concurrent Ingest Interleaving Model (`test_proof_chain_concurrency_model.py`)

| Protocol | Claim | Method | Assumptions | Result |
|---|---|---|---|---|
| **P_CURRENT** (`INSERT`, then `SELECT tail FOR UPDATE`) | Concurrent `READ COMMITTED` transactions can read the same tail before blocking and **fork** the chain (both genesis and mid-chain). | Exhaustive DFS state-space exploration (`k=2`) | **M1–M3** | **Refuted (counterexample trace found)** |
| **P_LOCK_AFTER** (`INSERT`, then `adv_lock`, then `snap_tail`) | Taking an advisory lock *after* `INSERT` still permits `id` order != commit order, breaking the chain. | Exhaustive DFS state-space exploration (`k=2`) | **M1–M4** | **Refuted (counterexample trace found)** |
| **P_LOCK_FIRST** (`adv_lock`, then `INSERT`, then `snap_tail`) | Acquiring `pg_advisory_xact_lock` *before* `INSERT` (`integrity_service.acquire_chain_lock`) never forks for any interleaving. | Exhaustive DFS state-space exploration (`k=1, 2, 3`, seeded & unseeded) | **M1–M4** | **Proved (0 counterexamples across all final states)** |
| **SQLite writer** | Single-writer write lock at `INSERT` serialises appends equivalently to `P_LOCK_FIRST`. | Model correspondence | **M5** | **Documented & checked** |

### 4. `ProvenanceRecord` Field Coverage (`test_proof_field_coverage.py`)

| Category | Columns / Check | Method | Result |
|---|---|---|---|
| **Schema partition** | Every column of `ProvenanceRecord.__table__.columns` is classified into `HASHED`, `COMMITTED`, or `UNPROTECTED` (disjoint, exhaustive); `compute_record_hash` parameters match `HASHED`. | Exhaustive schema introspection | **Pass** |
| **HASHED** | Mutating any of `uuid`, `workspace_id`, `file_path`, `inserted_code`, `model_name`, `timestamp_iso`, `prompt_sha256` breaks `verify_chain_rows` at index `0`. | Hypothesis (`max_examples=200`) | **Pass** |
| **COMMITTED** | Modifying `prompt_messages` or `content_sha256` away from their commitments fails `verify_chain_rows`. | Concrete checks | **Pass** |
| **UNPROTECTED** | Counterexample: `risk_score`, `provenance_payload`, `user_id`, `raw_model_response`, etc. are not covered by v1 `compute_record_hash` and can be altered without breaking `/integrity/verify`. | End-to-end DB counterexample | **Documented & asserted** |

### 5. Merkle Roots, Capsule Manifests & Key-Trust Logic (`test_proof_merkle_manifest_keys.py`, `crosshair_targets.py`)

| Target | Invariant / Counterexample | Method | Assumptions | Result |
|---|---|---|---|---|
| **C4 (`compute_merkle_root`, `compute_periodic_root`)** | Odd-node duplication makes `[a, b, c]` and `[a, b, c, c]` collide (CVE-2012-2459 class); both implementations raise `ValueError` on duplicate leaves, restoring injectivity on distinct-leaf lists. | Concrete counterexample + Hypothesis (`max_examples=300`) | **A1** | **Pass** |
| **`diff_manifest`** | Returns `[]` iff archive members and manifest entries match in exact path set, SHA-256 digest, and byte size. | Exhaustive finite domain (`1,825` pairs) + Z3 SMT (`na, nm <= 3`, unbounded values) + CrossHair (`manifest_ok_iff_exact_match`, `timeout=25s/60s`) + Hypothesis zip add/remove/modify/resize (`max_examples=150`) | **A1** (for `verify_manifest`) | **Proved** (Exhaustive + Z3 `unsat`; CrossHair: no counterexample within budget) |
| **`evaluate_key_status`** | Precedence `retired > compromised > not_yet_valid > expired > valid`, closed `[valid_from, valid_until]`, fail-closed when `status == "compromised"` and `compromised_at is None`, and **exact parity** between backend `app.core.attestation.evaluate_key_status` and `lineagelens_verifier.verify.evaluate_key_status`. | CrossHair (`key_status_matches_spec`, `key_status_backend_equals_verifier`) + Exhaustive over all `2,000` order-type patterns (`{None,0,1,2,3}`) + boundary unit tests | — | **Proved (`Confirmed over all paths` in CrossHair; `2,000/2,000` exhaustive)** |

### 6. Bug-History Property & Regression Suites

- **`test_bughistory_properties.py`**: Hypothesis PBT and DB integration checks guarding historical fixes (`2805678` prompt commitment, scrub completeness, crypto-shredding key deletion, decompression caps, `generatedAt` missing/non-string handling, trust-anchor equality; `3a995fc` validly scrubbed chains & AI-BOM digest retention & Ed25519 bit-flip sensitivity; `91d6c35` retention windows & idempotency; `c392264`/`116c4e9`/`d7068ed` single/bulk tombstones).
- **`test_regress_lifecycle_and_bulk.py`**: Regression tests for `POST /bulk/delete` signed tombstones, CSV formula-injection neutralisation (`=+-@\t\r`), forged-tombstone rejection without signing key, redacted record hash recomputation, and final deleted record `record_hash` protection.
- **`test_regress_tsa_attestation.py`**: Regression tests for RFC 3161 `/integrity/notarize` (granted vs rejected `PKIStatus`, fail-closed when `TSA_URL` unset, `require_non_solo` + `require_plan("plus")` gating), DB-registry-aware `/attestations/{ref}/verify` revocations, key-status naive datetime & missing `compromised_at` handling, and AI-BOM verification / key-id lookup.
- **`test_roundtrip_trust.py`**: End-to-end backend-to-`lineagelens-verifier` checks covering deleted/redacted capsules, unanchored vs anchored (`STATUS_VALID_UNANCHORED` / `STATUS_UNTRUSTED_KEY`), `STATUS_VALID_BUT_INCOMPLETE` for date-scoped capsules, non-str dict keys surviving signature verification, and offline `verify_aibom`.
