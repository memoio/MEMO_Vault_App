"""W6A：插件采集 / 文件导入自动登记原件版本与 Data DID 关联闭环测试（ISS-06）。"""

from __future__ import annotations

import uuid
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import FastAPI

from everos.entrypoints.memo_vault.gateway_integration.canonical import sha256_hex
from everos.entrypoints.memo_vault.gateway_integration.ops_artifacts import (
    op_artifact_describe,
    op_artifact_download,
    op_artifact_link_data_did,
    op_artifact_list,
)
from everos.entrypoints.memo_vault.gateway_integration.ops_capture import (
    op_capture_conversation,
    op_capture_web,
)
from everos.entrypoints.memo_vault.gateway_integration.ops_imports_jobs import (
    op_import_create,
    op_import_preview,
)
from everos.entrypoints.memo_vault.gateway_integration.schemas import (
    DelegationClaims,
    GatewayContractError,
)
from everos.entrypoints.memo_vault.storage import VaultStore

MEMO_DID = (
    "did:memo:bsc:97:1111111111111111111111111111111111111111:"
    "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
)
DATA_DID = (
    "did:memo:data:bsc:97:3333333333333333333333333333333333333333:"
    "dddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddd"
)
OTHER_DATA_DID = (
    "did:memo:data:bsc:97:4444444444444444444444444444444444444444:"
    "eeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee"
)


@pytest.fixture()
def env(tmp_path: Path) -> SimpleNamespace:
    """创建真实租户 VaultStore、项目、空间与租户 FastAPI 应用。"""
    store = VaultStore(tmp_path / "vault-data")
    store.initialize()
    project = store.create_project(
        name="Gateway 原件版本项目", parent_project_id=None, description="ISS-06"
    )
    project_id = str(project["project_id"])
    space = {
        "space_id": "vs_test_artifact_flow",
        "owner_memo_did": MEMO_DID,
        "client_space_key": "artifact-flow-main",
        "platform": "codex",
        "display_name": "原件版本测试空间",
        "description": "ISS-06",
        "agent_did": None,
        "project_ids": [project_id],
        "revision": 1,
        "status": "active",
        "created_at": "2026-12-22T09:15:04Z",
        "updated_at": "2026-12-22T09:15:04Z",
    }
    tenant_app = FastAPI()
    tenant_app.state.vault_store = store
    return SimpleNamespace(
        store=store,
        project_id=project_id,
        space_id=space["space_id"],
        space=space,
        tenant_app=tenant_app,
    )


def _ids() -> tuple[str, str]:
    return str(uuid.uuid4()), str(uuid.uuid4())


def _claims(
    env: SimpleNamespace, operation_id: str, request_id: str, attempt_id: str
) -> DelegationClaims:
    return DelegationClaims(
        iss="https://gateway.test",
        aud="vault-private",
        iat=1700000000,
        exp=1700000300,
        jti=str(uuid.uuid4()),
        environment="did-testnet",
        chain_id=97,
        actor_type="memo",
        memo_did=MEMO_DID,
        agent_did=None,
        agent_relation_revision=None,
        app_id=None,
        request_id=request_id,
        attempt_id=attempt_id,
        operation_id=operation_id,
        phase="execute",
        owner_memo_did=MEMO_DID,
        space_id=env.space_id,
        project_ids=[env.project_id],
        grant_id=None,
        grant_revision=None,
        billing_authorization_id=None,
        method="POST",
        path="/api/v1/integrations/gateway/requests",
        body_sha256=None,
    )


