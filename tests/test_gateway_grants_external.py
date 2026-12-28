"""Vault Gateway 授权（grant.*）、固定记忆包（pack.*）、委托读取与结算关联单元测试。"""

from __future__ import annotations

import hashlib
import uuid
from pathlib import Path

import pytest
from fastapi import FastAPI

from everos.entrypoints.memo_vault.gateway_integration.ops_grants_external import (
    op_capability_list,
    op_context_build,
    op_evidence_get,
    op_grant_audit,
    op_grant_create,
    op_grant_list,
    op_grant_revoke,
    op_memory_get,
    op_memory_search,
    op_pack_deliver,
    op_pack_draft,
    op_pack_info,
    op_pack_preview,
)
from everos.entrypoints.memo_vault.gateway_integration.ops_settlement import (
    op_settlement_record,
)
from everos.entrypoints.memo_vault.gateway_integration.schemas import (
    DelegationClaims,
    GatewayContractError,
)
from everos.entrypoints.memo_vault.gateway_integration.store import (
    GatewayIntegrationStore,
)
from everos.entrypoints.memo_vault.gateway_runtime import configure_gateway
from everos.entrypoints.memo_vault.storage import VaultStore
from everos.service.memo_vault_export_contracts import (
    EvidenceReference,
    SourceMemory,
)

OWNER_DID = "did:memo:bsc:97:1111111111111111111111111111111111111111:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
AGENT_DID = "did:memo:agent:bsc:97:2222222222222222222222222222222222222222:bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
OTHER_AGENT_DID = "did:memo:agent:bsc:97:2222222222222222222222222222222222222222:cccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccc"


def _make_claims(
    *,
    actor_type: str = "memo",
    memo_did: str | None = OWNER_DID,
    owner_memo_did: str | None = OWNER_DID,
    agent_did: str | None = None,
    space_id: str | None = "vs_codex_01",
    grant_id: str | None = None,
    grant_revision: int | None = None,
    operation_id: str = "memory.search",
) -> DelegationClaims:
    return DelegationClaims(
        iss="https://gateway.test",
        aud="vault-private",
        iat=1700000000,
        exp=1700000120,
        jti=str(uuid.uuid4()),
        environment="did-testnet",
        chain_id=97,
        actor_type=actor_type,
        memo_did=memo_did,
        agent_did=agent_did,
        agent_relation_revision="1" if agent_did else None,
        app_id=None,
        request_id=str(uuid.uuid4()),
        attempt_id=str(uuid.uuid4()),
        operation_id=operation_id,
        phase="execute",
        owner_memo_did=owner_memo_did,
        space_id=space_id,
        project_ids=[],
        grant_id=grant_id,
        grant_revision=grant_revision,
        billing_authorization_id=None,
        method="POST",
        path="/api/v1/integrations/gateway/requests",
        body_sha256="a" * 64,
    )


def _sample_sources(project_id: str) -> list[SourceMemory]:
    quote = "统一 Gateway 接入规则已冻结为 v0.2。"
    quote_hash = hashlib.sha256(quote.encode()).hexdigest()
    c1 = "统一 Gateway 接入规则已冻结为 v0.2，所有客户端均走 Gateway 路由。"
    c2 = "需要所有者单独确认才能交付的敏感项目决策。"
    return [
        SourceMemory(
            memory_id="vm_allow_01",
            everos_memory_id="ev_01",
            namespace=project_id,
            project_id=project_id,
            kind="fact",
            memory_type="atomic_fact",
            revision=1,
            content=c1,
            content_sha256=hashlib.sha256(c1.encode()).hexdigest(),
            evidence_kind="human_verified",
            external_use="allow",
            lifecycle_status="active",
            expiry_status="valid",
            valid_until=None,
            recorded_at="2026-12-20T00:00:00Z",
            confirmed_at="2026-12-20T00:00:00Z",
            timestamp="2026-12-20T00:00:00Z",
            index_available=True,
            evidence=(
                EvidenceReference(
                    evidence_id="evref_01",
                    source_message_id="msg_01",
                    quote=quote,
                    quote_sha256=quote_hash,
                    available=True,
                    matched=True,
                ),
            ),
        ),
        SourceMemory(
            memory_id="vm_ask_02",
            everos_memory_id="ev_02",
            namespace=project_id,
            project_id=project_id,
            kind="fact",
            memory_type="atomic_fact",
            revision=1,
            content=c2,
            content_sha256=hashlib.sha256(c2.encode()).hexdigest(),
            evidence_kind="human_verified",
            external_use="ask",
            lifecycle_status="active",
            expiry_status="valid",
            valid_until=None,
            recorded_at="2026-12-21T00:00:00Z",
            confirmed_at="2026-12-21T00:00:00Z",
            timestamp="2026-12-21T00:00:00Z",
            index_available=True,
            evidence=(),
        ),
    ]


