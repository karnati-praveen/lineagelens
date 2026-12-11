"""Canonicalisation of the chain hash: injectivity proof + parity with the verifier.

THEOREM (T1). For strings made of Unicode scalar values (no lone surrogates),
`compute_record_hash`'s input encoding is injective on the normalised tuple
(uuid, workspace_id, file_path, inserted_code or "", model_name or "",
 prompt_sha256 or "", timestamp_iso, prev_hash or "").

PROOF SKETCH (machine-checked below, exhaustively over the finite alphabet):
  1. json.dumps(dict, sort_keys=True) of a dict with these 8 fixed keys is the
     fixed template  {"file_path": <S>, "inserted_code": <S>, ..., "workspace_id": <S>}
     where each <S> is a quoted JSON string (checked by PBT against the template).
  2. A quoted JSON string is  '"' + E(c1) + E(c2) + ... + '"'  where E is the
     per-code-point escape of `ensure_ascii=True`. E is verified against
     json.dumps for EVERY code point 0..0x10FFFF, and the code {E(c)} over all
     non-surrogate code points is verified to be a PREFIX CODE (no code word is
     a prefix of another; all are distinct). A prefix code is uniquely
     decodable, so the body determines (c1..cn); the closing quote (never part
     of an escape: `"` is always `\\"` inside a body) delimits the field.
  3. The 8 key names are constants, so field boundaries are fixed: the whole
     string determines each field. QED. Collision resistance of SHA-256 then
     makes the chain hash injective (assumption A1).

Counterexamples found while proving this (both asserted below as facts):
  C1  None and "" collide for inserted_code / model_name / prompt_sha256 / prev_hash
      (by design: `x or ""`; tombstones use "").
  C2  Lone surrogates: E(U+D83D)+E(U+DE00) == E(U+1F600), so the two str values
      "\\ud83d\\ude00" and "\\U0001f600" hash identically. Unreachable from JSON
      ingest (the parser joins surrogate pairs) and from Postgres (invalid UTF-8),
      but reachable on SQLite.
"""
from __future__ import annotations

import hashlib
import json

import pytest
from hypothesis import example, given, settings, strategies as st

from app.core.attestation import (
    SignedAttestation,
    build_attestation,
    get_current_public_key_id,
    get_public_key_hex,
    sign_attestation,
    verify_attestation_detailed,
)
from app.services.integrity_service import compute_record_hash

# Unicode scalar values only (no surrogates), the domain of T1.
scalar_text = st.text(alphabet=st.characters(blacklist_categories=("Cs",)), max_size=24)
opt_text = st.none() | scalar_text

_ESC = {'"': '\\"', "\\": "\\\\", "\n": "\\n", "\r": "\\r", "\t": "\\t", "\b": "\\b", "\f": "\\f"}


def E(cp: int) -> str:
    """Independent model of json.dumps(ensure_ascii=True)'s escape for one code point."""
    c = chr(cp)
    if c in _ESC:
        return _ESC[c]
    if 0x20 <= cp <= 0x7E:
        return c
    if cp < 0x10000:
        return f"\\u{cp:04x}"
    v = cp - 0x10000
    return f"\\u{0xD800 + (v >> 10):04x}\\u{0xDC00 + (v & 0x3FF):04x}"


def test_escape_model_equals_json_for_every_code_point():
    for cp in range(0x110000):
        assert E(cp) == json.dumps(chr(cp))[1:-1], hex(cp)


def test_T1_escape_code_is_a_prefix_code_over_all_scalar_values():
    """Exhaustive: all 1,112,064 scalar values; sorted-adjacent prefix check is complete."""
    words = sorted(E(cp) for cp in range(0x110000) if not 0xD800 <= cp <= 0xDFFF)
    assert len(words) == 0x110000 - 0x800
    for a, b in zip(words, words[1:]):
        assert a != b, "two code points share an escape"
        assert not b.startswith(a), f"{a!r} is a proper prefix of {b!r}"


def test_C2_lone_surrogates_break_prefix_freeness():
    assert E(0xD83D) + E(0xDE00) == E(0x1F600)
    assert json.dumps("😀") == json.dumps("\U0001f600")
    base = dict(record_uuid="u", workspace_id="w", file_path="f", model_name="m", prompt_sha256="p",
                timestamp_iso="t", prev_hash=None)
    assert compute_record_hash(inserted_code="😀", **base) == compute_record_hash(
        inserted_code="\U0001f600", **base
    )