def _web_payload(
    request_id: str, title: str = "W6A Artifact Web Page"
) -> dict[str, Any]:
    return {
        "schema_version": "memo-plugins.capture/1",
        "request_id": request_id,
        "record_type": "web_page",
        "captured_at": "2026-11-23T02:10:00.000Z",
        "client": {"name": "memo-plugins", "version": "0.1.0"},
        "source": {
            "kind": "web",
            "url": "https://example.com/w6a/artifact-flow",
            "domain": "example.com",
            "title": title,
            "lang": "en",
        },
        "capture": {
            "mode": "page",
            "scope": "当前页已加载内容",
            "status": "complete",
            "truncated": False,
            "extraction": "structured",
            "total_units": 2,
            "selected_units": 2,
        },
        "blocks": [
            {"id": "b1", "order": 1, "type": "heading", "level": 1, "text": title},
            {
                "id": "b2",
                "order": 2,
                "type": "paragraph",
                "text": "W6A original artifact bytes and Data DID binding.",
            },
        ],
    }


def _agent_payload(request_id: str) -> dict[str, Any]:
    return {
        "schema_version": "memo-plugins.capture/1",
        "request_id": request_id,
        "record_type": "agent_conversation",
        "captured_at": "2026-11-23T02:15:00.000Z",
        "client": {"name": "memo-plugins", "version": "0.1.0"},
        "source": {
            "kind": "ai_platform",
            "platform": "chatgpt",
            "url": "https://chatgpt.com/c/w6a-artifact-conversation",
            "title": "W6A Agent Conversation Artifact",
            "conversation_id": "w6a-artifact-conversation",
        },
        "capture": {
            "mode": "conversation",
            "scope": "当前对话",
            "status": "complete",
            "truncated": False,
            "total_units": 2,
            "selected_units": 2,
        },
        "messages": [
            {
                "id": "m1",
                "source_message_id": "s1",
                "order": 1,
                "role": "user",
                "content": "Who owns captured conversation bytes?",
            },
            {
                "id": "m2",
                "source_message_id": "s2",
                "order": 2,
                "role": "assistant",
                "content": "The owner does, with immutable artifact versions.",
            },
        ],
    }


def _link_input(
    *,
    content_sha256: str,
    byte_length: str,
    data_did: str = DATA_DID,
    transaction_hash: str = "0x" + "ab" * 32,
) -> dict[str, Any]:
    return {
        "registration_request_id": str(uuid.uuid4()),
        "data_did": data_did,
        "data_did_version": 1,
        "chain_id": 97,
        "registry_address": "0x" + "11" * 20,
        "transaction_hash": transaction_hash,
        "finalized_block": "123456",
        "content_sha256": content_sha256,
        "digest": "0x" + "cd" * 32,
        "byte_length": byte_length,
        "verified_at": "2026-12-22T09:15:04Z",
    }


