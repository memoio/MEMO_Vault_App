"""Vault Gateway 接入适配层（P0-B）：插件采集、回执与本人记忆/候选审核操作测试。"""

from __future__ import annotations

import sqlite3
import uuid
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import FastAPI

from everos.entrypoints.memo_vault.adapter import EverOSMemoryRecord, EverOSMemoryRef
from everos.entrypoints.memo_vault.gateway_integration import ops_capture
from everos.entrypoints.memo_vault.gateway_integration.ops_capture import (
    op_capture_conversation,
    op_capture_extract,
    op_capture_list,
    op_capture_status,
    op_capture_web,
)
from everos.entrypoints.memo_vault.gateway_integration.ops_memories import (
    op_candidate_confirm,
    op_candidate_list,
    op_candidate_reject,
    op_memory_delete,
    op_memory_detail,
    op_memory_list,
    op_memory_update,
    op_memory_withdraw,
)
from everos.entrypoints.memo_vault.gateway_integration.schemas import (
    DelegationClaims,
    GatewayContractError,
    MeterEvent,
)
from everos.entrypoints.memo_vault.storage import VaultStore

MEMO_DID = (
    "did:memo:bsc:97:1111111111111111111111111111111111111111:"
    "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
)


class MockEverOSAdapter:
    """模拟 EverOS 适配器：记录发布并维护内存中的规范记忆。"""

    def __init__(self) -> None:
        self.published: list[dict[str, Any]] = []
        self.memories: dict[str, EverOSMemoryRecord] = {}

    async def publish_approved(
        self,
        *,
        memory_id: str,
        scope: str,
        content: str,
        memory_type: str = "atomic_fact",
        metadata: dict[str, object] | None = None,
    ) -> EverOSMemoryRef:
        self.published.append(
            {
                "memory_id": memory_id,
                "scope": scope,
                "content": content,
                "memory_type": memory_type,
                "metadata": metadata,
            }
        )
        everos_id = f"everos_{memory_id}"
        self.memories[everos_id] = EverOSMemoryRecord(
            memory_id=everos_id,
            memory_type=memory_type,  # type: ignore[arg-type]
            content=content,
            timestamp="2026-12-22T09:15:04Z",
            metadata=dict(metadata or {}),
        )
        return EverOSMemoryRef(
            memory_id=everos_id, scope=scope, content=content, revision=1
        )

    async def list_user_memories(
        self,
        *,
        app_id: str,
        project_id: str,
        user_id: str,
        memory_type: str,
    ) -> list[EverOSMemoryRecord]:
        return [
            record
            for record in self.memories.values()
            if record.memory_type == memory_type
        ]

    async def get_user_memory(
        self,
        *,
        app_id: str,
        project_id: str,
        user_id: str,
        memory_id: str,
        memory_type: str,
    ) -> EverOSMemoryRecord | None:
        return self.memories.get(memory_id)

    async def apply_memory_lifecycle(
        self,
        *,
        candidate_id: str,
        memory_id: str,
        app_id: str,
        project_id: str,
        user_id: str,
        memory_type: str,
        action: str,
        expected_revision: int,
        content: str | None = None,
    ) -> dict[str, object]:
        record = self.memories.get(memory_id)
        target = {"correct": "active", "withdraw": "withdrawn", "delete": "deleted"}[
            action
        ]
        if record is not None and action == "correct" and content is not None:
            record = EverOSMemoryRecord(
                memory_id=record.memory_id,
                memory_type=record.memory_type,
                content=content,
                timestamp=record.timestamp,
                metadata=record.metadata,
            )
            self.memories[memory_id] = record
        return {
            "lifecycle_status": target,
            "revision": expected_revision + 1,
            "content": record.content if record is not None else (content or ""),
        }


@pytest.fixture()
def env(tmp_path: Path) -> SimpleNamespace:
    """创建真实租户 VaultStore、真实项目与 Mock EverOS 适配器。"""
    store = VaultStore(tmp_path / "vault-data")
    store.initialize()
    project = store.create_project(
        name="Gateway 开发", parent_project_id=None, description="接口设计资料"
    )
    project_id = str(project["project_id"])
    space = {
        "space_id": "vs_codex_gateway01",
        "owner_memo_did": MEMO_DID,
        "client_space_key": "codex-main",
        "platform": "codex",
        "display_name": "Codex 工作记忆",
        "description": "工作记忆",
        "agent_did": None,
        "project_ids": [project_id],
        "revision": 1,
        "status": "active",
        "created_at": "2026-12-22T09:15:04Z",
        "updated_at": "2026-12-22T09:15:04Z",
    }
    adapter = MockEverOSAdapter()
    tenant_app = FastAPI()
    tenant_app.state.vault_store = store
    tenant_app.state.everos_adapter = adapter
    return SimpleNamespace(
        store=store,
        project_id=project_id,
        space_id=space["space_id"],
        space=space,
        adapter=adapter,
        tenant_app=tenant_app,
    )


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
    request_id: str = "req-web-1",
    title: str = "Understanding Verifiable Data Ownership",
) -> dict[str, Any]:
    return {
        "schema_version": "memo-plugins.capture/1",
        "request_id": request_id,
        "record_type": "web_page",
        "captured_at": "2026-11-23T02:10:00.000Z",
        "client": {"name": "memo-plugins", "version": "0.1.0"},
        "source": {
            "kind": "web",
            "url": "https://example.com/research/data-ownership",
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
            "total_units": 3,
            "selected_units": 3,
        },
        "blocks": [
            {"id": "b1", "order": 1, "type": "heading", "level": 1, "text": title},
            {
                "id": "b2",
                "order": 2,
                "type": "paragraph",
                "text": "User-owned data provenance.",
            },
        ],
    }


