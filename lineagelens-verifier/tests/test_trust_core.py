"""Trust-core regression tests for the standalone verifier.

Each test here encodes a confirmed defect of the previous verifier:
  * self-attestation: a forged capsule embedding its own keyRegistry passed;
  * lifecycleEvents trusted the capsule's own `signatureValid` boolean;
  * STATUS_VALID_BUT_INCOMPLETE was documented but unreachable;
  * `verify_capsule` could raise on structurally-malformed input;
  * duplicate zip member names were silently collapsed.
"""
from __future__ import annotations

import io
import json
import zipfile

import pytest

from conftest_helpers import (
    KEY_ID,
    base_capsule,
    build_zip,
    keypair,
    make_record,
    make_signed_event,
    write_zip,
)
from lineagelens_verifier import verify as V
from lineagelens_verifier.verify import (
    STATUS_EXPIRED_OR_COMPROMISED_KEY,
    STATUS_TAMPERED,
    STATUS_UNTRUSTED_KEY,
    STATUS_UNVERIFIABLE,
    STATUS_VALID,
    STATUS_VALID_BUT_INCOMPLETE,
    STATUS_VALID_UNANCHORED,
    STATUS_VALID_WITH_REDACTIONS,
    verify_capsule,
)


def _registry(pub_hex, **extra):
    return [{"publicKeyId": KEY_ID, "publicKeyHex": pub_hex, "status": "active", **extra}]


def _signed_capsule(tmp_path, doc, priv, **kw):
    return write_zip(tmp_path, build_zip(doc, priv, **kw))


# ── Self-attestation (trust anchor) ─────────────────────────────────────────

def test_forged_self_signed_capsule_is_untrusted_when_anchored(tmp_path):
    real_priv, real_pub = keypair()
    attacker_priv, attacker_pub = keypair()
    # Attacker mints their own key, embeds it in the capsule's own registry and
    # self-signs. Mathematically everything verifies...
    doc = base_capsule(keyRegistry=_registry(attacker_pub))
    path = _signed_capsule(tmp_path, doc, attacker_priv)

    # ...but the out-of-band anchor only knows the real key.
    result = verify_capsule(path, trusted_keys={KEY_ID: real_pub})
    assert result.status == STATUS_UNTRUSTED_KEY
    assert result.key_trust_ok is False


def test_no_anchor_mode_never_returns_plain_valid(tmp_path):
    priv, pub = keypair()
    doc = base_capsule(keyRegistry=_registry(pub))
    path = _signed_capsule(tmp_path, doc, priv)

    result = verify_capsule(path)
    assert result.status == STATUS_VALID_UNANCHORED
    assert result.status != STATUS_VALID
    assert result.anchored is False
    assert any("not anchored" in d.lower() or "unanchored" in d.lower() for d in result.details)


def test_anchored_valid_capsule_is_valid(tmp_path):
    priv, pub = keypair()
    doc = base_capsule(keyRegistry=_registry(pub))
    path = _signed_capsule(tmp_path, doc, priv)
    result = verify_capsule(path, trusted_keys={KEY_ID: pub})
    assert result.status == STATUS_VALID
    assert result.anchored is True


def test_anchor_for_same_id_but_different_key_is_untrusted(tmp_path):
    priv, pub = keypair()
    _other_priv, other_pub = keypair()
    doc = base_capsule(keyRegistry=_registry(pub))
    path = _signed_capsule(tmp_path, doc, priv)
    result = verify_capsule(path, trusted_keys={KEY_ID: other_pub})
    assert result.status == STATUS_UNTRUSTED_KEY


def test_anchor_registry_revocation_overrides_embedded_active_status(tmp_path):
    priv, pub = keypair()
    doc = base_capsule(generatedAt="2026-06-01T00:00:00+00:00", keyRegistry=_registry(pub))
    path = _signed_capsule(tmp_path, doc, priv)
    anchors = [
        {
            "publicKeyId": KEY_ID,
            "publicKeyHex": pub,
            "status": "compromised",
            "compromisedAt": "2026-05-01T00:00:00+00:00",
        }
    ]
    result = verify_capsule(path, trusted_keys=V.load_trusted_keys(anchors))
    assert result.status == STATUS_EXPIRED_OR_COMPROMISED_KEY


def test_status_compromised_without_timestamp_is_compromised_never_valid(tmp_path):
    priv, pub = keypair()
    doc = base_capsule(keyRegistry=[{"publicKeyId": KEY_ID, "publicKeyHex": pub, "status": "compromised"}])
    path = _signed_capsule(tmp_path, doc, priv)
    result = verify_capsule(path, trusted_keys={KEY_ID: pub})
    assert result.status == STATUS_EXPIRED_OR_COMPROMISED_KEY