@pytest.mark.asyncio
async def test_capture_web_artifact_flow_download_and_data_did_link(
    env: SimpleNamespace,
) -> None:
    payload = _web_payload("req-w6a-web-1")
    request_id, attempt_id = _ids()
    status, delivery, _ = await op_capture_web(
        env.tenant_app,
        space=env.space,
        project_id=env.project_id,
        claims=_claims(env, "capture.web", request_id, attempt_id),
        request_id=request_id,
        attempt_id=attempt_id,
        raw_input={"payload": payload},
    )
    assert status == 201
    record_id = delivery["record_id"]
    artifact_id = record_id
    html_file = env.store.data_vault_dir / record_id / "page.html"
    raw = html_file.read_bytes()
    expected_sha = sha256_hex(raw)
    # 保留旧字段兼容性，同时附带原字节摘要与版本追踪字段。
    assert delivery["artifact_id"] is None
    assert delivery["artifact_version"] == "v1"
    assert delivery["content_sha256"] == expected_sha

    with env.store.connect() as db:
        rows = db.execute(
            "SELECT * FROM vault_artifact_versions ORDER BY rowid ASC"
        ).fetchall()
    assert len(rows) == 1
    row = rows[0]
    assert row["artifact_id"] == artifact_id
    assert row["version_id"] == "v1"
    assert row["space_id"] == env.space_id
    assert row["project_id"] == env.project_id
    assert row["kind"] == "web_page"
    assert row["name"] == payload["source"]["title"]
    assert row["media_type"] == "text/html"
    assert row["source_kind"] == "plugin_capture"
    assert row["source_ref_id"] == "req-w6a-web-1"
    assert row["source_uri"] == payload["source"]["url"]
    assert row["content_sha256"] == expected_sha
    assert row["byte_length"] == str(len(raw))
    assert row["blob_relpath"] == f"gateway_artifacts/{artifact_id}/v1.bin"
    assert (env.store.data_dir / row["blob_relpath"]).read_bytes() == raw

    list_req, list_att = _ids()
    list_status, page, _ = op_artifact_list(
        env.store,
        space=env.space,
        request_id=list_req,
        attempt_id=list_att,
        raw_input={},
    )
    assert list_status == 200
    assert len(page["items"]) == 1
    summary = page["items"][0]
    assert summary["artifact_id"] == artifact_id
    assert summary["space_id"] == env.space_id
    assert summary["project_id"] == env.project_id
    assert summary["current_version"]["version_id"] == "v1"
    assert summary["current_version"]["content_sha256"] == expected_sha
    assert summary["current_version"]["source_uri"] == payload["source"]["url"]

    desc_req, desc_att = _ids()
    desc_status, described, _ = op_artifact_describe(
        env.store,
        space=env.space,
        request_id=desc_req,
        attempt_id=desc_att,
        artifact_id=artifact_id,
        version_id="v1",
    )
    assert desc_status == 200
    assert described["artifact_id"] == artifact_id
    assert described["version_id"] == "v1"
    assert described["name"] == payload["source"]["title"]
    assert described["media_type"] == "text/html"
    assert described["content_sha256"] == expected_sha
    assert described["byte_length"] == str(len(raw))
    assert described["source_uri"] == payload["source"]["url"]
    assert described["data_did"] is None
    assert described["registration_status"] == "unregistered"

    dl_req, dl_att = _ids()
    dl_status, downloaded, _ = op_artifact_download(
        env.store,
        space=env.space,
        request_id=dl_req,
        attempt_id=dl_att,
        artifact_id=artifact_id,
        version_id="v1",
    )
    assert dl_status == 200
    assert downloaded["bytes"] == raw
    assert downloaded["content_sha256"] == expected_sha
    assert sha256_hex(downloaded["bytes"]) == expected_sha
    assert downloaded["byte_length"] == str(len(raw))

    link_input = _link_input(
        content_sha256=expected_sha, byte_length=str(len(raw))
    )
    link_req, link_att = _ids()
    link_status, linked, _ = op_artifact_link_data_did(
        env.store,
        space=env.space,
        request_id=link_req,
        attempt_id=link_att,
        artifact_id=artifact_id,
        version_id="v1",
        raw_input=link_input,
    )
    assert link_status == 200
    assert linked["artifact_id"] == artifact_id
    assert linked["version_id"] == "v1"
    assert linked["data_did"] == DATA_DID
    assert linked["data_did_version"] == 1
    assert linked["registration_status"] == "registered"

    # 同版本同 DID 幂等复用：返回完全相同的 LinkResult。
    replay_req, replay_att = _ids()
    replay_status, replay_link, _ = op_artifact_link_data_did(
        env.store,
        space=env.space,
        request_id=replay_req,
        attempt_id=replay_att,
        artifact_id=artifact_id,
        version_id="v1",
        raw_input=link_input,
    )
    assert replay_status == 200
    assert replay_link == linked

    # 同版本异 DID 冲突：409 DATA_DID_LINK_CONFLICT。
    conflict_input = dict(link_input)
    conflict_input["data_did"] = OTHER_DATA_DID
    with pytest.raises(GatewayContractError) as exc_info:
        op_artifact_link_data_did(
            env.store,
            space=env.space,
            request_id=replay_req,
            attempt_id=replay_att,
            artifact_id=artifact_id,
            version_id="v1",
            raw_input=conflict_input,
        )
    assert exc_info.value.status_code == 409
    assert exc_info.value.code == "DATA_DID_LINK_CONFLICT"

    # 相同采集请求幂等重试：复用既有原件版本，不重复建版本也不覆盖已关联 Data DID。
    retry_req, retry_att = _ids()
    retry_status, retry_delivery, retry_meters = await op_capture_web(
        env.tenant_app,
        space=env.space,
        project_id=env.project_id,
        claims=_claims(env, "capture.web", retry_req, retry_att),
        request_id=retry_req,
        attempt_id=retry_att,
        raw_input={"payload": payload},
    )
    assert retry_status == 200
    assert retry_delivery["idempotent_replay"] is True
    assert retry_delivery["record_id"] == record_id
    assert retry_delivery["artifact_version"] == "v1"
    assert retry_delivery["content_sha256"] == expected_sha
    assert [meter["metric"] for meter in retry_meters] == [
        "operation_completed_count"
    ]
    with env.store.connect() as db:
        assert (
            db.execute(
                "SELECT COUNT(*) FROM vault_artifact_versions"
            ).fetchone()[0]
            == 1
        )
        assert (
            db.execute("SELECT COUNT(*) FROM data_vault_records").fetchone()[0]
            == 1
        )
        preserved = db.execute(
            """SELECT data_did, registration_status
               FROM vault_artifact_versions
               WHERE artifact_id = ? AND version_id = 'v1'""",
            (artifact_id,),
        ).fetchone()
    assert preserved["data_did"] == DATA_DID
    assert preserved["registration_status"] == "registered"
    after_req, after_att = _ids()
    after_desc_status, described_after, _ = op_artifact_describe(
        env.store,
        space=env.space,
        request_id=after_req,
        attempt_id=after_att,
        artifact_id=artifact_id,
        version_id="v1",
    )
    assert after_desc_status == 200
    assert described_after["data_did"] == DATA_DID
    assert described_after["registration_status"] == "registered"

    # 重试后仍可按原字节下载并核验摘要。
    redl_req, redl_att = _ids()
    redl_status, redownloaded, _ = op_artifact_download(
        env.store,
        space=env.space,
        request_id=redl_req,
        attempt_id=redl_att,
        artifact_id=artifact_id,
        version_id="v1",
    )
    assert redl_status == 200
    assert redownloaded["bytes"] == raw
    assert redownloaded["content_sha256"] == expected_sha