@pytest.fixture()
def tenant_runtime(tmp_path: Path):
    root_store = VaultStore(tmp_path / "root")
    root_store.initialize()
    gw_store = GatewayIntegrationStore(root_store)
    gw_store.initialize()

    tenant_store = VaultStore(tmp_path / "tenant")
    tenant_store.initialize()
    proj = tenant_store.create_project(
        name="Codex", parent_project_id=None, description=""
    )
    pid = str(proj["project_id"])

    tenant_app = FastAPI()
    tenant_app.state.vault_store = tenant_store
    service = configure_gateway(tenant_app, tenant_store, adapter=None)
    sources = _sample_sources(pid)

    async def fake_load(project_ids: list[str]) -> list[SourceMemory]:
        return [s for s in sources if s.project_id in project_ids]

    service.load_sources = fake_load

    space = {
        "space_id": "vs_codex_01",
        "owner_memo_did": OWNER_DID,
        "project_ids": [pid],
    }
    return tenant_app, gw_store, space, pid


@pytest.mark.asyncio
async def test_live_grant_and_external_read_with_revoke_outbox(tenant_runtime):
    tenant_app, gw_store, space, pid = tenant_runtime

    # 1. 创建 live_scope 授权给 AGENT_DID
    status, grant, _ = await op_grant_create(
        tenant_app,
        space=space,
        project_ids=[pid],
        draft_id=None,
        request_id=str(uuid.uuid4()),
        attempt_id=str(uuid.uuid4()),
        raw_input={
            "subject": {"subject_type": "agent", "subject_did": AGENT_DID},
            "purpose": "Codex 检索工作记忆",
            "mode": "live_scope",
            "operations": [
                "memory.search",
                "memory.get",
                "evidence.get",
                "context.build",
            ],
            "evidence_mode": "snippet",
            "confirm_transfer": True,
            "confirm_future_allow": True,
        },
    )
    assert status == 201
    grant_id = grant["grant_id"]
    assert grant["grant_revision"] == 1
    assert grant["subject"] == {"subject_type": "agent", "subject_did": AGENT_DID}

    # 2. grant.list 与 capability.list
    _, gl, _ = op_grant_list(
        tenant_app,
        space=space,
        owner_memo_did=OWNER_DID,
        request_id=str(uuid.uuid4()),
        attempt_id=str(uuid.uuid4()),
        raw_input={},
    )
    assert len(gl["items"]) == 1

    agent_claims = _make_claims(
        actor_type="agent",
        agent_did=AGENT_DID,
        grant_id=grant_id,
        grant_revision=1,
    )
    _, caps, _ = op_capability_list(
        tenant_app,
        service_version="0.2.0",
        capabilities_ops=[
            {"operation_id": "memory.search", "allowed_actor_types": ["agent"]},
            {"operation_id": "space.ensure", "allowed_actor_types": ["memo"]},
        ],
        claims=agent_claims,
        space=space,
        grant_id=grant_id,
        request_id=str(uuid.uuid4()),
        attempt_id=str(uuid.uuid4()),
    )
    assert [op["operation_id"] for op in caps["operations"]] == ["memory.search"]

    # 3. memory.search / memory.get / evidence.get / context.build
    _, search_res, search_meters = await op_memory_search(
        tenant_app,
        claims=agent_claims,
        space=space,
        grant_id=grant_id,
        project_ids=[pid],
        request_id=str(uuid.uuid4()),
        attempt_id=str(uuid.uuid4()),
        raw_input={"query": "Gateway"},
    )
    assert len(search_res["memories"]) == 1
    assert search_res["memories"][0]["memory_id"] == "vm_allow_01"
    assert {m["metric"]: m["quantity"] for m in search_meters} == {
        "search_count": "1",
        "returned_memory_count": "1",
    }

    _, mem_res, _ = await op_memory_get(
        tenant_app,
        claims=agent_claims,
        space=space,
        grant_id=grant_id,
        project_ids=[pid],
        memory_id="vm_allow_01",
        request_id=str(uuid.uuid4()),
        attempt_id=str(uuid.uuid4()),
        raw_input={},
    )
    assert mem_res["memory_id"] == "vm_allow_01"

    _, ev_res, _ = await op_evidence_get(
        tenant_app,
        claims=agent_claims,
        space=space,
        grant_id=grant_id,
        project_ids=[pid],
        memory_id="vm_allow_01",
        evidence_id="evref_01",
        request_id=str(uuid.uuid4()),
        attempt_id=str(uuid.uuid4()),
        raw_input={},
    )
    assert "v0.2" in ev_res["quote"]

    _, ctx_res, ctx_meters = await op_context_build(
        tenant_app,
        claims=agent_claims,
        space=space,
        grant_id=grant_id,
        project_ids=[pid],
        request_id=str(uuid.uuid4()),
        attempt_id=str(uuid.uuid4()),
        raw_input={
            "query": "Gateway",
            "format": "vault-memory/1",
            "evidence_mode": "id",
        },
    )
    assert ctx_res["included_ids"] == ["vm_allow_01"]
    assert ctx_res["estimate_is_approximate"] is True
    est_meter = next(m for m in ctx_meters if m["metric"] == "estimated_context_tokens")
    assert est_meter["measurement"] == "estimated"

    # 4. 冒充其他 Agent 读取必须 403
    wrong_agent = _make_claims(
        actor_type="agent", agent_did=OTHER_AGENT_DID, grant_id=grant_id
    )
    with pytest.raises(GatewayContractError) as exc_wrong:
        await op_memory_search(
            tenant_app,
            claims=wrong_agent,
            space=space,
            grant_id=grant_id,
            project_ids=[pid],
            request_id=str(uuid.uuid4()),
            attempt_id=str(uuid.uuid4()),
            raw_input={"query": "Gateway"},
        )
    assert exc_wrong.value.status_code == 403

    # 5. grant.revoke 递增版本并写 grant.changed Outbox 事件，随后读取立即被拒（T03）
    _, revoked, _ = op_grant_revoke(
        tenant_app,
        gw_store,
        space=space,
        grant_id=grant_id,
        expected_revision=1,
        owner_memo_did=OWNER_DID,
        request_id=str(uuid.uuid4()),
        attempt_id=str(uuid.uuid4()),
    )
    assert revoked["status"] == "revoked"
    assert revoked["grant_revision"] == 2
    with gw_store.root_store.connect() as db:
        outbox = db.execute(
            "SELECT event_type, status FROM gateway_event_outbox WHERE event_type = 'grant.changed'"
        ).fetchall()
    assert len(outbox) == 1

    with pytest.raises(GatewayContractError) as exc_revoked:
        await op_memory_search(
            tenant_app,
            claims=agent_claims,
            space=space,
            grant_id=grant_id,
            project_ids=[pid],
            request_id=str(uuid.uuid4()),
            attempt_id=str(uuid.uuid4()),
            raw_input={"query": "Gateway"},
        )
    assert exc_revoked.value.code == "GRANT_REVOKED"

    # grant.audit 正常查询
    _, audit_page, _ = op_grant_audit(
        tenant_app,
        grant_id=grant_id,
        owner_memo_did=OWNER_DID,
        request_id=str(uuid.uuid4()),
        attempt_id=str(uuid.uuid4()),
        raw_input={},
    )
    assert isinstance(audit_page["items"], list)