def test_load_trusted_keys_accepts_release_registry_export_shape():
    export = {
        "schemaVersion": "1.0",
        "keys": [{"publicKeyId": "k1", "publicKeyHex": "aa" * 32, "status": "active"}],
    }
    loaded = V.load_trusted_keys(export)
    assert loaded["k1"]["publicKeyHex"] == "aa" * 32
    assert V.load_trusted_keys({"k2": "bb" * 32})["k2"]["publicKeyHex"] == "bb" * 32
    with pytest.raises(ValueError):
        V.load_trusted_keys("not a registry")


# ── Lifecycle events: verify the Ed25519 signature ourselves ────────────────

def _redacted_capsule(priv, pub, *, event_mutator=None, record_mutator=None, event_type="redaction"):
    rec = make_record("r1", None, "")
    rec["lifecycleState"] = "redacted" if event_type == "redaction" else "deleted"
    if record_mutator:
        record_mutator(rec)
    event = make_signed_event(priv, KEY_ID, rec, event_type)
    if event_mutator:
        event_mutator(event)
    return base_capsule(recordChain=[rec], lifecycleEvents=[event], keyRegistry=_registry(pub))


def test_lifecycle_event_with_valid_signature_is_accepted(tmp_path):
    priv, pub = keypair()
    path = _signed_capsule(tmp_path, _redacted_capsule(priv, pub), priv)
    result = verify_capsule(path, trusted_keys={KEY_ID: pub})
    assert result.status == STATUS_VALID_WITH_REDACTIONS, result.details


def test_lifecycle_event_trusting_signatureValid_boolean_is_rejected(tmp_path):
    """Old behaviour: any event with signatureValid=True was believed."""
    priv, pub = keypair()

    def garble(event):
        event["signature"] = "00" * 64
        event["signatureValid"] = True  # attacker-controlled flag

    path = _signed_capsule(tmp_path, _redacted_capsule(priv, pub, event_mutator=garble), priv)
    result = verify_capsule(path, trusted_keys={KEY_ID: pub})
    assert result.status == STATUS_TAMPERED
    assert result.chain_ok is False


def test_lifecycle_event_without_signed_statement_is_rejected(tmp_path):
    priv, pub = keypair()

    def strip(event):
        event.pop("statement")

    path = _signed_capsule(tmp_path, _redacted_capsule(priv, pub, event_mutator=strip), priv)
    assert verify_capsule(path, trusted_keys={KEY_ID: pub}).status == STATUS_TAMPERED


def test_lifecycle_event_signed_by_unknown_key_is_rejected(tmp_path):
    priv, pub = keypair()
    rogue_priv, _ = keypair()
    rec = make_record("r1", None, "")
    rec["lifecycleState"] = "redacted"
    event = make_signed_event(rogue_priv, "roguekey00000000", rec, "redaction")
    doc = base_capsule(recordChain=[rec], lifecycleEvents=[event], keyRegistry=_registry(pub))
    path = _signed_capsule(tmp_path, doc, priv)
    assert verify_capsule(path, trusted_keys={KEY_ID: pub}).status == STATUS_TAMPERED


def test_lifecycle_event_replayed_from_another_record_is_rejected(tmp_path):
    """A validly-signed event for record A must not vouch for record B."""
    priv, pub = keypair()
    rec_a = make_record("rA", None, "")
    rec_a["lifecycleState"] = "deleted"
    event_a = make_signed_event(priv, KEY_ID, rec_a, "deletion")
    rec_b = make_record("rB", rec_a["recordHash"], "")
    rec_b["lifecycleState"] = "deleted"
    # Attacker re-labels A's signed event as B's. Statement still names rA.
    event_for_b = dict(event_a, recordUuid="rB")
    doc = base_capsule(recordChain=[rec_a, rec_b], lifecycleEvents=[event_a, event_for_b], keyRegistry=_registry(pub))
    path = _signed_capsule(tmp_path, doc, priv)
    result = verify_capsule(path, trusted_keys={KEY_ID: pub})
    assert result.status == STATUS_TAMPERED
    assert any("rB" in d for d in result.details)