@pytest.mark.asyncio
async def test_capture_conversation_artifact_flow_and_idempotent_retry(
    env: SimpleNamespace,
) -> None:
    payload = _agent_payload("req-w6a-agent-1")
    request_id, attempt_id = _ids()
    status, delivery, _ = await op_capture_conversation(
        env.tenant_app,
        space=env.space,
        project_id=env.project_id,
        claims=_claims(env, "capture.conversation", request_id, attempt_id),
        request_id=request_id,
        attempt_id=attempt_id,
        raw_input={"payload": payload},
    )
    assert status == 201
    record_id = delivery["record_id"]
    batch_id = delivery["batch_id"]
    artifact_id = record_id
    raw_file = (
        env.store.evidence_dir / batch_id / "plugin-conversation.json"
    )
    raw = raw_file.read_bytes()
    expected_sha = sha256_hex(raw)
    assert delivery["artifact_id"] is None
    assert delivery["artifact_version"] == "v1"
    assert delivery["content_sha256"] == expected_sha

    with env.store.connect() as db:
        rows = db.execute(
            "SELECT * FROM vault_artifact_versions ORDER BY rowid ASC"
        ).fetchall()
    assert len(rows) == 1
    row = rows[0]
    assert row["artifact_id"] == artifact_id
    assert row["version_id"] == "v1"
    assert row["space_id"] == env.space_id
    assert row["project_id"] == env.project_id
    assert row["kind"] == "conversation"
    assert row["name"] == payload["source"]["title"]
    assert row["media_type"] == "application/json"
    assert row["source_kind"] == "plugin_capture"
    assert row["source_ref_id"] == "req-w6a-agent-1"
    assert row["source_uri"] == payload["source"]["url"]
    assert row["content_sha256"] == expected_sha
    assert row["byte_length"] == str(len(raw))
    assert row["blob_relpath"] == f"gateway_artifacts/{artifact_id}/v1.bin"
    assert (env.store.data_dir / row["blob_relpath"]).read_bytes() == raw

    list_req, list_att = _ids()
    list_status, page, _ = op_artifact_list(
        env.store,
        space=env.space,
        request_id=list_req,
        attempt_id=list_att,
        raw_input={"kind": "conversation"},
    )
    assert list_status == 200
    assert [item["artifact_id"] for item in page["items"]] == [artifact_id]
    assert page["items"][0]["current_version"]["content_sha256"] == expected_sha

    desc_req, desc_att = _ids()
    desc_status, described, _ = op_artifact_describe(
        env.store,
        space=env.space,
        request_id=desc_req,
        attempt_id=desc_att,
        artifact_id=artifact_id,
        version_id="v1",
    )
    assert desc_status == 200
    assert described["kind"] == "conversation"
    assert described["content_sha256"] == expected_sha
    assert described["byte_length"] == str(len(raw))

    dl_req, dl_att = _ids()
    dl_status, downloaded, _ = op_artifact_download(
        env.store,
        space=env.space,
        request_id=dl_req,
        attempt_id=dl_att,
        artifact_id=artifact_id,
        version_id="v1",
    )
    assert dl_status == 200
    assert downloaded["bytes"] == raw
    assert downloaded["content_sha256"] == expected_sha

    link_input = _link_input(
        content_sha256=expected_sha, byte_length=str(len(raw))
    )
    link_req, link_att = _ids()
    link_status, linked, _ = op_artifact_link_data_did(
        env.store,
        space=env.space,
        request_id=link_req,
        attempt_id=link_att,
        artifact_id=artifact_id,
        version_id="v1",
        raw_input=link_input,
    )
    assert link_status == 200
    assert linked["data_did"] == DATA_DID
    assert linked["registration_status"] == "registered"

    # 相同对话采集请求幂等重试：复用原件版本与批次，不覆盖 Data DID。
    retry_req, retry_att = _ids()
    retry_status, retry_delivery, retry_meters = await op_capture_conversation(
        env.tenant_app,
        space=env.space,
        project_id=env.project_id,
        claims=_claims(
            env, "capture.conversation", retry_req, retry_att
        ),
        request_id=retry_req,
        attempt_id=retry_att,
        raw_input={"payload": payload},
    )
    assert retry_status == 200
    assert retry_delivery["idempotent_replay"] is True
    assert retry_delivery["record_id"] == record_id
    assert retry_delivery["batch_id"] == batch_id
    assert retry_delivery["artifact_version"] == "v1"
    assert retry_delivery["content_sha256"] == expected_sha
    assert [meter["metric"] for meter in retry_meters] == [
        "operation_completed_count"
    ]
    with env.store.connect() as db:
        assert (
            db.execute(
                "SELECT COUNT(*) FROM vault_artifact_versions"
            ).fetchone()[0]
            == 1
        )
        assert (
            db.execute("SELECT COUNT(*) FROM import_batches").fetchone()[0] == 1
        )
        assert (
            db.execute(
                "SELECT COUNT(*) FROM normalized_messages"
            ).fetchone()[0]
            == 2
        )
        preserved = db.execute(
            """SELECT data_did, registration_status
               FROM vault_artifact_versions
               WHERE artifact_id = ? AND version_id = 'v1'""",
            (artifact_id,),
        ).fetchone()
    assert preserved["data_did"] == DATA_DID
    assert preserved["registration_status"] == "registered"

    # 同版本同 DID 仍幂等，异 DID 仍 409 冲突。
    replay_req, replay_att = _ids()
    replay_status, replay_link, _ = op_artifact_link_data_did(
        env.store,
        space=env.space,
        request_id=replay_req,
        attempt_id=replay_att,
        artifact_id=artifact_id,
        version_id="v1",
        raw_input=link_input,
    )
    assert replay_status == 200
    assert replay_link == linked
    conflict_input = dict(link_input)
    conflict_input["data_did"] = OTHER_DATA_DID
    with pytest.raises(GatewayContractError) as exc_info:
        op_artifact_link_data_did(
            env.store,
            space=env.space,
            request_id=replay_req,
            attempt_id=replay_att,
            artifact_id=artifact_id,
            version_id="v1",
            raw_input=conflict_input,
        )
    assert exc_info.value.status_code == 409
    assert exc_info.value.code == "DATA_DID_LINK_CONFLICT"