def _agent_payload(request_id: str = "req-agent-1") -> dict[str, Any]:
    return {
        "schema_version": "memo-plugins.capture/1",
        "request_id": request_id,
        "record_type": "agent_conversation",
        "captured_at": "2026-11-23T02:15:00.000Z",
        "client": {"name": "memo-plugins", "version": "0.1.0"},
        "source": {
            "kind": "ai_platform",
            "platform": "chatgpt",
            "url": "https://chatgpt.com/c/6f1c2d9e-1234-4abc-9def-0123456789ab",
            "title": "Agent memory and ownership",
            "conversation_id": "6f1c2d9e-1234-4abc-9def-0123456789ab",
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
                "content": "Who owns agent memory?",
            },
            {
                "id": "m2",
                "source_message_id": "s2",
                "order": 2,
                "role": "assistant",
                "content": "The user owns and controls it.",
            },
        ],
    }


async def _expect_error(
    awaitable: Any, *, status: int, code: str
) -> GatewayContractError:
    """断言异步操作抛出指定契约错误。"""
    with pytest.raises(GatewayContractError) as exc_info:
        await awaitable
    assert exc_info.value.status_code == status
    assert exc_info.value.code == code
    return exc_info.value


def _validate_meters(meters: list[dict[str, Any]]) -> None:
    """确认计量事件满足契约 MeterEvent 全字段约束。"""
    for meter in meters:
        MeterEvent.model_validate(meter)


def _seed_candidate(
    store: VaultStore,
    project_id: str,
    content: str,
    *,
    kind: str = "fact",
    memory_type: str = "atomic_fact",
) -> str:
    """向租户库插入一条手工 pending 候选（与 routes.candidates 手工新增结构一致）。"""
    identity = store.get_identity()
    candidate_id = uuid.uuid4().hex
    batch_id = f"manual_{candidate_id}"
    scope = f"{identity['app_id']}/{project_id}/users/{identity['user_id']}"
    now = datetime.now(UTC).isoformat()
    with store.connect() as connection:
        connection.execute("BEGIN IMMEDIATE")
        connection.execute(
            """INSERT INTO import_batches
               (id, source_name, file_sha256, namespace, status,
                extraction_status, source_type, original_filename, app_id,
                project_id, user_id, agent_id, raw_relpath)
               VALUES (?, 'manual', '', ?, 'manual', 'not_applicable',
                       'manual', '人工新增', ?, ?, ?, ?, '')""",
            (
                batch_id,
                project_id,
                identity["app_id"],
                project_id,
                identity["user_id"],
                identity["agent_id"],
            ),
        )
        connection.execute(
            """INSERT INTO candidates
               (id, batch_id, everos_scope, kind, memory_type, metadata_json, content,
                status, evidence_kind, external_use, origin, target_project_id,
                validity_days, created_at, updated_at, revision)
               VALUES (?, ?, ?, ?, ?, ?, ?, 'pending', 'human_authored', 'ask',
                       'manual', NULL, NULL, ?, ?, 1)""",
            (
                candidate_id,
                batch_id,
                scope,
                kind,
                memory_type,
                None,
                content,
                now,
                now,
            ),
        )
    return candidate_id


async def _confirm_memory(env: SimpleNamespace, content: str) -> str:
    """通过 candidate.confirm 走真实确认流程创建一条记忆。"""
    candidate_id = _seed_candidate(env.store, env.project_id, content)
    request_id = str(uuid.uuid4())
    attempt_id = str(uuid.uuid4())
    status, decision, meters = await op_candidate_confirm(
        env.tenant_app,
        space=env.space,
        candidate_id=candidate_id,
        target_project_id=env.project_id,
        request_id=request_id,
        attempt_id=attempt_id,
        raw_input={
            "revision": 1,
            "kind": "fact",
            "evidence_kind": "human_authored",
        },
    )
    assert status == 200
    assert decision["status"] == "confirmed"
    assert decision["memory_id"] == candidate_id
    assert {meter["metric"] for meter in meters} == {
        "operation_completed_count",
        "created_memory_count",
    }
    return candidate_id


# --- capture.web 插件采集 ---