def test_lifecycle_event_commitment_mismatch_is_rejected(tmp_path):
    priv, pub = keypair()

    def swap(rec):
        rec["promptSha256"] = "f" * 64

    path = _signed_capsule(tmp_path, _redacted_capsule(priv, pub, record_mutator=None), priv)
    # mutate the record AFTER the event was signed -> commitment no longer matches
    doc = _redacted_capsule(priv, pub)
    doc["recordChain"][0]["promptSha256"] = "f" * 64
    path = _signed_capsule(tmp_path, doc, priv, key_id=KEY_ID)
    assert verify_capsule(path, trusted_keys={KEY_ID: pub}).status == STATUS_TAMPERED


def test_event_signed_by_compromised_key_before_issue_is_rejected(tmp_path):
    priv, pub = keypair()
    rec = make_record("r1", None, "")
    rec["lifecycleState"] = "deleted"
    event = make_signed_event(priv, KEY_ID, rec, "deletion", issued_at="2026-06-10T00:00:00+00:00")
    registry = _registry(pub, status="compromised", compromisedAt="2026-06-01T00:00:00+00:00")
    doc = base_capsule(
        generatedAt="2026-05-01T00:00:00+00:00",  # capsule predates the compromise...
        recordChain=[rec],
        lifecycleEvents=[event],
        keyRegistry=registry,
    )
    path = _signed_capsule(tmp_path, doc, priv)
    # ...but the *event* was issued after it: the event must not be believed.
    assert verify_capsule(path, trusted_keys=V.load_trusted_keys(registry)).status == STATUS_TAMPERED


# ── Chain scope: valid_but_incomplete ───────────────────────────────────────

def _chain(n=3):
    recs, prev = [], None
    for i in range(n):
        rec = make_record(f"r{i}", prev)
        recs.append(rec)
        prev = rec["recordHash"]
    return recs


def test_partial_scope_segment_is_valid_but_incomplete_not_tampered(tmp_path):
    priv, pub = keypair()
    segment = _chain(4)[1:]  # starts mid-chain: prevHash != None
    doc = base_capsule(
        scope={"recordCount": 3, "dateFrom": "2026-01-01T00:00:00+00:00", "dateTo": None, "recordUuids": None, "notes": []},
        recordChain=segment,
        keyRegistry=_registry(pub),
    )
    path = _signed_capsule(tmp_path, doc, priv)
    result = verify_capsule(path, trusted_keys={KEY_ID: pub})
    assert result.status == STATUS_VALID_BUT_INCOMPLETE, result.details
    assert result.chain_ok is True


def test_full_scope_missing_genesis_is_still_tampered(tmp_path):
    priv, pub = keypair()
    doc = base_capsule(
        scope={"recordCount": 3, "dateFrom": None, "dateTo": None, "recordUuids": None, "notes": []},
        recordChain=_chain(4)[1:],
        keyRegistry=_registry(pub),
    )
    path = _signed_capsule(tmp_path, doc, priv)
    assert verify_capsule(path, trusted_keys={KEY_ID: pub}).status == STATUS_TAMPERED


def test_partial_scope_never_hides_a_content_mutation(tmp_path):
    priv, pub = keypair()
    segment = _chain(4)[1:]
    segment[1]["insertedCode"] = "evil()"
    doc = base_capsule(
        scope={"recordCount": 3, "dateFrom": "2026-01-01T00:00:00+00:00", "dateTo": None, "recordUuids": None, "notes": []},
        recordChain=segment,
        keyRegistry=_registry(pub),
    )
    path = _signed_capsule(tmp_path, doc, priv)
    assert verify_capsule(path, trusted_keys={KEY_ID: pub}).status == STATUS_TAMPERED


def test_active_chain_valid(tmp_path):
    priv, pub = keypair()
    doc = base_capsule(recordChain=_chain(5), keyRegistry=_registry(pub))
    path = _signed_capsule(tmp_path, doc, priv)
    assert verify_capsule(path, trusted_keys={KEY_ID: pub}).status == STATUS_VALID


def test_mutated_redacted_record_field_is_detected_via_hash_recompute(tmp_path):
    """Redacted records keep inserted_code, so their hash is recomputable."""
    priv, pub = keypair()
    rec = make_record("r1", None, "x = 1")
    rec["lifecycleState"] = "redacted"
    event = make_signed_event(priv, KEY_ID, rec, "redaction")
    rec["filePath"] = "other.py"  # mutate a hashed field post-hoc
    doc = base_capsule(recordChain=[rec], lifecycleEvents=[event], keyRegistry=_registry(pub))
    path = _signed_capsule(tmp_path, doc, priv)
    assert verify_capsule(path, trusted_keys={KEY_ID: pub}).status == STATUS_TAMPERED


