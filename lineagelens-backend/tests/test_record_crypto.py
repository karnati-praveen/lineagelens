"""Tests for per-record AES-256-GCM encryption, scrubbing, authorized reads, search, and recall."""
from __future__ import annotations

import json
import uuid as uuid_pkg

from sqlalchemy import delete, select

from app.db.models import ProvenanceRecord, RecordEncryptionKey
from app.services.record_crypto import (
    CIPHERTEXT_FIELD,
    RevealedFields,
    apply_revealed,
    reveal_record,
    scrub_provenance_payload,
    seal_fields,
)


def _ingest_secret(client, user, *, secret_prompt: str, secret_resp: str, secret_ctx: str, code: str = "def ok(): return 1\n", agent_tool: str = "cursor") -> str:
    payload = {
        "workspaceId": user.workspace_id,
        "filePath": "/src/service/worker.py",
        "insertedText": code,
        "modelName": "claude-sonnet-4",
        "prompt": {
            "fullMessages": [{"role": "user", "content": secret_prompt}],
            "messages": [{"role": "user", "content": secret_prompt}],
            "rawModelResponse": secret_resp,
        },
        "surroundingContext": {"before": secret_ctx, "after": "# end"},
        "contextSnapshot": {"agentTool": agent_tool, "gitUser": secret_ctx},
    }
    resp = client.post("/ingest", json=payload, headers=user.auth_headers)
    assert resp.status_code == 200, resp.text
    return resp.json()["uuid"]


def test_seal_and_reveal_roundtrip():
    msgs = [{"role": "user", "content": "super secret prompt text"}]
    sctx = {"before": "ctx before", "after": "ctx after"}
    csnap = {"agentTool": "claude-code", "gitUser": "alice"}
    raw = "def f(): return 42"

    sealed = seal_fields(
        prompt_messages=msgs,
        surrounding_context=sctx,
        context_snapshot=csnap,
        raw_model_response=raw,
    )
    assert CIPHERTEXT_FIELD in sealed.prompt_messages
    assert CIPHERTEXT_FIELD in sealed.surrounding_context
    assert CIPHERTEXT_FIELD in sealed.context_snapshot
    assert isinstance(sealed.raw_model_response, str)
    assert "super secret" not in json.dumps(sealed.prompt_messages)

    fake_rec = ProvenanceRecord(
        uuid=uuid_pkg.uuid4(),
        workspace_id="ws",
        file_path="a.py",
        inserted_code="x=1",
        provenance_payload={},
        prompt_messages=sealed.prompt_messages,
        surrounding_context=sealed.surrounding_context,
        context_snapshot=sealed.context_snapshot,
        raw_model_response=sealed.raw_model_response,
        is_encrypted=True,
    )
    revealed = reveal_record(fake_rec, sealed.key)
    assert revealed.available is True
    assert revealed.prompt_messages == msgs
    assert revealed.surrounding_context == sctx
    assert revealed.context_snapshot == csnap
    assert revealed.raw_model_response == raw

    # Missing or wrong key fails closed without raising
    assert reveal_record(fake_rec, None).available is False
    wrong_sealed = seal_fields(
        prompt_messages=msgs, surrounding_context=None, context_snapshot=None, raw_model_response=None
    )
    assert reveal_record(fake_rec, wrong_sealed.key).available is False


def test_scrub_provenance_payload_strips_short_and_nested_secrets():
    payload = {
        "messages": [{"role": "user", "content": "hi"}],
        "prompt": {"messages": [{"role": "user", "content": "hi"}], "fullMessages": "hi", "system": "sys"},
        "rawData": {
            "detectionPayload": {
                "messages": [{"role": "user", "content": "hi"}],
                "prompt_messages": "short",
                "customCopy": "very-secret-token-value-1234",
            }
        },
        "normalizedEvent": {
            "prompt": {"body": "hi"},
            "response": {"body": "resp-secret-long-enough"},
            "context": {"snapshot": {"gitUser": "bob"}, "before": "ctx-b", "after": "ctx-a"},
            "extensions": {"rawPayload": {"messages": [{"role": "user", "content": "hi"}]}},
        },
        "insertedText": "very-secret-token-value-1234",
    }
    scrubbed = scrub_provenance_payload(
        payload,
        sealed_values=("very-secret-token-value-1234", "resp-secret-long-enough"),
        keep=("very-secret-token-value-1234",),
    )
    dumped = json.dumps(scrubbed)
    assert '"hi"' not in dumped
    assert '"short"' not in dumped
    assert "resp-secret-long-enough" not in dumped
    # kept insertedText survives at insertedText, while customCopy if equal to kept stays kept
    assert scrubbed["insertedText"] == "very-secret-token-value-1234"