@pytest.mark.asyncio
async def test_capture_web_ingest_idempotency_metering_and_validation(
    env: SimpleNamespace,
) -> None:
    payload = _web_payload("req-web-1")
    request_id = str(uuid.uuid4())
    attempt_id = str(uuid.uuid4())

    status, delivery, meters = await op_capture_web(
        env.tenant_app,
        space=env.space,
        project_id=env.project_id,
        claims=_claims(env, "capture.web", request_id, attempt_id),
        request_id=request_id,
        attempt_id=attempt_id,
        raw_input={"payload": payload},
    )
    assert status == 201
    assert delivery["capture_request_id"] == "req-web-1"
    assert delivery["gateway_request_id"] == request_id
    assert delivery["record_id"].startswith("MEMO-")
    assert delivery["batch_id"] is None
    assert delivery["space_id"] == env.space_id
    assert delivery["project_id"] == env.project_id
    assert delivery["target_vault"] == "data_vault"
    assert delivery["record_type"] == "web_page"
    assert delivery["storage_format"] == "html"
    assert delivery["title"] == "Understanding Verifiable Data Ownership"
    assert delivery["source_url"] == payload["source"]["url"]
    assert delivery["unit_count"] == 3
    assert delivery["status"] == "archived"
    assert delivery["extraction_status"] == "not_applicable"
    assert delivery["candidate_count"] == 0
    assert delivery["supports_memory_extraction"] is False
    assert delivery["artifact_id"] is None
    assert delivery["idempotent_replay"] is False
    assert delivery["job_id"] is None
    assert delivery["error_code"] is None
    assert delivery["error_message"] is None
    assert delivery["archived_at"]

    # 完整 HTML 原件落盘且未写入 UMIF 表
    html_path = env.store.data_vault_dir / delivery["record_id"] / "page.html"
    assert html_path.is_file()
    html_text = html_path.read_text(encoding="utf-8")
    assert "<!DOCTYPE html>" in html_text
    assert "User-owned data provenance." in html_text
    with env.store.connect() as connection:
        assert (
            connection.execute("SELECT COUNT(*) FROM import_batches").fetchone()[0] == 0
        )
        assert (
            connection.execute("SELECT COUNT(*) FROM normalized_messages").fetchone()[0]
            == 0
        )

    # 新记录计量：accepted_record_count(record) + ingested_bytes(byte)
    _validate_meters(meters)
    meter_map = {meter["metric"]: meter for meter in meters}
    assert set(meter_map) == {"accepted_record_count", "ingested_bytes"}
    assert meter_map["accepted_record_count"]["quantity"] == "1"
    assert meter_map["accepted_record_count"]["unit"] == "record"
    assert meter_map["ingested_bytes"]["quantity"] == str(html_path.stat().st_size)
    assert meter_map["ingested_bytes"]["unit"] == "byte"

    # 幂等重放：200 + idempotent_replay + operation_completed_count
    replay_request_id = str(uuid.uuid4())
    replay_attempt_id = str(uuid.uuid4())
    replay_status, replay_delivery, replay_meters = await op_capture_web(
        env.tenant_app,
        space=env.space,
        project_id=env.project_id,
        claims=_claims(env, "capture.web", replay_request_id, replay_attempt_id),
        request_id=replay_request_id,
        attempt_id=replay_attempt_id,
        raw_input={"payload": _web_payload("req-web-1")},
    )
    assert replay_status == 200
    assert replay_delivery["idempotent_replay"] is True
    assert replay_delivery["record_id"] == delivery["record_id"]
    assert replay_delivery["gateway_request_id"] == request_id
    _validate_meters(replay_meters)
    assert [meter["metric"] for meter in replay_meters] == ["operation_completed_count"]
    assert replay_meters[0]["quantity"] == "1"
    assert replay_meters[0]["unit"] == "call"

    # 同请求 ID 不同快照：409 IDEMPOTENCY_CONFLICT
    await _expect_error(
        op_capture_web(
            env.tenant_app,
            space=env.space,
            project_id=env.project_id,
            claims=_claims(env, "capture.web", replay_request_id, replay_attempt_id),
            request_id=replay_request_id,
            attempt_id=replay_attempt_id,
            raw_input={"payload": _web_payload("req-web-1", title="Changed Title")},
        ),
        status=409,
        code="IDEMPOTENCY_CONFLICT",
    )

    # 严格校验：空 blocks / schema_version / record_type / source.url / 信封未知字段
    empty_payload = _web_payload("req-web-empty")
    empty_payload["blocks"] = []
    req_id, att_id = str(uuid.uuid4()), str(uuid.uuid4())
    await _expect_error(
        op_capture_web(
            env.tenant_app,
            space=env.space,
            project_id=env.project_id,
            claims=_claims(env, "capture.web", req_id, att_id),
            request_id=req_id,
            attempt_id=att_id,
            raw_input={"payload": empty_payload},
        ),
        status=422,
        code="EMPTY_PAYLOAD",
    )

    bad_schema = _web_payload("req-web-schema")
    bad_schema["schema_version"] = "memo-plugins.capture/2"
    req_id, att_id = str(uuid.uuid4()), str(uuid.uuid4())
    await _expect_error(
        op_capture_web(
            env.tenant_app,
            space=env.space,
            project_id=env.project_id,
            claims=_claims(env, "capture.web", req_id, att_id),
            request_id=req_id,
            attempt_id=att_id,
            raw_input={"payload": bad_schema},
        ),
        status=422,
        code="INVALID_SCHEMA_VERSION",
    )

    req_id, att_id = str(uuid.uuid4()), str(uuid.uuid4())
    await _expect_error(
        op_capture_web(
            env.tenant_app,
            space=env.space,
            project_id=env.project_id,
            claims=_claims(env, "capture.web", req_id, att_id),
            request_id=req_id,
            attempt_id=att_id,
            raw_input={"payload": _agent_payload("req-web-mismatch")},
        ),
        status=422,
        code="RECORD_TYPE_MISMATCH",
    )

    bad_source = _web_payload("req-web-source")
    bad_source["source"]["url"] = "not-a-url"
    req_id, att_id = str(uuid.uuid4()), str(uuid.uuid4())
    await _expect_error(
        op_capture_web(
            env.tenant_app,
            space=env.space,
            project_id=env.project_id,
            claims=_claims(env, "capture.web", req_id, att_id),
            request_id=req_id,
            attempt_id=att_id,
            raw_input={"payload": bad_source},
        ),
        status=422,
        code="INVALID_SOURCE",
    )

    req_id, att_id = str(uuid.uuid4()), str(uuid.uuid4())
    await _expect_error(
        op_capture_web(
            env.tenant_app,
            space=env.space,
            project_id=env.project_id,
            claims=_claims(env, "capture.web", req_id, att_id),
            request_id=req_id,
            attempt_id=att_id,
            raw_input={"payload": _web_payload("req-web-extra"), "extra": 1},
        ),
        status=422,
        code="INVALID_ARGUMENTS",
    )

    # Data Vault 触发提取返回 422 EXTRACTION_NOT_SUPPORTED_FOR_DATA_VAULT
    req_id, att_id = str(uuid.uuid4()), str(uuid.uuid4())
    await _expect_error(
        op_capture_extract(
            env.tenant_app,
            space=env.space,
            claims=_claims(env, "capture.extract", req_id, att_id),
            request_id=req_id,
            attempt_id=att_id,
            capture_request_id="req-web-1",
        ),
        status=422,
        code="EXTRACTION_NOT_SUPPORTED_FOR_DATA_VAULT",
    )

    # capture.status 查询单条投递
    req_id, att_id = str(uuid.uuid4()), str(uuid.uuid4())
    status, queried, meters = await op_capture_status(
        env.tenant_app,
        space_lookup={env.project_id: env.space_id},
        claims=_claims(env, "capture.status", req_id, att_id),
        request_id=req_id,
        attempt_id=att_id,
        capture_request_id="req-web-1",
    )
    assert status == 200
    assert queried["record_id"] == delivery["record_id"]
    assert queried["capture_request_id"] == "req-web-1"
    assert queried["gateway_request_id"] == request_id
    assert queried["space_id"] == env.space_id
    assert [meter["metric"] for meter in meters] == ["operation_completed_count"]