@pytest.mark.asyncio
async def test_approved_pack_preview_draft_and_single_use_recovery_t08(tenant_runtime):
    tenant_app, gw_store, space, pid = tenant_runtime

    # 1. pack.preview 包含 allow 和 ask 项
    _, preview, _ = await op_pack_preview(
        tenant_app,
        space=space,
        project_ids=[pid],
        request_id=str(uuid.uuid4()),
        attempt_id=str(uuid.uuid4()),
        raw_input={
            "format": "vault-memory/1",
            "evidence_mode": "id",
            "memory_ids": ["vm_allow_01", "vm_ask_02"],
        },
    )
    assert preview["included_count"] >= 1

    # 2. pack.draft 固定版本并确认 ask 项
    _, draft, _ = await op_pack_draft(
        tenant_app,
        space=space,
        project_ids=[pid],
        request_id=str(uuid.uuid4()),
        attempt_id=str(uuid.uuid4()),
        raw_input={
            "format": "vault-memory/1",
            "evidence_mode": "id",
            "memory_ids": ["vm_allow_01", "vm_ask_02"],
            "preview_sha256": preview["preview_sha256"],
            "preview_generated_at": preview["generated_at"],
            "confirmed_ask_ids": ["vm_ask_02"],
            "confirm_evidence": True,
            "confirm_unrecoverable_transfer": True,
            "delivery_action": "download",
        },
    )
    draft_id = draft["draft_id"]

    # 3. 创建 approved_pack 授权
    _, grant, _ = await op_grant_create(
        tenant_app,
        space=space,
        project_ids=[pid],
        draft_id=draft_id,
        request_id=str(uuid.uuid4()),
        attempt_id=str(uuid.uuid4()),
        raw_input={
            "subject": {"subject_type": "agent", "subject_did": AGENT_DID},
            "purpose": "固定记忆包交付",
            "mode": "approved_pack",
            "operations": ["pack.info", "pack.deliver"],
            "evidence_mode": "id",
            "confirm_transfer": True,
        },
    )
    pack_id = grant["pack_id"]
    grant_id = grant["grant_id"]
    assert pack_id

    agent_claims = _make_claims(
        actor_type="agent", agent_did=AGENT_DID, grant_id=grant_id
    )

    # 4. pack.info 未消费
    _, info1, _ = await op_pack_info(
        tenant_app,
        claims=agent_claims,
        space=space,
        grant_id=grant_id,
        pack_id=pack_id,
        request_id=str(uuid.uuid4()),
        attempt_id=str(uuid.uuid4()),
    )
    assert info1["consumed"] is False

    # 5. pack.deliver 首次交付成功
    deliver_req_id = str(uuid.uuid4())
    _, d1, meters1, blob1 = await op_pack_deliver(
        tenant_app,
        claims=agent_claims,
        space=space,
        grant_id=grant_id,
        pack_id=pack_id,
        request_id=deliver_req_id,
        attempt_id=str(uuid.uuid4()),
    )
    assert d1["consumed"] is True
    assert d1["delivery_id"] == blob1["delivery_id"]
    assert meters1[0]["metric"] == "pack_delivery_count"

    # 6. T08：同一 request_id 断线恢复复用原 delivery_id 与原内容
    _, d2, _, blob2 = await op_pack_deliver(
        tenant_app,
        claims=agent_claims,
        space=space,
        grant_id=grant_id,
        pack_id=pack_id,
        request_id=deliver_req_id,
        attempt_id=str(uuid.uuid4()),
    )
    assert d2["delivery_id"] == d1["delivery_id"]
    assert blob2["content_sha256"] == blob1["content_sha256"]

    # 7. 新 request_id 尝试二次消费单次包 -> 409 PACK_ALREADY_USED
    with pytest.raises(GatewayContractError) as exc_used:
        await op_pack_deliver(
            tenant_app,
            claims=agent_claims,
            space=space,
            grant_id=grant_id,
            pack_id=pack_id,
            request_id=str(uuid.uuid4()),
            attempt_id=str(uuid.uuid4()),
        )
    assert exc_used.value.status_code == 409
    assert exc_used.value.code == "PACK_ALREADY_USED"

    # 8. 撤销后原 request_id 也不再允许恢复交付 -> 403 GRANT_REVOKED
    op_grant_revoke(
        tenant_app,
        gw_store,
        space=space,
        grant_id=grant_id,
        expected_revision=1,
        owner_memo_did=OWNER_DID,
        request_id=str(uuid.uuid4()),
        attempt_id=str(uuid.uuid4()),
    )
    with pytest.raises(GatewayContractError) as exc_rev:
        await op_pack_deliver(
            tenant_app,
            claims=agent_claims,
            space=space,
            grant_id=grant_id,
            pack_id=pack_id,
            request_id=deliver_req_id,
            attempt_id=str(uuid.uuid4()),
        )
    assert exc_rev.value.code == "GRANT_REVOKED"