# ── Archive-level invariants ────────────────────────────────────────────────

def test_duplicate_member_names_are_rejected(tmp_path):
    priv, pub = keypair()
    doc = base_capsule(keyRegistry=_registry(pub))
    data = build_zip(doc, priv)
    buf = io.BytesIO(data)
    with pytest.warns(UserWarning):  # zipfile warns on duplicate names
        with zipfile.ZipFile(buf, "a") as zf:
            zf.writestr("capsule.json", b"{}")
    result = verify_capsule(write_zip(tmp_path, buf.getvalue()), trusted_keys={KEY_ID: pub})
    assert result.status == STATUS_UNVERIFIABLE
    assert any("duplicate" in d.lower() for d in result.details)


def test_added_unlisted_member_is_tampered(tmp_path):
    priv, pub = keypair()
    doc = base_capsule(keyRegistry=_registry(pub))
    path = write_zip(tmp_path, build_zip(doc, priv, extra_members=[("!verifier/evil.py", b"print(1)")]))
    result = verify_capsule(path, trusted_keys={KEY_ID: pub})
    assert result.status == STATUS_TAMPERED
    assert result.manifest_ok is False


def test_removed_member_is_tampered(tmp_path):
    priv, pub = keypair()
    doc = base_capsule(keyRegistry=_registry(pub))
    data = build_zip(doc, priv, extra_members=[("verifier/a.py", b"a = 1")])
    src = zipfile.ZipFile(io.BytesIO(data))
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as out:
        for name in src.namelist():
            if name != "verifier/a.py":
                out.writestr(name, src.read(name))
    result = verify_capsule(write_zip(tmp_path, buf.getvalue()), trusted_keys={KEY_ID: pub})
    assert result.status == STATUS_TAMPERED
    assert result.manifest_ok is False


def test_modified_member_is_tampered(tmp_path):
    priv, pub = keypair()
    doc = base_capsule(keyRegistry=_registry(pub))
    data = build_zip(doc, priv, extra_members=[("verifier/a.py", b"a = 1")])
    src = zipfile.ZipFile(io.BytesIO(data))
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as out:
        for name in src.namelist():
            out.writestr(name, b"a = 2" if name == "verifier/a.py" else src.read(name))
    result = verify_capsule(write_zip(tmp_path, buf.getvalue()), trusted_keys={KEY_ID: pub})
    assert result.status == STATUS_TAMPERED


@pytest.mark.parametrize(
    "mutate",
    [
        lambda m: m.update(entries=[{"sha256": "00"}]),  # entry without path
        lambda m: m.update(entries=["not-a-dict"]),
        lambda m: m.update(entries=[{"path": "capsule.json", "sha256": 5, "sizeBytes": "x"}]),
        lambda m: m.update(entries=None),
    ],
)
def test_malformed_manifest_never_raises(tmp_path, mutate):
    priv, pub = keypair()
    doc = base_capsule(keyRegistry=_registry(pub))
    data = build_zip(doc, priv)
    src = zipfile.ZipFile(io.BytesIO(data))
    manifest = json.loads(src.read("manifest.json"))
    mutate(manifest)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as out:
        for name in src.namelist():
            out.writestr(name, json.dumps(manifest).encode() if name == "manifest.json" else src.read(name))
    result = verify_capsule(write_zip(tmp_path, buf.getvalue()), trusted_keys={KEY_ID: pub})
    assert result.status in (STATUS_TAMPERED, STATUS_UNVERIFIABLE)


@pytest.mark.parametrize(
    "bad_record",
    [{}, {"uuid": "r"}, {"uuid": "r", "workspaceId": "w", "filePath": "f"}, "not-a-dict", None],
)
def test_malformed_record_chain_never_raises(tmp_path, bad_record):
    priv, pub = keypair()
    doc = base_capsule(recordChain=[bad_record], keyRegistry=_registry(pub))
    result = verify_capsule(_signed_capsule(tmp_path, doc, priv), trusted_keys={KEY_ID: pub})
    assert result.status in (STATUS_TAMPERED, STATUS_UNVERIFIABLE)