def test_no_plaintext_at_rest_and_authorized_decrypt_routes(client, make_user, db_query):
    admin = make_user(role="admin")
    # Include both short (<12 chars) and unique long secrets
    secret_prompt = "SECRET_PROMPT_XYZ_987"
    short_prompt = "hi!"
    secret_resp = "SECRET_RESPONSE_ABC_654"
    secret_ctx = "SECRET_CONTEXT_MNO_321"

    rid = _ingest_secret(
        client,
        admin,
        secret_prompt=secret_prompt,
        secret_resp=secret_resp,
        secret_ctx=secret_ctx,
        agent_tool="claude-code",
    )
    rid_short = _ingest_secret(
        client,
        admin,
        secret_prompt=short_prompt,
        secret_resp="ok",
        secret_ctx="ctx",
        agent_tool="cursor",
    )

    # Verify DB has NO plaintext at rest for either record
    async def _inspect_db(session):
        rec = (
            await session.execute(
                select(ProvenanceRecord).where(ProvenanceRecord.uuid == uuid_pkg.UUID(rid))
            )
        ).scalar_one()
        rec_short = (
            await session.execute(
                select(ProvenanceRecord).where(ProvenanceRecord.uuid == uuid_pkg.UUID(rid_short))
            )
        ).scalar_one()
        key_row = (
            await session.execute(
                select(RecordEncryptionKey).where(RecordEncryptionKey.record_uuid == rid)
            )
        ).scalar_one_or_none()
        return rec, rec_short, key_row

    rec, rec_short, key_row = db_query(_inspect_db)
    assert rec.is_encrypted is True
    assert key_row is not None
    assert CIPHERTEXT_FIELD in rec.prompt_messages
    assert CIPHERTEXT_FIELD in rec.surrounding_context
    assert CIPHERTEXT_FIELD in rec.context_snapshot
    assert isinstance(rec.raw_model_response, str)

    rest_blob = json.dumps(
        {
            "pm": rec.prompt_messages,
            "sc": rec.surrounding_context,
            "cs": rec.context_snapshot,
            "rmr": rec.raw_model_response,
            "pp": rec.provenance_payload,
        }
    )
    assert secret_prompt not in rest_blob
    assert secret_resp not in rest_blob
    assert secret_ctx not in rest_blob
    # Short prompt (< 12 chars) must also not survive anywhere in DB
    short_blob = json.dumps({"pm": rec_short.prompt_messages, "pp": rec_short.provenance_payload})
    assert short_prompt not in short_blob
    # agentTool label is retained in provenance_payload for filtering
    assert rec.provenance_payload.get("agentTool") == "claude-code"

    # Authorized GET /provenance/{uuid} returns decrypted content
    r_one = client.get(f"/provenance/{rid}", headers=admin.auth_headers)
    assert r_one.status_code == 200, r_one.text
    rec_json = r_one.json()["record"]
    assert CIPHERTEXT_FIELD not in json.dumps(rec_json)
    assert rec_json["prompt"]["fullMessages"] == [{"role": "user", "content": secret_prompt}]
    assert rec_json["prompt"]["rawModelResponse"] == secret_resp
    assert rec_json["contextSnapshot"]["gitUser"] == secret_ctx
    assert rec_json["insertion"]["surroundingContext"]["before"] == secret_ctx

    # Authorized GET /provenance list returns decrypted content
    r_list = client.get("/provenance", headers=admin.auth_headers)
    assert r_list.status_code == 200
    listed = next(item for item in r_list.json()["results"] if item["uuid"] == rid)
    assert listed["prompt"]["fullMessages"] == [{"role": "user", "content": secret_prompt}]

    # Authorized POST /bulk/export returns decrypted content
    r_bulk = client.post(
        "/bulk/export",
        json={"workspaceId": admin.workspace_id, "uuids": [rid], "format": "json"},
        headers=admin.auth_headers,
    )
    assert r_bulk.status_code == 200
    assert r_bulk.json()["results"][0]["prompt"]["fullMessages"][0]["content"] == secret_prompt

    # Authorized GET /export/audit returns decrypted prompt_summary in CSV
    r_csv = client.get("/export/audit", params={"format": "csv"}, headers=admin.auth_headers)
    assert r_csv.status_code == 200
    assert secret_prompt in r_csv.text

    # Cross-workspace user cannot read or decrypt the record
    other = make_user(role="admin")
    r_other = client.get(f"/provenance/{rid}", headers=other.auth_headers)
    assert r_other.status_code == 404