def test_settlement_record_idempotency(tenant_runtime):
    _, gw_store, _, _ = tenant_runtime
    orig_req_id = str(uuid.uuid4())
    gw_store.save_execution_result(
        request_id=orig_req_id,
        environment="did-testnet",
        parent_request_id=None,
        operation_id="pack.deliver",
        actor={"actor_type": "agent", "memo_did": OWNER_DID, "agent_did": AGENT_DID},
        resource={},
        request_fingerprint="a" * 64,
        provider_request_id="vpr_1",
        execution_status="succeeded",
        http_status=200,
        job_id=None,
        result={"ok": True},
        result_media_type="application/json",
        content_sha256="b" * 64,
        byte_length="11",
        billing={
            "mode": "gateway_managed",
            "quote_id": "vq_1",
            "order_id": "ord_1",
            "authorization_id": "auth_1",
        },
        error=None,
        receipt=None,
    )

    svc_claims = _make_claims(
        actor_type="service",
        memo_did=None,
        owner_memo_did=None,
        operation_id="settlement.record",
    )
    payload = {
        "quote_id": "vq_1",
        "settlement": {
            "settlement_id": "stl_001",
            "order_id": "ord_1",
            "request_id": orig_req_id,
            "service_id": "vault",
            "payer_memo_did": OWNER_DID,
            "payer_address": "0x" + "1" * 40,
            "payee_address": "0x" + "2" * 40,
            "currency": {
                "asset_id": "usdt_bsc97",
                "symbol": "USDT",
                "chain_id": 97,
                "token_contract": "0x" + "3" * 40,
                "decimals": 18,
            },
            "amount_atomic": "100000000000000",
            "direction": "payment",
            "payment_method": "chain_transaction",
            "payment_event_id": "pe_1",
            "tx_hash": "0x" + "4" * 64,
            "finalized_block": "123456",
            "status": "confirmed",
            "original_settlement_id": None,
            "settled_at": "2026-12-28T03:00:00Z",
        },
    }
    st1, ack1, _ = op_settlement_record(
        gw_store,
        claims=svc_claims,
        target_request_id=orig_req_id,
        request_id=str(uuid.uuid4()),
        raw_input=payload,
    )
    assert st1 == 200
    assert ack1["status"] == "recorded"

    # 幂等重放
    st2, ack2, _ = op_settlement_record(
        gw_store,
        claims=svc_claims,
        target_request_id=orig_req_id,
        request_id=str(uuid.uuid4()),
        raw_input=payload,
    )
    assert st2 == 200
    assert ack2["status"] == "already_recorded"
    assert ack2["provider_settlement_id"] == ack1["provider_settlement_id"]