TEMPLATE_KEYS = ["file_path", "inserted_code", "model_name", "prev_hash", "prompt_sha256", "timestamp_iso", "uuid", "workspace_id"]


def _canonical(**kw) -> str:
    """The exact string compute_record_hash hashes (re-derived from the fixed template)."""
    fields = {
        "uuid": kw["record_uuid"], "workspace_id": kw["workspace_id"], "file_path": kw["file_path"],
        "inserted_code": kw["inserted_code"] or "", "model_name": kw["model_name"] or "",
        "prompt_sha256": kw["prompt_sha256"] or "", "timestamp_iso": kw["timestamp_iso"],
        "prev_hash": kw["prev_hash"] or "",
    }
    return "{" + ", ".join(f'"{k}": {json.dumps(fields[k])}' for k in TEMPLATE_KEYS) + "}"


rec = st.fixed_dictionaries(
    dict(record_uuid=scalar_text, workspace_id=scalar_text, file_path=scalar_text, inserted_code=opt_text,
         model_name=opt_text, prompt_sha256=opt_text, timestamp_iso=scalar_text, prev_hash=opt_text)
)


@settings(max_examples=500, deadline=None)
@given(rec)
def test_T1_hash_input_is_the_fixed_template_and_decodes_back(kw):
    canon = _canonical(**kw)
    assert compute_record_hash(**kw) == hashlib.sha256(canon.encode()).hexdigest()
    decoded = json.loads(canon)  # a left inverse exists => the encoding is injective
    assert list(decoded) == TEMPLATE_KEYS
    assert decoded["inserted_code"] == (kw["inserted_code"] or "")
    assert decoded["file_path"] == kw["file_path"]
    assert decoded["uuid"] == kw["record_uuid"]


def _norm(kw):
    return tuple(
        (kw[k] or "") if k in ("inserted_code", "model_name", "prompt_sha256", "prev_hash") else kw[k]
        for k in sorted(kw)
    )


@settings(max_examples=500, deadline=None)
@given(rec, rec)
@example(
    dict(record_uuid="u", workspace_id="w", file_path='a", "inserted_code": "b', inserted_code="c", model_name="m",
         prompt_sha256="p", timestamp_iso="t", prev_hash=None),
    dict(record_uuid="u", workspace_id="w", file_path="a", inserted_code='b", "model_name": "c', model_name="m",
         prompt_sha256="p", timestamp_iso="t", prev_hash=None),
)
def test_T1_equal_hash_iff_equal_normalised_fields(a, b):
    """Delimiter-smuggling attempts (quotes, backslashes, key names inside values) cannot collide."""
    assert (compute_record_hash(**a) == compute_record_hash(**b)) == (_norm(a) == _norm(b))


def test_C1_none_and_empty_string_are_the_same_value():
    base = dict(record_uuid="u", workspace_id="w", file_path="f", timestamp_iso="t")
    for field in ("inserted_code", "model_name", "prompt_sha256", "prev_hash"):
        kw = {"inserted_code": "x", "model_name": "m", "prompt_sha256": "p", "prev_hash": "h", **base}
        none_kw, empty_kw = {**kw, field: None}, {**kw, field: ""}
        assert compute_record_hash(**none_kw) == compute_record_hash(**empty_kw)


@pytest.mark.parametrize("field", ["record_uuid", "workspace_id", "file_path", "timestamp_iso", "inserted_code",
                                   "model_name", "prompt_sha256", "prev_hash"])
@settings(max_examples=150, deadline=None)
@given(rec, scalar_text)
def test_every_single_field_mutation_changes_the_hash(field, kw, suffix):
    mutated = {**kw, field: ((kw[field] or "") + "\u0001" + suffix)}
    assert compute_record_hash(**mutated) != compute_record_hash(**kw)


# ── Verifier parity ──────────────────────────────────────────────────────────

@settings(max_examples=600, deadline=None)
@given(
    rec
    | st.fixed_dictionaries(  # include lone surrogates too: parity must hold on ALL str inputs
        dict(record_uuid=st.text(max_size=8), workspace_id=st.text(max_size=8), file_path=st.text(max_size=8),
             inserted_code=st.none() | st.text(max_size=8), model_name=st.none() | st.text(max_size=8),
             prompt_sha256=st.none() | st.text(max_size=8), timestamp_iso=st.text(max_size=8),
             prev_hash=st.none() | st.text(max_size=8))
    )
)
def test_verifier_chain_hash_is_byte_identical_to_backend(kw):
    from lineagelens_verifier.verify import _compute_record_hash

    assert _compute_record_hash(**kw) == compute_record_hash(**kw)