def test_crypto_shredding_returns_empty_sealed_fields(client, make_user, db_query):
    admin = make_user(role="admin")
    rid = _ingest_secret(
        client,
        admin,
        secret_prompt="SHREDDED_PROMPT_SECRET",
        secret_resp="SHREDDED_RESP_SECRET",
        secret_ctx="SHREDDED_CTX_SECRET",
    )

    async def _delete_key(session):
        await session.execute(
            delete(RecordEncryptionKey).where(RecordEncryptionKey.record_uuid == rid)
        )
        await session.commit()

    db_query(_delete_key)

    r_one = client.get(f"/provenance/{rid}", headers=admin.auth_headers)
    assert r_one.status_code == 200
    body = r_one.json()["record"]
    dumped = json.dumps(body)
    assert "SHREDDED_PROMPT_SECRET" not in dumped
    assert CIPHERTEXT_FIELD not in dumped
    assert body["contextSnapshot"] is None


def test_search_and_recall_with_encrypted_records(client, make_user, db_query):
    admin = make_user(role="admin")
    rid_match = _ingest_secret(
        client,
        admin,
        secret_prompt="PROMPT_ALPHA_NEEDLE_99",
        secret_resp="resp",
        secret_ctx="ctx",
        code="import subprocess\nsubprocess.run(['id'])\n",
        agent_tool="claude-code",
    )
    rid_other = _ingest_secret(
        client,
        admin,
        secret_prompt="PROMPT_BETA_OTHER_11",
        secret_resp="resp2",
        secret_ctx="ctx2",
        code="def harmless(): return 42\n",
        agent_tool="cursor",
    )

    # Documented tradeoff: keyword search matches plaintext columns (code/path/model), NOT encrypted prompt
    r_kw_code = client.post(
        "/search",
        json={"workspaceId": admin.workspace_id, "query": "subprocess"},
        headers=admin.auth_headers,
    )
    assert r_kw_code.status_code == 200
    kw_ids = [item["uuid"] for item in r_kw_code.json()["results"]]
    assert rid_match in kw_ids
    # Authorized /search response still decrypts the matched record
    matched_item = next(item for item in r_kw_code.json()["results"] if item["uuid"] == rid_match)
    assert matched_item["record"]["prompt"]["fullMessages"][0]["content"] == "PROMPT_ALPHA_NEEDLE_99"

    r_kw_prompt = client.post(
        "/search",
        json={"workspaceId": admin.workspace_id, "query": "PROMPT_ALPHA_NEEDLE_99"},
        headers=admin.auth_headers,
    )
    assert r_kw_prompt.status_code == 200
    assert r_kw_prompt.json()["results"] == []

    # agentTool filter works despite contextSnapshot being encrypted
    r_tool = client.post(
        "/search",
        json={"workspaceId": admin.workspace_id, "agentTool": "claude-code"},
        headers=admin.auth_headers,
    )
    assert r_tool.status_code == 200
    tool_ids = [item["uuid"] for item in r_tool.json()["results"]]
    assert tool_ids == [rid_match]

    # /search/facets works with uuid_key/dashless join
    r_facets = client.get("/search/facets", headers=admin.auth_headers)
    assert r_facets.status_code == 200
    cats = {c["value"]: c["count"] for c in r_facets.json()["ai_category"]}
    assert cats.get("shell", 0) >= 1

    # Recall promptPatternRegex decrypts candidate set in memory and matches plaintext prompt
    r_recall = client.post(
        "/recall/preview",
        json={"promptPatternRegex": r"ALPHA_NEEDLE_\d+"},
        headers=admin.auth_headers,
    )
    assert r_recall.status_code == 200, r_recall.text
    assert r_recall.json()["matchedUuids"] == [rid_match]

    # After crypto-shredding, recall no longer matches the unreadable prompt
    async def _shred(session):
        await session.execute(
            delete(RecordEncryptionKey).where(RecordEncryptionKey.record_uuid == rid_match)
        )
        await session.commit()

    db_query(_shred)
    r_recall_after = client.post(
        "/recall/preview",
        json={"promptPatternRegex": r"ALPHA_NEEDLE_\d+"},
        headers=admin.auth_headers,
    )
    assert r_recall_after.status_code == 200
    assert rid_match not in r_recall_after.json()["matchedUuids"]
    assert rid_other not in r_recall_after.json()["matchedUuids"]


def test_apply_revealed_clears_when_unavailable():
    payload = {"promptMessages": "leak", "surroundingContext": "leak", "rawModelResponse": "leak"}
    apply_revealed(payload, RevealedFields(available=False))
    assert payload["contextSnapshot"] is None
    assert payload["promptMessages"] is None
    assert payload["surroundingContext"] is None
    assert payload["rawModelResponse"] is None