# --- capture.conversation / list / status / extract 对话采集与回执 ---


@pytest.mark.asyncio
async def test_capture_conversation_umif_list_status_and_extract(
    env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    payload = _agent_payload("req-agent-1")
    request_id = str(uuid.uuid4())
    attempt_id = str(uuid.uuid4())
    status, delivery, meters = await op_capture_conversation(
        env.tenant_app,
        space=env.space,
        project_id=env.project_id,
        claims=_claims(env, "capture.conversation", request_id, attempt_id),
        request_id=request_id,
        attempt_id=attempt_id,
        raw_input={"payload": payload},
    )
    assert status == 201
    assert delivery["capture_request_id"] == "req-agent-1"
    assert delivery["gateway_request_id"] == request_id
    assert delivery["record_id"].startswith("MEMO-")
    batch_id = delivery["batch_id"]
    assert batch_id
    assert delivery["space_id"] == env.space_id
    assert delivery["project_id"] == env.project_id
    assert delivery["target_vault"] == "agent_vault"
    assert delivery["record_type"] == "agent_conversation"
    assert delivery["storage_format"] == "umif"
    assert delivery["supports_memory_extraction"] is True
    assert delivery["status"] == "archived"
    assert delivery["extraction_status"] == "not_started"
    assert delivery["candidate_count"] == 0
    assert delivery["idempotent_replay"] is False
    assert delivery["artifact_id"] is None

    raw_file = env.store.evidence_dir / batch_id / "plugin-conversation.json"
    assert raw_file.is_file()
    assert (env.store.evidence_dir / batch_id / "umif" / "manifest.json").is_file()
    with env.store.connect() as connection:
        batch = connection.execute(
            "SELECT * FROM import_batches WHERE id = ?", (batch_id,)
        ).fetchone()
        assert batch is not None
        assert batch["source_type"] == "plugin_agent"
        assert batch["project_id"] == env.project_id
        assert (
            connection.execute(
                "SELECT COUNT(*) FROM normalized_messages WHERE batch_id = ?",
                (batch_id,),
            ).fetchone()[0]
            == 2
        )

    meter_map = {meter["metric"]: meter for meter in meters}
    _validate_meters(meters)
    assert set(meter_map) == {
        "accepted_record_count",
        "ingested_bytes",
        "document_count",
    }
    assert meter_map["accepted_record_count"]["quantity"] == "1"
    assert meter_map["accepted_record_count"]["unit"] == "record"
    assert meter_map["ingested_bytes"]["quantity"] == str(raw_file.stat().st_size)
    assert meter_map["ingested_bytes"]["unit"] == "byte"
    assert meter_map["document_count"]["quantity"] == "1"
    assert meter_map["document_count"]["unit"] == "document"

    # 幂等重放返回 200
    replay_request_id = str(uuid.uuid4())
    replay_attempt_id = str(uuid.uuid4())
    replay_status, replay_delivery, replay_meters = await op_capture_conversation(
        env.tenant_app,
        space=env.space,
        project_id=env.project_id,
        claims=_claims(
            env, "capture.conversation", replay_request_id, replay_attempt_id
        ),
        request_id=replay_request_id,
        attempt_id=replay_attempt_id,
        raw_input={"payload": _agent_payload("req-agent-1")},
    )
    assert replay_status == 200
    assert replay_delivery["idempotent_replay"] is True
    assert replay_delivery["record_id"] == delivery["record_id"]
    assert replay_delivery["batch_id"] == batch_id
    assert [meter["metric"] for meter in replay_meters] == ["operation_completed_count"]

    # capture.list 返回该投递
    req_id, att_id = str(uuid.uuid4()), str(uuid.uuid4())
    status, page, meters = await op_capture_list(
        env.tenant_app,
        spaces=[env.space],
        claims=_claims(env, "capture.list", req_id, att_id),
        request_id=req_id,
        attempt_id=att_id,
        raw_input={},
    )
    assert status == 200
    assert len(page["items"]) == 1
    assert page["items"][0]["record_id"] == delivery["record_id"]
    assert page["next_cursor"] is None
    assert [meter["metric"] for meter in meters] == ["operation_completed_count"]

    # record_type 过滤
    status, page_web, _ = await op_capture_list(
        env.tenant_app,
        spaces=[env.space],
        claims=_claims(env, "capture.list", req_id, att_id),
        request_id=req_id,
        attempt_id=att_id,
        raw_input={"record_type": "web_page"},
    )
    assert status == 200
    assert page_web["items"] == []

    # 空间外项目过滤返回 403
    await _expect_error(
        op_capture_list(
            env.tenant_app,
            spaces=[env.space],
            claims=_claims(env, "capture.list", req_id, att_id),
            request_id=req_id,
            attempt_id=att_id,
            raw_input={},
            project_id="personal",
        ),
        status=403,
        code="PROJECT_SCOPE_DENIED",
    )

    # capture.status 查询
    req_id, att_id = str(uuid.uuid4()), str(uuid.uuid4())
    status, queried, _ = await op_capture_status(
        env.tenant_app,
        space_lookup={env.project_id: env.space_id},
        claims=_claims(env, "capture.status", req_id, att_id),
        request_id=req_id,
        attempt_id=att_id,
        capture_request_id="req-agent-1",
    )
    assert status == 200
    assert queried["record_id"] == delivery["record_id"]
    assert queried["batch_id"] == batch_id

    # capture.extract：触发后台提取（Mock 掉 start_extraction，避免访问真实 EverOS）
    triggered: list[str] = []

    async def fake_start_extraction(target_batch_id: str, _request: Any) -> Any:
        triggered.append(target_batch_id)
        with env.store.connect() as connection:
            connection.execute(
                "UPDATE import_batches SET extraction_status = 'queued' WHERE id = ?",
                (target_batch_id,),
            )
        return None

    monkeypatch.setattr(ops_capture, "start_extraction", fake_start_extraction)
    req_id, att_id = str(uuid.uuid4()), str(uuid.uuid4())
    status, job, meters = await op_capture_extract(
        env.tenant_app,
        space=env.space,
        claims=_claims(env, "capture.extract", req_id, att_id),
        request_id=req_id,
        attempt_id=att_id,
        capture_request_id="req-agent-1",
    )
    assert status == 202
    assert triggered == [batch_id]
    assert job["job_id"] == batch_id
    assert job["request_id"] == req_id
    assert job["space_id"] == env.space_id
    assert job["project_id"] == env.project_id
    assert job["batch_id"] == batch_id
    assert job["operation_id"] == "capture.extract"
    assert job["status"] == "accepted"
    assert job["progress"] == {"processed": 0, "total": 2}
    assert job["candidate_count"] == 0
    assert job["receipt_id"] is None
    assert job["error"] is None
    assert job["created_at"]
    assert job["updated_at"]
    assert [meter["metric"] for meter in meters] == ["operation_completed_count"]

    # 已排队任务复用原任务，不重复触发
    req_id, att_id = str(uuid.uuid4()), str(uuid.uuid4())
    status, job_again, _ = await op_capture_extract(
        env.tenant_app,
        space=env.space,
        claims=_claims(env, "capture.extract", req_id, att_id),
        request_id=req_id,
        attempt_id=att_id,
        capture_request_id="req-agent-1",
    )
    assert status == 202
    assert len(triggered) == 1
    assert job_again["job_id"] == batch_id
    assert job_again["status"] == "accepted"

    # 运行中/已提取状态映射
    with env.store.connect() as connection:
        connection.execute(
            "UPDATE import_batches SET extraction_status = 'running' WHERE id = ?",
            (batch_id,),
        )
    req_id, att_id = str(uuid.uuid4()), str(uuid.uuid4())
    _, job_running, _ = await op_capture_extract(
        env.tenant_app,
        space=env.space,
        claims=_claims(env, "capture.extract", req_id, att_id),
        request_id=req_id,
        attempt_id=att_id,
        capture_request_id="req-agent-1",
    )
    assert job_running["status"] == "running"

    with env.store.connect() as connection:
        connection.execute(
            "UPDATE import_batches SET extraction_status = 'extracted' WHERE id = ?",
            (batch_id,),
        )
    req_id, att_id = str(uuid.uuid4()), str(uuid.uuid4())
    _, job_done, _ = await op_capture_extract(
        env.tenant_app,
        space=env.space,
        claims=_claims(env, "capture.extract", req_id, att_id),
        request_id=req_id,
        attempt_id=att_id,
        capture_request_id="req-agent-1",
    )
    assert job_done["status"] == "succeeded"
    assert job_done["progress"] == {"processed": 2, "total": 2}
    assert len(triggered) == 1

    # 不存在的投递返回 404 DELIVERY_NOT_FOUND
    req_id, att_id = str(uuid.uuid4()), str(uuid.uuid4())
    await _expect_error(
        op_capture_extract(
            env.tenant_app,
            space=env.space,
            claims=_claims(env, "capture.extract", req_id, att_id),
            request_id=req_id,
            attempt_id=att_id,
            capture_request_id="missing-capture-id",
        ),
        status=404,
        code="DELIVERY_NOT_FOUND",
    )

    # 批次缺失返回 404 IMPORT_BATCH_NOT_FOUND
    missing_batch_request_id = "req-agent-missing-batch"
    req_id, att_id = str(uuid.uuid4()), str(uuid.uuid4())
    _, missing_delivery, _ = await op_capture_conversation(
        env.tenant_app,
        space=env.space,
        project_id=env.project_id,
        claims=_claims(env, "capture.conversation", req_id, att_id),
        request_id=req_id,
        attempt_id=att_id,
        raw_input={"payload": _agent_payload(missing_batch_request_id)},
    )
    missing_batch_id = missing_delivery["batch_id"]
    with sqlite3.connect(env.store.database_path) as connection:
        connection.execute("PRAGMA foreign_keys = OFF")
        connection.execute(
            "DELETE FROM import_batches WHERE id = ?", (missing_batch_id,)
        )
        connection.commit()
    req_id, att_id = str(uuid.uuid4()), str(uuid.uuid4())
    await _expect_error(
        op_capture_extract(
            env.tenant_app,
            space=env.space,
            claims=_claims(env, "capture.extract", req_id, att_id),
            request_id=req_id,
            attempt_id=att_id,
            capture_request_id=missing_batch_request_id,
        ),
        status=404,
        code="IMPORT_BATCH_NOT_FOUND",
    )


# --- candidate.list / reject / confirm 候选审核 ---


@pytest.mark.asyncio
async def test_candidate_list_reject_and_confirm(env: SimpleNamespace) -> None:
    first_candidate = _seed_candidate(
        env.store, env.project_id, "用户偏好：Vault 请求统一走 Gateway。"
    )
    second_candidate = _seed_candidate(
        env.store, env.project_id, "待拒绝候选：与项目无关的临时记录。"
    )

    # candidate.list：返回空间范围内候选与完整契约字段
    req_id, att_id = str(uuid.uuid4()), str(uuid.uuid4())
    status, page, meters = await op_candidate_list(
        env.tenant_app,
        space=env.space,
        request_id=req_id,
        attempt_id=att_id,
        raw_input={},
    )
    assert status == 200
    assert len(page["items"]) == 2
    assert page["next_cursor"] is None
    listed_ids = {item["candidate_id"] for item in page["items"]}
    assert listed_ids == {first_candidate, second_candidate}
    item = next(i for i in page["items"] if i["candidate_id"] == first_candidate)
    assert item["batch_id"].startswith("manual_")
    assert item["space_id"] == env.space_id
    assert item["project_id"] == env.project_id
    assert item["kind"] == "fact"
    assert item["memory_type"] == "atomic_fact"
    assert item["status"] == "pending"
    assert item["revision"] == 1
    assert item["origin"] == "manual"
    assert item["evidence_status"] == "not_required"
    assert item["external_use"] == "ask"
    assert item["evidence"] == []
    assert [meter["metric"] for meter in meters] == ["operation_completed_count"]

    # 空间外项目筛选返回 403 PROJECT_SCOPE_DENIED
    req_id, att_id = str(uuid.uuid4()), str(uuid.uuid4())
    await _expect_error(
        op_candidate_list(
            env.tenant_app,
            space=env.space,
            request_id=req_id,
            attempt_id=att_id,
            raw_input={},
            project_id="personal",
        ),
        status=403,
        code="PROJECT_SCOPE_DENIED",
    )

    # candidate.reject：递增 revision
    req_id, att_id = str(uuid.uuid4()), str(uuid.uuid4())
    status, decision, meters = await op_candidate_reject(
        env.tenant_app,
        space=env.space,
        candidate_id=second_candidate,
        request_id=req_id,
        attempt_id=att_id,
        raw_input={"revision": 1, "reason": "不相关"},
    )
    assert status == 200
    assert decision == {
        "candidate_id": second_candidate,
        "status": "rejected",
        "revision": 2,
        "memory_id": None,
    }
    assert [meter["metric"] for meter in meters] == ["operation_completed_count"]
    with env.store.connect() as connection:
        row = connection.execute(
            "SELECT status, revision FROM candidates WHERE id = ?",
            (second_candidate,),
        ).fetchone()
    assert row is not None
    assert row["status"] == "rejected"
    assert row["revision"] == 2

    # 乐观锁：旧版本冲突 409
    req_id, att_id = str(uuid.uuid4()), str(uuid.uuid4())
    await _expect_error(
        op_candidate_reject(
            env.tenant_app,
            space=env.space,
            candidate_id=second_candidate,
            request_id=req_id,
            attempt_id=att_id,
            raw_input={"revision": 1},
        ),
        status=409,
        code="CANDIDATE_REVISION_CONFLICT",
    )
    # 非 pending 不可再审核 409
    req_id, att_id = str(uuid.uuid4()), str(uuid.uuid4())
    await _expect_error(
        op_candidate_reject(
            env.tenant_app,
            space=env.space,
            candidate_id=second_candidate,
            request_id=req_id,
            attempt_id=att_id,
            raw_input={"revision": 2},
        ),
        status=409,
        code="CANDIDATE_NOT_REVIEWABLE",
    )

    # candidate.confirm：Mock EverOS 发布确认记忆并计量 created_memory_count
    req_id, att_id = str(uuid.uuid4()), str(uuid.uuid4())
    status, confirmed, meters = await op_candidate_confirm(
        env.tenant_app,
        space=env.space,
        candidate_id=first_candidate,
        target_project_id=env.project_id,
        request_id=req_id,
        attempt_id=att_id,
        raw_input={
            "revision": 1,
            "kind": "fact",
            "evidence_kind": "human_authored",
            "external_use": "ask",
        },
    )
    assert status == 200
    assert confirmed == {
        "candidate_id": first_candidate,
        "status": "confirmed",
        "revision": 1,
        "memory_id": first_candidate,
    }
    meter_map = {meter["metric"]: meter for meter in meters}
    _validate_meters(meters)
    assert set(meter_map) == {"operation_completed_count", "created_memory_count"}
    assert meter_map["created_memory_count"]["quantity"] == "1"
    assert meter_map["created_memory_count"]["unit"] == "item"

    assert len(env.adapter.published) == 1
    assert env.adapter.published[0]["memory_id"] == first_candidate
    assert env.adapter.published[0]["content"] == "用户偏好：Vault 请求统一走 Gateway。"
    assert env.adapter.published[0]["scope"] == (
        f"{env.store.get_identity()['app_id']}/{env.project_id}/users/"
        f"{env.store.get_identity()['user_id']}"
    )
    with env.store.connect() as connection:
        memory_row = connection.execute(
            "SELECT * FROM memories WHERE id = ?", (first_candidate,)
        ).fetchone()
    assert memory_row is not None
    assert memory_row["namespace"] == env.project_id
    assert memory_row["status"] == "confirmed"
    assert memory_row["external_use"] == "ask"

    # 幂等重放：不重复发布，也不重复计量 created_memory_count
    req_id, att_id = str(uuid.uuid4()), str(uuid.uuid4())
    status, confirmed_again, meters = await op_candidate_confirm(
        env.tenant_app,
        space=env.space,
        candidate_id=first_candidate,
        target_project_id=env.project_id,
        request_id=req_id,
        attempt_id=att_id,
        raw_input={"revision": 1, "kind": "fact", "evidence_kind": "human_authored"},
    )
    assert status == 200
    assert confirmed_again == confirmed
    assert [meter["metric"] for meter in meters] == ["operation_completed_count"]
    assert len(env.adapter.published) == 1

    # 已拒绝候选确认返回 409 CANDIDATE_NOT_REVIEWABLE
    req_id, att_id = str(uuid.uuid4()), str(uuid.uuid4())
    await _expect_error(
        op_candidate_confirm(
            env.tenant_app,
            space=env.space,
            candidate_id=second_candidate,
            target_project_id=env.project_id,
            request_id=req_id,
            attempt_id=att_id,
            raw_input={
                "revision": 2,
                "kind": "fact",
                "evidence_kind": "human_authored",
            },
        ),
        status=409,
        code="CANDIDATE_NOT_REVIEWABLE",
    )

    # 版本不匹配 409 CANDIDATE_REVISION_CONFLICT
    third_candidate = _seed_candidate(
        env.store, env.project_id, "第三条候选：版本校验。"
    )
    req_id, att_id = str(uuid.uuid4()), str(uuid.uuid4())
    await _expect_error(
        op_candidate_confirm(
            env.tenant_app,
            space=env.space,
            candidate_id=third_candidate,
            target_project_id=env.project_id,
            request_id=req_id,
            attempt_id=att_id,
            raw_input={
                "revision": 99,
                "kind": "fact",
                "evidence_kind": "human_authored",
            },
        ),
        status=409,
        code="CANDIDATE_REVISION_CONFLICT",
    )

    # evidence_kind 非法值严格校验
    req_id, att_id = str(uuid.uuid4()), str(uuid.uuid4())
    await _expect_error(
        op_candidate_confirm(
            env.tenant_app,
            space=env.space,
            candidate_id=third_candidate,
            target_project_id=env.project_id,
            request_id=req_id,
            attempt_id=att_id,
            raw_input={"revision": 1, "kind": "fact", "evidence_kind": "machine"},
        ),
        status=422,
        code="VALIDATION_FAILED",
    )

    # 目标项目不在空间内返回 403
    req_id, att_id = str(uuid.uuid4()), str(uuid.uuid4())
    await _expect_error(
        op_candidate_confirm(
            env.tenant_app,
            space=env.space,
            candidate_id=third_candidate,
            target_project_id="personal",
            request_id=req_id,
            attempt_id=att_id,
            raw_input={
                "revision": 1,
                "kind": "fact",
                "evidence_kind": "human_authored",
            },
        ),
        status=403,
        code="PROJECT_SCOPE_DENIED",
    )


# --- memory.list / detail / update / withdraw / delete 本人记忆管理 ---


@pytest.mark.asyncio
async def test_memory_management_lifecycle_and_version_conflicts(
    env: SimpleNamespace,
) -> None:
    update_memory = await _confirm_memory(
        env, "第一条记忆：所有 Vault 请求由 Gateway 统一路由。"
    )
    withdraw_memory_id = await _confirm_memory(env, "第二条记忆：外部使用需明确授权。")
    delete_memory_id = await _confirm_memory(env, "第三条记忆：删除后正文不可查看。")

    # memory.list：返回 MemoryList 与计量
    req_id, att_id = str(uuid.uuid4()), str(uuid.uuid4())
    status, listing, meters = await op_memory_list(
        env.tenant_app,
        space=env.space,
        project_id=env.project_id,
        request_id=req_id,
        attempt_id=att_id,
        raw_input={},
    )
    assert status == 200
    assert listing["visible_total"] == 3
    assert listing["syncing_count"] == 0
    assert listing["next_cursor"] is None
    assert len(listing["items"]) == 3
    assert {item["memory_id"] for item in listing["items"]} == {
        update_memory,
        withdraw_memory_id,
        delete_memory_id,
    }
    summary = next(
        item for item in listing["items"] if item["memory_id"] == update_memory
    )
    assert summary["space_id"] == env.space_id
    assert summary["project_id"] == env.project_id
    assert summary["kind"] == "fact"
    assert summary["memory_type"] == "atomic_fact"
    assert summary["status"] == "valid"
    assert summary["lifecycle_status"] == "active"
    assert summary["revision"] == 1
    assert summary["evidence_kind"] == "human_authored"
    assert "Gateway" in summary["content_preview"]
    meter_map = {meter["metric"]: meter for meter in meters}
    _validate_meters(meters)
    assert meter_map["operation_completed_count"]["quantity"] == "1"
    assert meter_map["returned_memory_count"]["quantity"] == "3"
    assert meter_map["returned_memory_count"]["unit"] == "item"

    # 分页
    req_id, att_id = str(uuid.uuid4()), str(uuid.uuid4())
    status, page1, _ = await op_memory_list(
        env.tenant_app,
        space=env.space,
        project_id=env.project_id,
        request_id=req_id,
        attempt_id=att_id,
        raw_input={"limit": 2},
    )
    assert status == 200
    assert len(page1["items"]) == 2
    assert page1["next_cursor"]
    status, page2, _ = await op_memory_list(
        env.tenant_app,
        space=env.space,
        project_id=env.project_id,
        request_id=req_id,
        attempt_id=att_id,
        raw_input={"limit": 2, "cursor": page1["next_cursor"]},
    )
    assert status == 200
    assert len(page2["items"]) == 1
    assert page2["next_cursor"] is None
    assert {
        *(item["memory_id"] for item in page1["items"]),
        *(item["memory_id"] for item in page2["items"]),
    } == {update_memory, withdraw_memory_id, delete_memory_id}

    # 关键词过滤
    req_id, att_id = str(uuid.uuid4()), str(uuid.uuid4())
    status, filtered, _ = await op_memory_list(
        env.tenant_app,
        space=env.space,
        project_id=env.project_id,
        request_id=req_id,
        attempt_id=att_id,
        raw_input={"q": "外部使用"},
    )
    assert status == 200
    assert [item["memory_id"] for item in filtered["items"]] == [withdraw_memory_id]

    # memory.detail
    req_id, att_id = str(uuid.uuid4()), str(uuid.uuid4())
    status, detail, meters = await op_memory_detail(
        env.tenant_app,
        space=env.space,
        project_id=env.project_id,
        memory_id=update_memory,
        request_id=req_id,
        attempt_id=att_id,
    )
    assert status == 200
    assert detail["memory_id"] == update_memory
    assert detail["content"] == "第一条记忆：所有 Vault 请求由 Gateway 统一路由。"
    assert detail["metadata"] == {}
    assert detail["evidence"] == []
    assert detail["evidence_available"] is False
    assert detail["lifecycle_note"] is None
    assert detail["lifecycle_status"] == "active"
    assert detail["revision"] == 1
    meter_map = {meter["metric"]: meter for meter in meters}
    assert meter_map["returned_memory_count"]["quantity"] == "1"

    # 不存在记忆返回 404 MEMORY_NOT_FOUND
    req_id, att_id = str(uuid.uuid4()), str(uuid.uuid4())
    await _expect_error(
        op_memory_detail(
            env.tenant_app,
            space=env.space,
            project_id=env.project_id,
            memory_id="missing-memory-id",
            request_id=req_id,
            attempt_id=att_id,
        ),
        status=404,
        code="MEMORY_NOT_FOUND",
    )

    # memory.update：修订成功
    req_id, att_id = str(uuid.uuid4()), str(uuid.uuid4())
    status, updated, meters = await op_memory_update(
        env.tenant_app,
        space=env.space,
        project_id=env.project_id,
        memory_id=update_memory,
        request_id=req_id,
        attempt_id=att_id,
        raw_input={
            "revision": 1,
            "content": "更新后的记忆：唯一标记保留。",
            "external_use": "allow",
            "note": "更新接口约定",
        },
    )
    assert status == 200
    assert updated["content"] == "更新后的记忆：唯一标记保留。"
    assert updated["revision"] == 2
    assert updated["external_use"] == "allow"
    assert updated["lifecycle_status"] == "active"
    assert [meter["metric"] for meter in meters] == ["operation_completed_count"]

    # 版本冲突 409 RESOURCE_VERSION_CONFLICT
    req_id, att_id = str(uuid.uuid4()), str(uuid.uuid4())
    await _expect_error(
        op_memory_update(
            env.tenant_app,
            space=env.space,
            project_id=env.project_id,
            memory_id=update_memory,
            request_id=req_id,
            attempt_id=att_id,
            raw_input={
                "revision": 1,
                "content": "旧版本覆盖尝试。",
                "external_use": "deny",
            },
        ),
        status=409,
        code="RESOURCE_VERSION_CONFLICT",
    )

    # memory.delete：旧版本冲突
    req_id, att_id = str(uuid.uuid4()), str(uuid.uuid4())
    await _expect_error(
        op_memory_delete(
            env.tenant_app,
            space=env.space,
            project_id=env.project_id,
            memory_id=update_memory,
            request_id=req_id,
            attempt_id=att_id,
            raw_input={"revision": 1},
        ),
        status=409,
        code="RESOURCE_VERSION_CONFLICT",
    )
    # memory.delete：正确版本删除成功，正文清空
    req_id, att_id = str(uuid.uuid4()), str(uuid.uuid4())
    status, deleted, meters = await op_memory_delete(
        env.tenant_app,
        space=env.space,
        project_id=env.project_id,
        memory_id=update_memory,
        request_id=req_id,
        attempt_id=att_id,
        raw_input={"revision": 2},
    )
    assert status == 200
    assert deleted["lifecycle_status"] == "deleted"
    assert deleted["content"] == ""
    assert deleted["evidence"] == []
    assert deleted["lifecycle_note"]
    assert "删除" in deleted["lifecycle_note"]
    assert [meter["metric"] for meter in meters] == ["operation_completed_count"]

    # 另一条记忆直接删除
    req_id, att_id = str(uuid.uuid4()), str(uuid.uuid4())
    status, deleted_direct, _ = await op_memory_delete(
        env.tenant_app,
        space=env.space,
        project_id=env.project_id,
        memory_id=delete_memory_id,
        request_id=req_id,
        attempt_id=att_id,
        raw_input={"revision": 1},
    )
    assert status == 200
    assert deleted_direct["lifecycle_status"] == "deleted"
    assert deleted_direct["content"] == ""

    # memory.withdraw：版本冲突与成功撤回
    req_id, att_id = str(uuid.uuid4()), str(uuid.uuid4())
    await _expect_error(
        op_memory_withdraw(
            env.tenant_app,
            space=env.space,
            project_id=env.project_id,
            memory_id=withdraw_memory_id,
            request_id=req_id,
            attempt_id=att_id,
            raw_input={"revision": 99},
        ),
        status=409,
        code="RESOURCE_VERSION_CONFLICT",
    )
    req_id, att_id = str(uuid.uuid4()), str(uuid.uuid4())
    status, withdrawn, meters = await op_memory_withdraw(
        env.tenant_app,
        space=env.space,
        project_id=env.project_id,
        memory_id=withdraw_memory_id,
        request_id=req_id,
        attempt_id=att_id,
        raw_input={"revision": 1},
    )
    assert status == 200
    assert withdrawn["lifecycle_status"] == "withdrawn"
    assert withdrawn["revision"] == 2
    assert withdrawn["lifecycle_note"]
    assert "撤销" in withdrawn["lifecycle_note"]
    assert [meter["metric"] for meter in meters] == ["operation_completed_count"]

    # 已撤回记忆不可删除：409 MEMORY_NOT_DELETABLE
    req_id, att_id = str(uuid.uuid4()), str(uuid.uuid4())
    await _expect_error(
        op_memory_delete(
            env.tenant_app,
            space=env.space,
            project_id=env.project_id,
            memory_id=withdraw_memory_id,
            request_id=req_id,
            attempt_id=att_id,
            raw_input={"revision": 2},
        ),
        status=409,
        code="MEMORY_NOT_DELETABLE",
    )

    # 全部已删除/撤回后默认 valid 列表为空
    req_id, att_id = str(uuid.uuid4()), str(uuid.uuid4())
    status, empty_list, meters = await op_memory_list(
        env.tenant_app,
        space=env.space,
        project_id=env.project_id,
        request_id=req_id,
        attempt_id=att_id,
        raw_input={},
    )
    assert status == 200
    assert empty_list["items"] == []
    assert empty_list["visible_total"] == 0
    assert {meter["metric"]: meter["quantity"] for meter in meters}[
        "returned_memory_count"
    ] == "0"