@pytest.mark.asyncio
async def test_import_create_artifact_flow_and_idempotent_retry(
    env: SimpleNamespace,
) -> None:
    raw = (
        b'{"messages":[{"role":"user","content":"W6A import artifact"},'
        b'{"role":"assistant","content":"Stored with immutable version"}]}'
    )
    expected_sha = sha256_hex(raw)
    preview_req, preview_att = _ids()
    preview_status, preview, _ = await op_import_preview(
        env.tenant_app,
        space=env.space,
        project_id=env.project_id,
        transfer_id="tr_w6a_1",
        request_id=preview_req,
        attempt_id=preview_att,
        raw_input={
            "source": {"kind": "transfer", "transfer_id": "tr_w6a_1"},
            "filename": "artifact-chat.json",
        },
        transfer_bytes=(raw, "application/json", expected_sha),
    )
    assert preview_status == 200
    assert preview["content_sha256"] == expected_sha
    assert preview["importable"] is True

    create_req, create_att = _ids()
    raw_input = {
        "source": {"kind": "transfer", "transfer_id": "tr_w6a_1"},
        "preview_id": preview["preview_id"],
        "extract": False,
    }
    create_status, job, create_meters = await op_import_create(
        env.tenant_app,
        space=env.space,
        project_id=env.project_id,
        transfer_id="tr_w6a_1",
        request_id=create_req,
        attempt_id=create_att,
        raw_input=raw_input,
    )
    assert create_status == 202
    batch_id = job["batch_id"]
    artifact_id = batch_id
    archived = env.store.evidence_dir / batch_id / "artifact-chat.json"
    assert archived.is_file()
    assert archived.read_bytes() == raw
    assert {meter["metric"] for meter in create_meters} == {
        "accepted_record_count",
        "ingested_bytes",
        "document_count",
    }

    with env.store.connect() as db:
        rows = db.execute(
            "SELECT * FROM vault_artifact_versions ORDER BY rowid ASC"
        ).fetchall()
    assert len(rows) == 1
    row = rows[0]
    assert row["artifact_id"] == artifact_id
    assert row["version_id"] == "v1"
    assert row["space_id"] == env.space_id
    assert row["project_id"] == env.project_id
    assert row["kind"] == "document"
    assert row["name"] == "artifact-chat.json"
    assert row["media_type"] == "application/json"
    assert row["source_kind"] == "gateway_import"
    assert row["source_ref_id"] == "tr_w6a_1"
    assert row["source_uri"] == "gateway-transfer://tr_w6a_1"
    assert row["content_sha256"] == expected_sha
    assert row["byte_length"] == str(len(raw))
    assert row["blob_relpath"] == f"gateway_artifacts/{artifact_id}/v1.bin"
    assert (env.store.data_dir / row["blob_relpath"]).read_bytes() == raw

    list_req, list_att = _ids()
    list_status, page, _ = op_artifact_list(
        env.store,
        space=env.space,
        request_id=list_req,
        attempt_id=list_att,
        raw_input={"kind": "document"},
    )
    assert list_status == 200
    assert [item["artifact_id"] for item in page["items"]] == [artifact_id]
    assert page["items"][0]["current_version"]["content_sha256"] == expected_sha

    desc_req, desc_att = _ids()
    desc_status, described, _ = op_artifact_describe(
        env.store,
        space=env.space,
        request_id=desc_req,
        attempt_id=desc_att,
        artifact_id=artifact_id,
        version_id="v1",
    )
    assert desc_status == 200
    assert described["name"] == "artifact-chat.json"
    assert described["content_sha256"] == expected_sha
    assert described["source_uri"] == "gateway-transfer://tr_w6a_1"

    dl_req, dl_att = _ids()
    dl_status, downloaded, _ = op_artifact_download(
        env.store,
        space=env.space,
        request_id=dl_req,
        attempt_id=dl_att,
        artifact_id=artifact_id,
        version_id="v1",
    )
    assert dl_status == 200
    assert downloaded["bytes"] == raw
    assert downloaded["content_sha256"] == expected_sha

    link_input = _link_input(
        content_sha256=expected_sha, byte_length=str(len(raw))
    )
    link_req, link_att = _ids()
    link_status, linked, _ = op_artifact_link_data_did(
        env.store,
        space=env.space,
        request_id=link_req,
        attempt_id=link_att,
        artifact_id=artifact_id,
        version_id="v1",
        raw_input=link_input,
    )
    assert link_status == 200
    assert linked["data_did"] == DATA_DID
    assert linked["registration_status"] == "registered"

    # 相同导入请求幂等重试：复用既有任务/批次/原件版本，不覆盖已关联 Data DID。
    _replay_req, replay_att = _ids()
    replay_status, replay_job, replay_meters = await op_import_create(
        env.tenant_app,
        space=env.space,
        project_id=env.project_id,
        transfer_id="tr_w6a_1",
        request_id=create_req,
        attempt_id=replay_att,
        raw_input=raw_input,
    )
    assert replay_status == 202
    assert replay_job == job
    assert {meter["metric"] for meter in replay_meters} == {
        "accepted_record_count",
        "ingested_bytes",
        "document_count",
    }
    assert replay_meters[0]["attempt_id"] == replay_att
    with env.store.connect() as db:
        assert (
            db.execute(
                "SELECT COUNT(*) FROM vault_artifact_versions"
            ).fetchone()[0]
            == 1
        )
        assert db.execute("SELECT COUNT(*) FROM gateway_jobs").fetchone()[0] == 1
        assert (
            db.execute("SELECT COUNT(*) FROM import_batches").fetchone()[0] == 1
        )
        assert (
            db.execute("SELECT COUNT(*) FROM evidence_files").fetchone()[0] == 1
        )
        preserved = db.execute(
            """SELECT data_did, registration_status
               FROM vault_artifact_versions
               WHERE artifact_id = ? AND version_id = 'v1'""",
            (artifact_id,),
        ).fetchone()
    assert preserved["data_did"] == DATA_DID
    assert preserved["registration_status"] == "registered"

    # 同 request_id 但不同导入来源：409 IDEMPOTENCY_CONFLICT，不新增批次或原件版本。
    with pytest.raises(GatewayContractError) as exc_info:
        await op_import_create(
            env.tenant_app,
            space=env.space,
            project_id=env.project_id,
            transfer_id="tr_w6a_other",
            request_id=create_req,
            attempt_id=str(uuid.uuid4()),
            raw_input={
                "source": {"kind": "transfer", "transfer_id": "tr_w6a_other"},
                "preview_id": preview["preview_id"],
                "extract": False,
            },
        )
    assert exc_info.value.status_code == 409
    assert exc_info.value.code == "IDEMPOTENCY_CONFLICT"
    with env.store.connect() as db:
        assert (
            db.execute(
                "SELECT COUNT(*) FROM vault_artifact_versions"
            ).fetchone()[0]
            == 1
        )
        assert (
            db.execute("SELECT COUNT(*) FROM import_batches").fetchone()[0] == 1
        )