def test_decompression_caps_hold(tmp_path, monkeypatch):
    priv, pub = keypair()
    doc = base_capsule(keyRegistry=_registry(pub))
    path = write_zip(tmp_path, build_zip(doc, priv, extra_members=[("verifier/big.bin", b"\0" * 5000)]))

    monkeypatch.setattr(V, "_MAX_CAPSULE_FILE_BYTES", 1000)
    assert verify_capsule(path, trusted_keys={KEY_ID: pub}).status == STATUS_UNVERIFIABLE
    monkeypatch.setattr(V, "_MAX_CAPSULE_FILE_BYTES", 10 * 1024 * 1024)

    monkeypatch.setattr(V, "_MAX_CAPSULE_TOTAL_BYTES", 4000)
    assert verify_capsule(path, trusted_keys={KEY_ID: pub}).status == STATUS_UNVERIFIABLE
    monkeypatch.setattr(V, "_MAX_CAPSULE_TOTAL_BYTES", 100 * 1024 * 1024)

    monkeypatch.setattr(V, "_MAX_CAPSULE_FILES", 2)
    assert verify_capsule(path, trusted_keys={KEY_ID: pub}).status == STATUS_UNVERIFIABLE


def test_total_cap_is_enforced_before_any_member_is_decompressed(tmp_path, monkeypatch):
    """Declared sizes are summed up front so a bomb is refused without inflating it."""
    priv, pub = keypair()
    doc = base_capsule(keyRegistry=_registry(pub))
    path = write_zip(tmp_path, build_zip(doc, priv, extra_members=[("verifier/big.bin", b"\0" * 5000)]))
    monkeypatch.setattr(V, "_MAX_CAPSULE_TOTAL_BYTES", 4000)

    reads = []
    real_read = zipfile.ZipFile.read
    monkeypatch.setattr(zipfile.ZipFile, "read", lambda self, name, *a, **k: (reads.append(name), real_read(self, name, *a, **k))[1])
    verify_capsule(path, trusted_keys={KEY_ID: pub})
    assert reads == []


# ── Offline AI-BOM verification ─────────────────────────────────────────────

def _aibom(priv, pub, key_id=KEY_ID):
    from conftest_helpers import canonical

    body = {"schema_version": "1.1", "workspace_id": "w", "records": [{"uuid": "u"}], "summary": {"total_records": 1}}
    sig = priv.sign(canonical(body)).hex()
    body["signature"] = {
        "algorithm": "hmac-sha256",
        "value": "00",
        "ed25519": {"algorithm": "ed25519", "value": sig, "publicKeyId": key_id, "publicKeyHex": pub},
    }
    return body


def test_aibom_verifies_offline_with_anchor():
    priv, pub = keypair()
    res = V.verify_aibom(_aibom(priv, pub), trusted_keys={KEY_ID: pub})
    assert res.status == STATUS_VALID and res.anchored


def test_aibom_unanchored_is_labelled_and_never_plain_valid():
    priv, pub = keypair()
    res = V.verify_aibom(_aibom(priv, pub))
    assert res.status == STATUS_VALID_UNANCHORED


def test_aibom_forged_self_signed_is_untrusted():
    attacker, attacker_pub = keypair()
    _real, real_pub = keypair()
    res = V.verify_aibom(_aibom(attacker, attacker_pub), trusted_keys={KEY_ID: real_pub})
    assert res.status == STATUS_UNTRUSTED_KEY


def test_aibom_mutation_is_tampered():
    priv, pub = keypair()
    doc = _aibom(priv, pub)
    doc["summary"]["total_records"] = 999
    assert V.verify_aibom(doc, trusted_keys={KEY_ID: pub}).status == STATUS_TAMPERED


# ── CLI ─────────────────────────────────────────────────────────────────────

def test_cli_exit_codes_and_anchor_flag(tmp_path, monkeypatch, capsys):
    from lineagelens_verifier.cli import main

    priv, pub = keypair()
    doc = base_capsule(keyRegistry=_registry(pub))
    path = _signed_capsule(tmp_path, doc, priv)
    anchors = tmp_path / "keys.json"
    anchors.write_text(json.dumps({"schemaVersion": "1.0", "keys": [{"publicKeyId": KEY_ID, "publicKeyHex": pub, "status": "active"}]}))

    monkeypatch.delenv("LINEAGELENS_TRUSTED_KEYS", raising=False)
    assert main([path]) != 0  # unanchored is not a pass by default
    assert main([path, "--allow-unanchored"]) == 0
    assert "UNANCHORED" in capsys.readouterr().out
    assert main([path, "--trusted-keys", str(anchors)]) == 0

    monkeypatch.setenv("LINEAGELENS_TRUSTED_KEYS", str(anchors))
    assert main([path]) == 0

    _, other_pub = keypair()
    other = tmp_path / "other.json"
    other.write_text(json.dumps({KEY_ID: other_pub}))
    assert main([path, "--trusted-keys", str(other)]) != 0