json_leaf = st.none() | st.booleans() | st.integers(-(2**40), 2**40) | st.floats(allow_nan=False, allow_infinity=False) | st.text(max_size=8)
json_doc = st.recursive(
    json_leaf,
    lambda c: st.lists(c, max_size=4) | st.dictionaries(st.text(max_size=6), c, max_size=4),
    max_leaves=12,
)


@settings(max_examples=300, deadline=None)
@given(st.dictionaries(st.text(max_size=6), json_doc, min_size=1, max_size=5))
def test_verifier_canonical_json_matches_backend_signing_bytes(doc):
    """Backend-signed bytes verify under the verifier's independent canonicalisation."""
    from lineagelens_verifier.verify import verify_signature

    signed = sign_attestation(doc)
    assert verify_signature(doc, signed.signature, get_public_key_hex())
    # and survives the JSON round-trip a capsule/AI-BOM goes through on disk
    assert verify_signature(json.loads(json.dumps(doc)), signed.signature, get_public_key_hex())


# ── Attestation: sign/verify round-trip and field binding ───────────────────

def _leaf_paths(obj, path=()):
    if isinstance(obj, dict):
        for k, v in obj.items():
            yield from _leaf_paths(v, (*path, k))
    elif isinstance(obj, list):
        for i, v in enumerate(obj):
            yield from _leaf_paths(v, (*path, i))
    else:
        yield path


def _mutate_leaf(obj, path):
    import copy

    out = copy.deepcopy(obj)
    cur = out
    for p in path[:-1]:
        cur = cur[p]
    old = cur[path[-1]] if path else None
    if isinstance(old, bool):
        new = not old
    elif isinstance(old, int):
        new = old + 1
    elif isinstance(old, float):
        new = -old if old != 0 else 1.0  # (old + 1.0 == old for |old| >= 2**53 — not a mutation)
    elif isinstance(old, str):
        new = old + "x"
    else:
        new = "was-null"
    cur[path[-1]] = new
    return out


@settings(max_examples=200, deadline=None)
@given(
    st.dictionaries(st.text(min_size=1, max_size=6), json_doc, min_size=1, max_size=4),
    st.data(),
)
def test_attestation_round_trip_and_every_leaf_is_bound(claims, data):
    statement = build_attestation("record", "rid", claims, workspace_id="ws", prev_hash="ab")
    signed = sign_attestation(statement)
    assert verify_attestation_detailed(signed)["signatureValid"] is True

    leaves = [p for p in _leaf_paths(statement) if p]
    path = data.draw(st.sampled_from(leaves))
    tampered = SignedAttestation(_mutate_leaf(statement, path), signed.signature, signed.public_key_id)
    assert verify_attestation_detailed(tampered)["signatureValid"] is False, path

    wrong_sig = SignedAttestation(statement, ("0" if signed.signature[0] != "0" else "1") + signed.signature[1:], signed.public_key_id)
    assert verify_attestation_detailed(wrong_sig)["signatureValid"] is False
    extra = SignedAttestation({**statement, "injected": 1}, signed.signature, signed.public_key_id)
    assert verify_attestation_detailed(extra)["signatureValid"] is False
    missing = SignedAttestation({k: v for k, v in statement.items() if k != "prev_hash"}, signed.signature, signed.public_key_id)
    assert verify_attestation_detailed(missing)["signatureValid"] is False
    assert signed.public_key_id == get_current_public_key_id()


def test_C3_signature_does_not_bind_python_types():
    """Counterexample: canonical JSON is injective on JSON values, NOT on Python values.
    A signature over {1: 'a'} also verifies {'1': 'a'}; (1, 2) ~ [1, 2]; datetime ~ its str().
    Benign for documents that travel as JSON (the only form a verifier ever sees), which
    is exactly why capsules are signed after a JSON round-trip."""
    from datetime import UTC, datetime

    signed = sign_attestation({"claims": {1: "a"}})
    assert verify_attestation_detailed(SignedAttestation({"claims": {"1": "a"}}, signed.signature, signed.public_key_id))["signatureValid"]
    signed = sign_attestation({"claims": (1, 2)})
    assert verify_attestation_detailed(SignedAttestation({"claims": [1, 2]}, signed.signature, signed.public_key_id))["signatureValid"]
    now = datetime.now(UTC)
    signed = sign_attestation({"at": now})
    assert verify_attestation_detailed(SignedAttestation({"at": str(now)}, signed.signature, signed.public_key_id))["signatureValid"]
