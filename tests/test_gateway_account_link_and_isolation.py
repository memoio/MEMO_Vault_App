"""W1B 测试：历史账号显式关联（T01）、多 Agent/多账号隔离（T02）、
空间解绑/换绑（T03）与 T04 直连收口守卫。"""

from __future__ import annotations

import json
import sqlite3
import time
import uuid
from pathlib import Path
from typing import Any

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import FastAPI
from fastapi.testclient import TestClient
from jwt.algorithms import RSAAlgorithm

from everos.entrypoints.memo_vault.app import (
    GatewayOnlyDirectAccessMiddleware,
    app as vault_app,
)
from everos.entrypoints.memo_vault.gateway_integration.canonical import (
    canonical_sha256,
    sha256_hex,
)
from everos.entrypoints.memo_vault.gateway_integration.config import (
    GatewayIntegrationConfig,
)
from everos.entrypoints.memo_vault.gateway_integration.ops_account_link import (
    ensure_account_link_tables,
    op_account_link_confirm,
    op_account_link_preview,
    op_account_link_status,
    op_account_link_unlink,
    snapshot_legacy_counts,
)
from everos.entrypoints.memo_vault.gateway_integration.ops_artifacts import (
    ensure_artifact_schema,
)
from everos.entrypoints.memo_vault.gateway_integration.ops_grants_external import (
    ensure_grant_meta_schema,
)
from everos.entrypoints.memo_vault.gateway_integration.ops_spaces_extra import (
    DIRECT_ACCESS_DISABLED_CODE,
    DirectAccessGuard,
    assert_agent_space_access,
    rebind_or_unlink_space_agent,
    should_block_direct_request,
)
from everos.entrypoints.memo_vault.gateway_integration.schemas import (
    DelegationClaims,
    GatewayContractError,
)
from everos.entrypoints.memo_vault.gateway_integration.router import (
    install_gateway_integration,
    router as gateway_router,
)
from everos.entrypoints.memo_vault.gateway_integration.store import (
    GatewayIntegrationStore,
)
from everos.entrypoints.memo_vault.storage import VaultStore
from everos.infra.memo_vault_gateway import GatewayRepository

ENV = "did-testnet"
MEMO_DID_A = "did:memo:bsc:97:1111111111111111111111111111111111111111:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
MEMO_DID_B = "did:memo:bsc:97:1111111111111111111111111111111111111111:bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
AGENT_CODEX = "did:memo:agent:bsc:97:2222222222222222222222222222222222222222:cccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccc"
AGENT_CLAUDE = "did:memo:agent:bsc:97:2222222222222222222222222222222222222222:dddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddd"
AGENT_DEEPSEEK = "did:memo:agent:bsc:97:2222222222222222222222222222222222222222:eeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee"
AGENT_OLD = "did:memo:agent:bsc:97:2222222222222222222222222222222222222222:1111111111111111111111111111111111111111111111111111111111111111"
AGENT_TARGET = "did:memo:agent:bsc:97:2222222222222222222222222222222222222222:3333333333333333333333333333333333333333333333333333333333333333"
AGENT_NEW = "did:memo:agent:bsc:97:2222222222222222222222222222222222222222:4444444444444444444444444444444444444444444444444444444444444444"

EXPECTED_LEGACY_COUNTS = {
    "projects_count": 2,
    "memories_count": 2,
    "candidates_count": 1,
    "grants_count": 2,
    "artifacts_count": 1,
}


# --- 通用 Fixture 与辅助函数 ---


@pytest.fixture()
def env(tmp_path: Path):
    data_dir = tmp_path / "vault-data"
    root_store = VaultStore(data_dir)
    root_store.initialize()
    store = GatewayIntegrationStore(root_store)
    store.initialize()
    return {
        "data_dir": data_dir,
        "root_store": root_store,
        "store": store,
    }


def make_claims(
    *,
    account_id: str | None = None,
    memo_did: str | None = MEMO_DID_A,
    owner_memo_did: str | None = None,
    actor_type: str = "memo",
    agent_did: str | None = None,
    space_id: str | None = None,
    project_ids: list[str] | None = None,
    operation_id: str = "test.operation",
) -> DelegationClaims:
    now = int(time.time())
    return DelegationClaims(
        iss="https://gateway.test",
        aud="vault-private",
        iat=now,
        exp=now + 120,
        jti=str(uuid.uuid4()),
        environment=ENV,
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
        owner_memo_did=owner_memo_did if owner_memo_did is not None else memo_did,
        account_id=account_id,
        space_id=space_id,
        project_ids=project_ids or [],
        grant_id=None,
        grant_revision=None,
        billing_authorization_id=None,
        method="POST",
        path="/api/v1/integrations/gateway/requests",
        body_sha256=None,
    )


def expect_error(
    status_code: int, code: str, fn, *args: Any, **kwargs: Any
) -> GatewayContractError:
    with pytest.raises(GatewayContractError) as excinfo:
        fn(*args, **kwargs)
    assert excinfo.value.status_code == status_code
    assert excinfo.value.code == code
    return excinfo.value


def create_legacy_account(
    env: dict[str, Any],
    *,
    user_id: str,
    email: str,
    display_name: str,
) -> tuple[VaultStore, str]:
    root_store: VaultStore = env["root_store"]
    data_dir: Path = env["data_dir"]
    namespace = uuid.uuid4().hex
    now_iso = "2025-01-01T00:00:00Z"
    with root_store.connect() as db:
        db.execute(
            """INSERT INTO vault_email_users
               (id, email, password_hash, display_name, created_at, last_login_at)
               VALUES (?, ?, '!legacy_test', ?, ?, ?)""",
            (user_id, email, display_name, now_iso, now_iso),
        )
        db.execute(
            "INSERT INTO vault_user_spaces (user_id, namespace) VALUES (?, ?)",
            (user_id, namespace),
        )
    tenant_store = VaultStore(data_dir / "users" / namespace)
    tenant_store.initialize()
    GatewayRepository(tenant_store.database_path).initialize()
    return tenant_store, namespace


def populate_legacy_tenant_data(
    tenant_store: VaultStore,
    *,
    space_id: str,
    project_id: str,
    tag: str,
    create_extra_project: bool = True,
) -> str | None:
    """写入项目、记忆、候选、授权与原始资料，返回额外项目 ID（如创建）。"""
    extra_project_id: str | None = None
    if create_extra_project:
        extra = tenant_store.create_project(
            name=f"Legacy Project {tag}",
            parent_project_id=None,
            description="legacy history",
        )
        extra_project_id = str(extra["project_id"])

    with tenant_store.connect() as db:
        for idx in range(2):
            db.execute(
                """INSERT INTO memories
                   (id, everos_memory_id, namespace, kind, memory_type, status,
                    revision, evidence_kind, external_use, origin,
                    lifecycle_status, confirmed_at)
                   VALUES (?, ?, 'personal', 'fact', 'atomic_fact', 'confirmed',
                           1, 'none', 'ask', 'import', 'active',
                           '2025-01-01T00:00:00Z')""",
                (f"mem_{tag}_{idx}", f"everos_mem_{tag}_{idx}"),
            )
        batch_id = f"batch_{tag}"
        db.execute(
            """INSERT INTO import_batches
               (id, source_name, file_sha256, status, app_id, project_id,
                user_id, agent_id)
               VALUES (?, 'legacy', ?, 'completed', 'app', 'personal',
                       'usr_legacy', 'agent_legacy')""",
            (batch_id, f"sha_{tag}"),
        )
        db.execute(
            """INSERT INTO candidates
               (id, batch_id, everos_scope, kind, content)
               VALUES (?, ?, 'personal', 'fact', 'legacy candidate')""",
            (f"cand_{tag}", batch_id),
        )

    ensure_artifact_schema(tenant_store)
    with tenant_store.connect() as db:
        db.execute(
            """INSERT INTO vault_artifact_versions
               (artifact_id, version_id, space_id, project_id, kind, name,
                media_type, byte_length, content_sha256, blob_relpath,
                created_at, updated_at)
               VALUES (?, 'v1', ?, ?, 'document', 'legacy.txt', 'text/plain',
                       '5', ?, '', '2025-01-01T00:00:00Z',
                       '2025-01-01T00:00:00Z')""",
            (f"art_{tag}", space_id, project_id, "a" * 64),
        )
        for idx in range(2):
            db.execute(
                """INSERT INTO export_grants
                   (id, token_hash, fingerprint, config_json, created_at,
                    expires_at, revoked, consumed, version)
                   VALUES (?, ?, ?, ?, '2025-01-01T00:00:00+00:00',
                           '2099-01-01T00:00:00+00:00', 0, 0, 1)""",
                (
                    f"grant_{tag}_{idx}",
                    f"tok_{tag}_{idx}",
                    f"fp_{tag}_{idx}",
                    json.dumps({"project_ids": [project_id]}),
                ),
            )
    return extra_project_id


def create_account_space(
    env: dict[str, Any],
    *,
    memo_did: str,
    account_id: str | None,
    platform: str,
    client_key: str,
    agent_did: str | None,
    display_name: str,
) -> tuple[dict[str, Any], VaultStore]:
    store: GatewayIntegrationStore = env["store"]
    root_store: VaultStore = env["root_store"]
    link = store.ensure_memo_did_link(ENV, memo_did, account_id=account_id)
    tenant_store = VaultStore(root_store.data_dir / "users" / link["namespace"])
    tenant_store.initialize()
    GatewayRepository(tenant_store.database_path).initialize()
    root_project = tenant_store.create_project(
        name=display_name,
        parent_project_id=None,
        description="",
    )
    space = store.create_space(
        environment=ENV,
        owner_memo_did=memo_did,
        vault_user_id=link["vault_user_id"],
        namespace=link["namespace"],
        client_space_key=client_key,
        platform=platform,
        display_name=display_name,
        description="",
        agent_did=agent_did,
        root_project_id=str(root_project["project_id"]),
    )
    return space, tenant_store


def root_count(env: dict[str, Any], table: str) -> int:
    root_store: VaultStore = env["root_store"]
    with root_store.connect() as db:
        row = db.execute(f"SELECT COUNT(*) AS n FROM {table}").fetchone()
    return int(row["n"])


# --- T01：历史账号持有者显式确认关联完整闭环 ---


def test_t01_account_link_full_lifecycle_zero_data_loss(env: dict[str, Any]):
    root_store: VaultStore = env["root_store"]
    store: GatewayIntegrationStore = env["store"]
    claims_a = make_claims(account_id="gw_acct_a", memo_did=MEMO_DID_A)
    claims_b = make_claims(account_id="gw_acct_b", memo_did=MEMO_DID_B)

    legacy_tenant, _ = create_legacy_account(
        env,
        user_id="usr_legacy_001",
        email="legacy001@example.com",
        display_name="Same Display Name",
    )
    # 另一个同名历史账号：必须保持独立，不能被同名自动合并。
    other_legacy_tenant, _ = create_legacy_account(
        env,
        user_id="usr_legacy_002",
        email="legacy002@example.com",
        display_name="Same Display Name",
    )
    assert other_legacy_tenant is not None

    # 预置一个占位空间用于挂载历史记录中的 space_id/project_id。
    link = store.ensure_memo_did_link(ENV, MEMO_DID_A, account_id="gw_acct_a")
    placeholder_space_id = "vs_legacy_placeholder"
    placeholder_project_id = "space_legacy_root"
    populate_legacy_tenant_data(
        legacy_tenant,
        space_id=placeholder_space_id,
        project_id=placeholder_project_id,
        tag="legacy001",
    )
    assert snapshot_legacy_counts(legacy_tenant.database_path) == EXPECTED_LEGACY_COUNTS

    preview, meters = op_account_link_preview(
        store, claims_a, {"legacy_vault_user_id": "usr_legacy_001"}
    )
    assert isinstance(meters, list)
    assert preview["status"] == "pending"
    assert preview["conflict"] is False
    assert preview["gateway_account_id"] == "gw_acct_a"
    assert preview["legacy_vault_user_id"] == "usr_legacy_001"
    assert preview["pre_link_counts"] == EXPECTED_LEGACY_COUNTS
    assert preview["holder_confirmation_required"] is True
    assert preview["expires_in_seconds"] == 900

    challenge_id = preview["challenge_id"]
    confirmation_code = preview["confirmation_code"]

    with root_store.connect() as db:
        challenge_row = db.execute(
            "SELECT * FROM gateway_account_link_challenges WHERE challenge_id = ?",
            (challenge_id,),
        ).fetchone()
        assert challenge_row is not None
        remaining = float(challenge_row["expires_at"]) - time.time()
        assert 860 <= remaining <= 900
        pending_link = db.execute(
            "SELECT * FROM gateway_account_links WHERE link_id = ?",
            (str(challenge_row["link_id"]),),
        ).fetchone()
        assert pending_link is not None
        assert pending_link["status"] == "pending"
        assert pending_link["confirmed_at"] is None

    # 未确认（holder_confirmed=false）与错误确认码拒绝。
    expect_error(
        403,
        "HOLDER_CONFIRMATION_REQUIRED",
        op_account_link_confirm,
        store,
        claims_a,
        {
            "challenge_id": challenge_id,
            "confirmation_code": confirmation_code,
            "holder_confirmed": False,
        },
    )
    wrong_code = "000000" if confirmation_code != "000000" else "111111"
    expect_error(
        403,
        "ACCOUNT_LINK_CODE_MISMATCH",
        op_account_link_confirm,
        store,
        claims_a,
        {
            "challenge_id": challenge_id,
            "confirmation_code": wrong_code,
            "holder_confirmed": True,
        },
    )
    # 另一个账号持有该挑战令牌也不能确认。
    expect_error(
        403,
        "ACCOUNT_LINK_CHALLENGE_FORBIDDEN",
        op_account_link_confirm,
        store,
        claims_b,
        {
            "challenge_id": challenge_id,
            "confirmation_code": confirmation_code,
            "holder_confirmed": True,
        },
    )

    confirmed, _ = op_account_link_confirm(
        store,
        claims_a,
        {
            "challenge_id": challenge_id,
            "confirmation_code": confirmation_code,
            "holder_confirmed": True,
        },
    )
    assert confirmed["status"] == "linked"
    assert confirmed["holder_confirmed"] is True
    assert confirmed["pre_link_counts"] == EXPECTED_LEGACY_COUNTS
    assert confirmed["post_link_counts"] == EXPECTED_LEGACY_COUNTS
    assert confirmed["counts_preserved"] is True
    assert confirmed["zero_data_loss"] is True
    assert confirmed["confirmed_at"] is not None
    link_id = confirmed["link_id"]

    # 挑战令牌一次性消费，重放被拒绝。
    expect_error(
        409,
        "ACCOUNT_LINK_CHALLENGE_CONSUMED",
        op_account_link_confirm,
        store,
        claims_a,
        {
            "challenge_id": challenge_id,
            "confirmation_code": confirmation_code,
            "holder_confirmed": True,
        },
    )

    # 第二账号尝试关联同一历史账号：409 冲突，绝不自动合并。
    expect_error(
        409,
        "LEGACY_ACCOUNT_CONFLICT",
        op_account_link_preview,
        store,
        claims_b,
        {"legacy_vault_user_id": "usr_legacy_001"},
    )
    status_b, _ = op_account_link_status(store, claims_b, {})
    assert status_b["items"] == []
    with root_store.connect() as db:
        rows = db.execute(
            """SELECT gateway_account_id, status FROM gateway_account_links
               WHERE legacy_vault_user_id = 'usr_legacy_001'"""
        ).fetchall()
    assert len(rows) == 1
    assert rows[0]["gateway_account_id"] == "gw_acct_a"
    assert rows[0]["status"] == "linked"

    # 状态查询返回关联状态与前后数据快照。
    status_a, _ = op_account_link_status(store, claims_a, {})
    assert status_a["count"] == 1
    item = status_a["items"][0]
    assert item["link_id"] == link_id
    assert item["status"] == "linked"
    assert item["pre_link_counts"] == EXPECTED_LEGACY_COUNTS
    assert item["post_link_counts"] == EXPECTED_LEGACY_COUNTS
    assert item["counts_preserved"] is True

    # 非原关联账号不能解除关联。
    expect_error(
        403,
        "ACCOUNT_LINK_FORBIDDEN",
        op_account_link_unlink,
        store,
        claims_b,
        {"link_id": link_id},
    )

    # 原账号解除关联，历史业务数据零删除。
    unlinked, _ = op_account_link_unlink(
        store, claims_a, {"link_id": link_id}
    )
    assert unlinked["status"] == "unlinked"
    assert unlinked["unlinked_at"] is not None
    assert unlinked["historical_data_deleted"] is False
    assert unlinked["after_unlink_counts"] == EXPECTED_LEGACY_COUNTS
    assert unlinked["counts_preserved"] is True
    assert snapshot_legacy_counts(legacy_tenant.database_path) == EXPECTED_LEGACY_COUNTS

    # 过期挑战令牌被拒绝。
    preview_expired, _ = op_account_link_preview(
        store, claims_a, {"legacy_vault_user_id": "usr_legacy_001"}
    )
    with root_store.connect() as db:
        db.execute(
            "UPDATE gateway_account_link_challenges SET expires_at = ? WHERE challenge_id = ?",
            (time.time() - 10, preview_expired["challenge_id"]),
        )
    expect_error(
        409,
        "ACCOUNT_LINK_CHALLENGE_EXPIRED",
        op_account_link_confirm,
        store,
        claims_a,
        {
            "challenge_id": preview_expired["challenge_id"],
            "confirmation_code": preview_expired["confirmation_code"],
            "holder_confirmed": True,
        },
    )

    # 解除后可安全重新关联。
    preview_again, _ = op_account_link_preview(
        store, claims_a, {"legacy_vault_user_id": "usr_legacy_001"}
    )
    relinked, _ = op_account_link_confirm(
        store,
        claims_a,
        {
            "challenge_id": preview_again["challenge_id"],
            "confirmation_code": preview_again["confirmation_code"],
            "holder_confirmed": True,
        },
    )
    assert relinked["status"] == "linked"
    assert relinked["counts_preserved"] is True
    assert snapshot_legacy_counts(legacy_tenant.database_path) == EXPECTED_LEGACY_COUNTS

    status_final, _ = op_account_link_status(store, claims_a, {})
    statuses = [row["status"] for row in status_final["items"]]
    assert "linked" in statuses and "unlinked" in statuses
    assert status_final["count"] == 2

    # 同名历史账号 usr_legacy_002 未被任何自动合并写入。
    with root_store.connect() as db:
        other_rows = db.execute(
            """SELECT * FROM gateway_account_links
               WHERE legacy_vault_user_id = 'usr_legacy_002'"""
        ).fetchall()
    assert other_rows == []
    # 占位租户链接未影响根库已有表结构。
    assert link["namespace"] != "legacy"


# --- T02：多账号与多 Agent 独立空间隔离 ---


def test_t02_multi_account_multi_agent_space_isolation(env: dict[str, Any]):
    store: GatewayIntegrationStore = env["store"]
    claims_a = make_claims(account_id="gw_acct_a", memo_did=MEMO_DID_A)
    claims_b = make_claims(account_id="gw_acct_b", memo_did=MEMO_DID_B)

    space_codex, tenant_a = create_account_space(
        env,
        memo_did=MEMO_DID_A,
        account_id="gw_acct_a",
        platform="codex",
        client_key="codex-key",
        agent_did=AGENT_CODEX,
        display_name="Codex Space",
    )
    space_claude, _ = create_account_space(
        env,
        memo_did=MEMO_DID_A,
        account_id="gw_acct_a",
        platform="claude",
        client_key="claude-key",
        agent_did=AGENT_CLAUDE,
        display_name="Claude Space",
    )
    space_deepseek, _ = create_account_space(
        env,
        memo_did=MEMO_DID_B,
        account_id="gw_acct_b",
        platform="deepseek",
        client_key="deepseek-key",
        agent_did=AGENT_DEEPSEEK,
        display_name="DeepSeek Space",
    )

    codex_claims = make_claims(
        account_id="gw_acct_a",
        memo_did=MEMO_DID_A,
        owner_memo_did=MEMO_DID_A,
        actor_type="agent",
        agent_did=AGENT_CODEX,
    )
    claude_claims = make_claims(
        account_id="gw_acct_a",
        memo_did=MEMO_DID_A,
        owner_memo_did=MEMO_DID_A,
        actor_type="agent",
        agent_did=AGENT_CLAUDE,
    )
    deepseek_claims = make_claims(
        account_id="gw_acct_b",
        memo_did=MEMO_DID_B,
        owner_memo_did=MEMO_DID_B,
        actor_type="agent",
        agent_did=AGENT_DEEPSEEK,
    )

    # 本空间与归属项目可访问。
    own = assert_agent_space_access(
        store,
        codex_claims,
        space_codex["space_id"],
        project_id=space_codex["root_project_id"] if "root_project_id" in space_codex else space_codex["project_ids"][0],
    )
    assert own["authorized"] is True
    assert own["space_id"] == space_codex["space_id"]

    # 同账号不同 Agent 跨空间访问一律 403。
    expect_error(
        403,
        "CROSS_SPACE_DENIED",
        assert_agent_space_access,
        store,
        codex_claims,
        space_claude["space_id"],
    )
    expect_error(
        403,
        "CROSS_SPACE_DENIED",
        assert_agent_space_access,
        store,
        claude_claims,
        space_codex["space_id"],
        space_codex["project_ids"][0],
    )

    # 跨账号 Agent 与跨账号主人访问一律 403。
    expect_error(
        403,
        "CROSS_SPACE_DENIED",
        assert_agent_space_access,
        store,
        deepseek_claims,
        space_codex["space_id"],
    )
    expect_error(
        403,
        "CROSS_SPACE_DENIED",
        assert_agent_space_access,
        store,
        claims_b,
        space_codex["space_id"],
    )

    # 跨空间项目 ID 即使项目真实存在也拒绝。
    expect_error(
        403,
        "CROSS_SPACE_DENIED",
        assert_agent_space_access,
        store,
        codex_claims,
        space_codex["space_id"],
        space_claude["project_ids"][0],
    )

    # 跨账号写操作（换绑空间 Agent）403 且不改变空间状态。
    expect_error(
        403,
        "FORBIDDEN_SPACE",
        rebind_or_unlink_space_agent,
        store,
        claims_b,
        space_codex["space_id"],
        new_agent_did=AGENT_NEW,
        expected_revision=space_codex["revision"],
    )
    unchanged = store.get_space(ENV, space_codex["space_id"])
    assert unchanged is not None
    assert unchanged["agent_did"] == AGENT_CODEX
    assert unchanged["revision"] == space_codex["revision"]

    # 有效 Grant 的 project_ids 可作为项目访问的合法范围。
    ensure_grant_meta_schema(tenant_a)
    grant_project_id = space_claude["project_ids"][0]
    grant_id = "grant_valid_scope"
    with tenant_a.connect() as db:
        db.execute(
            """INSERT INTO export_grants
               (id, token_hash, fingerprint, config_json, created_at,
                expires_at, revoked, consumed, version)
               VALUES (?, ?, ?, ?, '2025-01-01T00:00:00+00:00',
                       '2099-01-01T00:00:00+00:00', 0, 0, 1)""",
            (
                grant_id,
                "tok_valid_scope",
                "fp_valid_scope",
                json.dumps({"project_ids": [grant_project_id]}),
            ),
        )
        db.execute(
            """INSERT INTO gateway_grant_meta
               (grant_id, grant_revision, owner_memo_did, space_id, subject_type,
                subject_did, subject_label, purpose, updated_at)
               VALUES (?, 1, ?, ?, 'agent', ?, 'codex', 'scope test',
                       '2025-01-01T00:00:00Z')""",
            (grant_id, MEMO_DID_A, space_codex["space_id"], AGENT_CODEX),
        )
    granted = assert_agent_space_access(
        store,
        codex_claims,
        space_codex["space_id"],
        grant_project_id,
    )
    assert granted["authorized"] is True
    # 同一 Grant 不能跨 Agent 使用。
    expect_error(
        403,
        "CROSS_SPACE_DENIED",
        assert_agent_space_access,
        store,
        claude_claims,
        space_codex["space_id"],
        grant_project_id,
    )

    # 上述越权访问全程零计费、零执行请求写入。
    assert root_count(env, "gateway_meter_events") == 0
    assert root_count(env, "gateway_requests") == 0
    assert root_count(env, "gateway_receipts") == 0
    # 空间历史项目仍完整保留。
    assert space_deepseek["project_ids"] == [space_deepseek["project_ids"][0]]


# --- T03：空间解绑与换绑 ---


def test_t03_space_agent_rebind_and_unlink(env: dict[str, Any]):
    root_store: VaultStore = env["root_store"]
    store: GatewayIntegrationStore = env["store"]
    claims_a = make_claims(account_id="gw_acct_a", memo_did=MEMO_DID_A)
    claims_b = make_claims(account_id="gw_acct_b", memo_did=MEMO_DID_B)

    space_one, tenant_a = create_account_space(
        env,
        memo_did=MEMO_DID_A,
        account_id="gw_acct_a",
        platform="codex",
        client_key="space-one",
        agent_did=AGENT_OLD,
        display_name="Space One",
    )
    space_two, _ = create_account_space(
        env,
        memo_did=MEMO_DID_A,
        account_id="gw_acct_a",
        platform="claude",
        client_key="space-two",
        agent_did=AGENT_TARGET,
        display_name="Space Two",
    )

    extra_project_id = populate_legacy_tenant_data(
        tenant_a,
        space_id=space_one["space_id"],
        project_id=space_one["project_ids"][0],
        tag="t03",
    )
    assert extra_project_id is not None
    space_one = store.append_space_project(
        ENV, space_one["space_id"], extra_project_id
    )
    assert extra_project_id in space_one["project_ids"]
    revision_before = int(space_one["revision"])
    counts_before = snapshot_legacy_counts(tenant_a.database_path)

    # 乐观锁冲突。
    expect_error(
        409,
        "REVISION_CONFLICT",
        rebind_or_unlink_space_agent,
        store,
        claims_a,
        space_one["space_id"],
        new_agent_did=AGENT_NEW,
        expected_revision=revision_before + 5,
    )
    # 跨账号越权。
    expect_error(
        403,
        "FORBIDDEN_SPACE",
        rebind_or_unlink_space_agent,
        store,
        claims_b,
        space_one["space_id"],
        new_agent_did=AGENT_NEW,
        expected_revision=revision_before,
    )
    # 目标 Agent 已被同账号另一活跃空间占用。
    expect_error(
        409,
        "AGENT_SPACE_CONFLICT",
        rebind_or_unlink_space_agent,
        store,
        claims_a,
        space_one["space_id"],
        new_agent_did=AGENT_TARGET,
        expected_revision=revision_before,
    )

    # 正常换绑：历史项目/记忆/候选/授权/资料完整保留，旧 Agent 立即失效。
    rebound = rebind_or_unlink_space_agent(
        store,
        claims_a,
        space_one["space_id"],
        new_agent_did=AGENT_NEW,
        expected_revision=revision_before,
    )
    assert rebound["action"] == "rebound"
    assert rebound["agent_did"] == AGENT_NEW
    assert rebound["previous_agent_did"] == AGENT_OLD
    assert rebound["revoked_previous_agent_did"] == AGENT_OLD
    assert rebound["revision"] == revision_before + 1
    assert set(rebound["project_ids"]) == set(space_one["project_ids"])
    assert extra_project_id in rebound["project_ids"]
    assert snapshot_legacy_counts(tenant_a.database_path) == counts_before

    with root_store.connect() as db:
        audit_rows = db.execute(
            """SELECT * FROM gateway_space_agent_audit_events
               WHERE space_id = ? ORDER BY created_at ASC""",
            (space_one["space_id"],),
        ).fetchall()
    assert len(audit_rows) == 1
    assert audit_rows[0]["event_type"] == "agent_rebound"
    assert audit_rows[0]["previous_agent_did"] == AGENT_OLD
    assert audit_rows[0]["new_agent_did"] == AGENT_NEW
    assert int(audit_rows[0]["new_revision"]) == revision_before + 1

    old_agent_claims = make_claims(
        account_id="gw_acct_a",
        memo_did=MEMO_DID_A,
        owner_memo_did=MEMO_DID_A,
        actor_type="agent",
        agent_did=AGENT_OLD,
    )
    new_agent_claims = make_claims(
        account_id="gw_acct_a",
        memo_did=MEMO_DID_A,
        owner_memo_did=MEMO_DID_A,
        actor_type="agent",
        agent_did=AGENT_NEW,
    )
    expect_error(
        403,
        "CROSS_SPACE_DENIED",
        assert_agent_space_access,
        store,
        old_agent_claims,
        space_one["space_id"],
    )
    allowed_new = assert_agent_space_access(
        store,
        new_agent_claims,
        space_one["space_id"],
        extra_project_id,
    )
    assert allowed_new["authorized"] is True

    # 解绑 Agent。
    unlink_revision = int(rebound["revision"])
    expect_error(
        409,
        "REVISION_CONFLICT",
        rebind_or_unlink_space_agent,
        store,
        claims_a,
        space_one["space_id"],
        new_agent_did=None,
        expected_revision=unlink_revision - 1,
    )
    unlinked = rebind_or_unlink_space_agent(
        store,
        claims_a,
        space_one["space_id"],
        new_agent_did=None,
        expected_revision=unlink_revision,
    )
    assert unlinked["action"] == "unlinked"
    assert unlinked["agent_did"] is None
    assert unlinked["previous_agent_did"] == AGENT_NEW
    assert unlinked["revoked_previous_agent_did"] == AGENT_NEW
    assert unlinked["revision"] == unlink_revision + 1
    assert set(unlinked["project_ids"]) == set(space_one["project_ids"])
    assert snapshot_legacy_counts(tenant_a.database_path) == counts_before

    expect_error(
        403,
        "CROSS_SPACE_DENIED",
        assert_agent_space_access,
        store,
        new_agent_claims,
        space_one["space_id"],
    )
    with root_store.connect() as db:
        audit_rows = db.execute(
            """SELECT * FROM gateway_space_agent_audit_events
               WHERE space_id = ? ORDER BY created_at ASC, rowid ASC""",
            (space_one["space_id"],),
        ).fetchall()
    assert [row["event_type"] for row in audit_rows] == [
        "agent_rebound",
        "agent_unlinked",
    ]
    assert audit_rows[1]["previous_agent_did"] == AGENT_NEW
    assert audit_rows[1]["new_agent_did"] is None

    # 解绑后仍可重新换绑新 Agent。
    rebound_again = rebind_or_unlink_space_agent(
        store,
        claims_a,
        space_one["space_id"],
        new_agent_did=AGENT_NEW,
        expected_revision=int(unlinked["revision"]),
    )
    assert rebound_again["agent_did"] == AGENT_NEW
    assert rebound_again["revision"] == unlink_revision + 2
    assert assert_agent_space_access(
        store, new_agent_claims, space_one["space_id"], extra_project_id
    )["authorized"] is True
    assert snapshot_legacy_counts(tenant_a.database_path) == counts_before
    # 兄弟空间未受影响。
    sibling = store.get_space(ENV, space_two["space_id"])
    assert sibling is not None
    assert sibling["agent_did"] == AGENT_TARGET


# --- T04：直连拦截守卫 ---


def test_t04_direct_access_guard(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("MEMO_VAULT_ENFORCE_GATEWAY_ONLY", raising=False)
    blocked_paths = [
        "/api/v1/plugin/capture",
        "/api/v1/plugin/data-vault/records/r1/html",
        "/api/v1/plugin/agent-chat/sessions",
        "/api/v1/memories",
        "/api/v1/memories/mem_1",
        "/api/v1/projects",
        "/api/v1/projects/p1",
        "/api/v1/mcp",
        "/api/v1/mcp/sse",
        "/api/v1/files",
        "/api/v1/files/f1",
        "/api/v1/agent-chat",
        "/api/v1/agent-chat/sessions/s1",
        "/api/v1/memories?limit=10",
    ]
    allowed_paths = [
        "/api/v1/integrations/gateway/health",
        "/api/v1/integrations/gateway/capabilities?contract_version=1",
        "/api/v1/integrations/gateway/requests",
        "/api/v1/integrations/gateway",
        "/health",
        "/healthz",
    ]

    # 默认 enforce=False：全部放行，不破坏现有直连模式。
    for path in blocked_paths + allowed_paths:
        assert should_block_direct_request(path, {}, enforce=False) == (False, None)
        assert should_block_direct_request(path, {}) == (False, None)
    guard_default = DirectAccessGuard()
    assert guard_default.enforced is False
    for path in blocked_paths:
        assert guard_default.should_block_direct_request(path, {}) == (False, None)

    # enforce=True：拦截直连私有业务接口。
    for path in blocked_paths:
        blocked, reason = should_block_direct_request(
            path, {"x-forwarded-host": "vault"}, enforce=True
        )
        assert blocked is True
        assert reason == DIRECT_ACCESS_DISABLED_CODE
        assert DirectAccessGuard.should_block_direct_request(
            path, {}, enforce=True
        ) == (True, DIRECT_ACCESS_DISABLED_CODE)
        assert DirectAccessGuard(enforce=True).should_block_direct_request(
            path, {}
        ) == (True, DIRECT_ACCESS_DISABLED_CODE)

    # enforce=True：放行 Gateway 与健康检查。
    for path in allowed_paths:
        assert should_block_direct_request(path, {}, enforce=True) == (False, None)
        assert DirectAccessGuard(enforce=True).should_block_direct_request(
            path, {}
        ) == (False, None)

    # 路径规范化：查询串/双斜杠/编码目录穿越仍被拦截。
    assert should_block_direct_request(
        "/api/v1/integrations/gateway/../memories", {}, enforce=True
    ) == (True, DIRECT_ACCESS_DISABLED_CODE)
    assert should_block_direct_request(
        "//api/v1//memories", {}, enforce=True
    ) == (True, DIRECT_ACCESS_DISABLED_CODE)
    assert should_block_direct_request(
        "/api/v1/%6demories", {}, enforce=True
    ) == (True, DIRECT_ACCESS_DISABLED_CODE)

    # 环境变量开关生效：默认 false -> true 后实例与模块函数均拦截。
    monkeypatch.setenv("MEMO_VAULT_ENFORCE_GATEWAY_ONLY", "true")
    guard = DirectAccessGuard()
    assert guard.enforced is True
    assert guard.should_block_direct_request("/api/v1/memories", {}) == (
        True,
        DIRECT_ACCESS_DISABLED_CODE,
    )
    assert should_block_direct_request("/api/v1/memories", {}) == (
        True,
        DIRECT_ACCESS_DISABLED_CODE,
    )
    assert DirectAccessGuard.should_block_direct_request(
        "/api/v1/integrations/gateway/health", {}
    ) == (False, None)
    monkeypatch.setenv("MEMO_VAULT_ENFORCE_GATEWAY_ONLY", "false")
    assert guard.enforced is False
    assert guard.should_block_direct_request("/api/v1/memories", {}) == (False, None)
    assert ensure_account_link_tables_accepts_connection(env_dummy=None) is True


def ensure_account_link_tables_accepts_connection(env_dummy: Any) -> bool:
    """确保根库增量建表函数可被独立调用（幂等且可重复执行）。"""
    conn = sqlite3.connect(":memory:")
    try:
        ensure_account_link_tables(conn)
        ensure_account_link_tables(conn)
        tables = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            ).fetchall()
        }
        return {
            "gateway_account_links",
            "gateway_account_link_challenges",
        } <= tables
    finally:
        conn.close()


# --- W2D：经由 dispatcher + FastAPI 路由的端到端集成 ---


class _RouteSigner:
    """本地 RS256 签名器，模拟 Gateway 委托 JWT 与 JWKS。"""

    def __init__(self) -> None:
        self.private_key = rsa.generate_private_key(
            public_exponent=65537, key_size=2048
        )
        self.kid = "gw-w2d-key"
        self.issuer = "https://gateway.test"
        self.audience = "vault-private"
        jwk = json.loads(RSAAlgorithm.to_jwk(self.private_key.public_key()))
        jwk.update({"kid": self.kid, "use": "sig", "alg": "RS256"})
        self.jwks_json = json.dumps({"keys": [jwk]})

    def sign(
        self,
        *,
        method: str,
        path: str,
        phase: str,
        operation_id: str,
        request_id: str,
        attempt_id: str,
        actor_type: str = "memo",
        memo_did: str | None = MEMO_DID_A,
        owner_memo_did: str | None = MEMO_DID_A,
        agent_did: str | None = None,
        account_id: str | None = None,
        app_id: str | None = None,
        space_id: str | None = None,
        project_ids: list[str] | None = None,
        body: bytes = b"",
    ) -> str:
        now = int(time.time())
        claims: dict[str, Any] = {
            "iss": self.issuer,
            "aud": self.audience,
            "iat": now,
            "exp": now + 120,
            "jti": str(uuid.uuid4()),
            "environment": ENV,
            "chain_id": 97,
            "actor_type": actor_type,
            "memo_did": memo_did,
            "agent_did": agent_did,
            "agent_relation_revision": "1" if agent_did else None,
            "app_id": app_id,
            "request_id": request_id,
            "attempt_id": attempt_id,
            "operation_id": operation_id,
            "phase": phase,
            "owner_memo_did": owner_memo_did,
            "space_id": space_id,
            "project_ids": project_ids or [],
            "grant_id": None,
            "grant_revision": None,
            "billing_authorization_id": None,
            "method": method.upper(),
            "path": path,
            "body_sha256": sha256_hex(body) if body else None,
        }
        if account_id is not None:
            claims["account_id"] = account_id
        return jwt.encode(
            claims,
            self.private_key,
            algorithm="RS256",
            headers={"kid": self.kid},
        )


def _make_gateway_app(env: dict[str, Any]) -> tuple[FastAPI, _RouteSigner]:
    signer = _RouteSigner()
    config = GatewayIntegrationConfig(
        enabled=True,
        environment=ENV,
        chain_id=97,
        service_version="0.2.0-test",
        catalog_revision=1,
        jwks_static_json=signer.jwks_json,
        issuer=signer.issuer,
        audience=signer.audience,
    )
    mini_app = FastAPI()
    mini_app.state.vault_store = env["root_store"]
    install_gateway_integration(mini_app, config=config)
    mini_app.include_router(gateway_router, prefix="/api/v1")
    return mini_app, signer


def _signed_authorize(
    client: TestClient,
    signer: _RouteSigner,
    *,
    operation_id: str,
    resource: dict[str, Any],
    input_data: dict[str, Any],
    actor_type: str = "memo",
    memo_did: str | None = MEMO_DID_A,
    owner_memo_did: str | None = None,
    agent_did: str | None = None,
    account_id: str | None = None,
    app_id: str | None = None,
    space_id: str | None = None,
    project_ids: list[str] | None = None,
):
    path = "/api/v1/integrations/gateway/authorize"
    request_id = str(uuid.uuid4())
    attempt_id = str(uuid.uuid4())
    body = json.dumps(
        {
            "contract_version": "1",
            "request_id": request_id,
            "attempt_id": attempt_id,
            "parent_request_id": None,
            "operation_id": operation_id,
            "request_fingerprint": canonical_sha256(
                {"op": operation_id, "resource": resource, "input": input_data}
            ),
            "resource": resource,
            "input": input_data,
        },
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode("utf-8")
    token = signer.sign(
        method="POST",
        path=path,
        phase="authorize",
        operation_id=operation_id,
        request_id=request_id,
        attempt_id=attempt_id,
        actor_type=actor_type,
        memo_did=memo_did,
        owner_memo_did=owner_memo_did if owner_memo_did is not None else memo_did,
        agent_did=agent_did,
        account_id=account_id,
        app_id=app_id,
        space_id=space_id,
        project_ids=project_ids,
        body=body,
    )
    return client.post(
        path,
        content=body,
        headers={
            "Authorization": f"Bearer {token}",
            "X-Request-ID": request_id,
            "X-Memo-Contract-Version": "1",
            "Content-Type": "application/json",
        },
    )


def _signed_exec(
    client: TestClient,
    signer: _RouteSigner,
    *,
    operation_id: str,
    resource: dict[str, Any],
    input_data: dict[str, Any],
    actor_type: str = "memo",
    memo_did: str | None = MEMO_DID_A,
    owner_memo_did: str | None = None,
    agent_did: str | None = None,
    account_id: str | None = None,
    app_id: str | None = None,
    space_id: str | None = None,
    project_ids: list[str] | None = None,
):
    path = "/api/v1/integrations/gateway/requests"
    request_id = str(uuid.uuid4())
    attempt_id = str(uuid.uuid4())
    body = json.dumps(
        {
            "contract_version": "1",
            "request_id": request_id,
            "attempt_id": attempt_id,
            "parent_request_id": None,
            "operation_id": operation_id,
            "request_fingerprint": canonical_sha256(
                {"op": operation_id, "resource": resource, "input": input_data}
            ),
            "resource": resource,
            "input": input_data,
            "billing": {
                "mode": "free",
                "quote_id": None,
                "order_id": None,
                "authorization_id": None,
            },
        },
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode("utf-8")
    token = signer.sign(
        method="POST",
        path=path,
        phase="execute",
        operation_id=operation_id,
        request_id=request_id,
        attempt_id=attempt_id,
        actor_type=actor_type,
        memo_did=memo_did,
        owner_memo_did=owner_memo_did if owner_memo_did is not None else memo_did,
        agent_did=agent_did,
        account_id=account_id,
        app_id=app_id,
        space_id=space_id,
        project_ids=project_ids,
        body=body,
    )
    return (
        client.post(
            path,
            content=body,
            headers={
                "Authorization": f"Bearer {token}",
                "X-Request-ID": request_id,
                "X-Memo-Contract-Version": "1",
                "Content-Type": "application/json",
            },
        ),
        request_id,
    )


def test_w2d_http_routes_capabilities_authorize_and_account_link_lifecycle(
    env: dict[str, Any],
):
    legacy_tenant, _ = create_legacy_account(
        env,
        user_id="usr_w2d_legacy",
        email="w2d_legacy@example.com",
        display_name="W2D Legacy",
    )
    populate_legacy_tenant_data(
        legacy_tenant,
        space_id="vs_w2d_legacy",
        project_id="proj_w2d_legacy",
        tag="w2d",
    )
    assert snapshot_legacy_counts(legacy_tenant.database_path) == EXPECTED_LEGACY_COUNTS

    mini_app, signer = _make_gateway_app(env)
    with TestClient(mini_app) as client:
        # 1. 能力目录共 53 项，新增 4 项账号关联操作仅允许 memo/app。
        cap_path = "/api/v1/integrations/gateway/capabilities"
        cap_request_id = str(uuid.uuid4())
        cap_token = signer.sign(
            method="GET",
            path=cap_path,
            phase="reconcile",
            operation_id="system.capabilities",
            request_id=cap_request_id,
            attempt_id=str(uuid.uuid4()),
            actor_type="service",
            memo_did=None,
            owner_memo_did=None,
        )
        r_cap = client.get(
            cap_path, headers={"Authorization": f"Bearer {cap_token}"}
        )
        assert r_cap.status_code == 200
        caps = {o["operation_id"]: o for o in r_cap.json()["operations"]}
        assert len(caps) == 53
        account_link_ops = (
            "account.link.preview",
            "account.link.confirm",
            "account.link.unlink",
            "account.link.status",
        )
        for op_id in account_link_ops:
            assert op_id in caps
            assert caps[op_id]["allowed_actor_types"] == ["memo", "app"]
            assert caps[op_id]["requires_project_scope"] is False

        # 2. authorize 只读预检：memo/app 放行，agent 明确拒绝。
        preview_resource = {"owner_memo_did": MEMO_DID_A}
        preview_input = {"legacy_vault_user_id": "usr_w2d_legacy"}
        r_auth_memo = _signed_authorize(
            client,
            signer,
            operation_id="account.link.preview",
            resource=preview_resource,
            input_data=preview_input,
            account_id="gw_acct_w2d",
        )
        assert r_auth_memo.status_code == 200
        decision_memo = r_auth_memo.json()
        assert decision_memo["allowed"] is True
        assert decision_memo["reason_code"] is None
        assert decision_memo["quote_basis"] is not None
        r_auth_app = _signed_authorize(
            client,
            signer,
            operation_id="account.link.preview",
            resource=preview_resource,
            input_data=preview_input,
            actor_type="app",
            app_id="app_w2d",
            account_id="gw_acct_w2d",
        )
        assert r_auth_app.status_code == 200
        assert r_auth_app.json()["allowed"] is True
        for op_id in account_link_ops:
            r_auth_agent = _signed_authorize(
                client,
                signer,
                operation_id=op_id,
                resource=preview_resource,
                input_data=preview_input,
                actor_type="agent",
                agent_did=AGENT_CODEX,
                account_id="gw_acct_w2d",
            )
            assert r_auth_agent.status_code == 200
            assert r_auth_agent.json()["allowed"] is False
            assert r_auth_agent.json()["reason_code"] == "PERMISSION_DENIED"

        # 3. 执行面：agent 调用账号关联操作 403 且不写入请求/计量。
        r_exec_agent, _ = _signed_exec(
            client,
            signer,
            operation_id="account.link.preview",
            resource=preview_resource,
            input_data=preview_input,
            actor_type="agent",
            agent_did=AGENT_CODEX,
            account_id="gw_acct_w2d",
        )
        assert r_exec_agent.status_code == 403
        assert r_exec_agent.json()["code"] == "PERMISSION_DENIED"
        assert root_count(env, "gateway_requests") == 0
        assert root_count(env, "gateway_meter_events") == 0

        # 4. preview -> confirm -> status -> unlink 全链路经 HTTP 路由执行。
        r_preview, _ = _signed_exec(
            client,
            signer,
            operation_id="account.link.preview",
            resource=preview_resource,
            input_data=preview_input,
            account_id="gw_acct_w2d",
        )
        assert r_preview.status_code == 200
        preview = r_preview.json()["result"]
        assert preview["status"] == "pending"
        assert preview["conflict"] is False
        assert preview["pre_link_counts"] == EXPECTED_LEGACY_COUNTS
        assert preview["holder_confirmation_required"] is True

        r_confirm, _ = _signed_exec(
            client,
            signer,
            operation_id="account.link.confirm",
            resource=preview_resource,
            input_data={
                "challenge_id": preview["challenge_id"],
                "confirmation_code": preview["confirmation_code"],
                "holder_confirmed": True,
            },
            account_id="gw_acct_w2d",
        )
        assert r_confirm.status_code == 200
        confirmed = r_confirm.json()["result"]
        assert confirmed["status"] == "linked"
        assert confirmed["counts_preserved"] is True
        assert confirmed["zero_data_loss"] is True
        link_id = confirmed["link_id"]

        r_status, _ = _signed_exec(
            client,
            signer,
            operation_id="account.link.status",
            resource=preview_resource,
            input_data={},
            account_id="gw_acct_w2d",
        )
        assert r_status.status_code == 200
        assert r_status.json()["result"]["count"] == 1
        assert r_status.json()["result"]["items"][0]["status"] == "linked"

        r_unlink, _ = _signed_exec(
            client,
            signer,
            operation_id="account.link.unlink",
            resource=preview_resource,
            input_data={"link_id": link_id},
            account_id="gw_acct_w2d",
        )
        assert r_unlink.status_code == 200
        unlinked = r_unlink.json()["result"]
        assert unlinked["status"] == "unlinked"
        assert unlinked["historical_data_deleted"] is False
        assert unlinked["counts_preserved"] is True
        assert snapshot_legacy_counts(legacy_tenant.database_path) == EXPECTED_LEGACY_COUNTS
        assert root_count(env, "gateway_requests") == 4
        assert root_count(env, "gateway_meter_events") >= 4


def test_w2d_http_space_update_agent_rebind_unlink_and_agent_isolation(
    env: dict[str, Any],
):
    store: GatewayIntegrationStore = env["store"]
    root_store: VaultStore = env["root_store"]
    space_one, tenant_a = create_account_space(
        env,
        memo_did=MEMO_DID_A,
        account_id="gw_acct_a",
        platform="codex",
        client_key="w2d-space-one",
        agent_did=AGENT_OLD,
        display_name="W2D Space One",
    )
    create_account_space(
        env,
        memo_did=MEMO_DID_A,
        account_id="gw_acct_a",
        platform="claude",
        client_key="w2d-space-two",
        agent_did=AGENT_TARGET,
        display_name="W2D Space Two",
    )
    extra_project_id = populate_legacy_tenant_data(
        tenant_a,
        space_id=space_one["space_id"],
        project_id=space_one["project_ids"][0],
        tag="w2dspace",
    )
    assert extra_project_id is not None
    space_one = store.append_space_project(
        ENV, space_one["space_id"], extra_project_id
    )
    rev_before = int(space_one["revision"])
    counts_before = snapshot_legacy_counts(tenant_a.database_path)
    resource = {
        "owner_memo_did": MEMO_DID_A,
        "space_id": space_one["space_id"],
    }

    mini_app, signer = _make_gateway_app(env)
    with TestClient(mini_app) as client:
        # 1. 乐观锁、目标 Agent 占用与跨账号校验全部由 rebind 操作执行。
        r_stale, _ = _signed_exec(
            client,
            signer,
            operation_id="space.update",
            resource=resource,
            input_data={"revision": rev_before + 5, "agent_did": AGENT_NEW},
            account_id="gw_acct_a",
            space_id=space_one["space_id"],
        )
        assert r_stale.status_code == 409
        assert r_stale.json()["code"] == "REVISION_CONFLICT"

        r_occupied, _ = _signed_exec(
            client,
            signer,
            operation_id="space.update",
            resource=resource,
            input_data={"revision": rev_before, "agent_did": AGENT_TARGET},
            account_id="gw_acct_a",
            space_id=space_one["space_id"],
        )
        assert r_occupied.status_code == 409
        assert r_occupied.json()["code"] == "AGENT_SPACE_CONFLICT"

        r_cross, _ = _signed_exec(
            client,
            signer,
            operation_id="space.update",
            resource={
                "owner_memo_did": MEMO_DID_B,
                "space_id": space_one["space_id"],
            },
            input_data={"revision": rev_before, "agent_did": AGENT_NEW},
            memo_did=MEMO_DID_B,
            owner_memo_did=MEMO_DID_B,
            account_id="gw_acct_b",
            space_id=space_one["space_id"],
        )
        assert r_cross.status_code == 403
        assert r_cross.json()["code"] == "FORBIDDEN_SPACE"

        unchanged = store.get_space(ENV, space_one["space_id"])
        assert unchanged is not None
        assert unchanged["agent_did"] == AGENT_OLD
        assert int(unchanged["revision"]) == rev_before
        assert root_count(env, "gateway_requests") == 0

        # 2. 换绑新 Agent：历史项目/记忆/候选/授权完整保留并写入审计。
        r_rebind, _ = _signed_exec(
            client,
            signer,
            operation_id="space.update",
            resource=resource,
            input_data={"revision": rev_before, "agent_did": AGENT_NEW},
            account_id="gw_acct_a",
            space_id=space_one["space_id"],
        )
        assert r_rebind.status_code == 200
        rebound = r_rebind.json()["result"]
        assert rebound["agent_did"] == AGENT_NEW
        assert int(rebound["revision"]) == rev_before + 1
        assert set(rebound["project_ids"]) == set(space_one["project_ids"])
        assert snapshot_legacy_counts(tenant_a.database_path) == counts_before
        with root_store.connect() as db:
            audit_rows = db.execute(
                """SELECT * FROM gateway_space_agent_audit_events
                   WHERE space_id = ? ORDER BY created_at ASC, rowid ASC""",
                (space_one["space_id"],),
            ).fetchall()
        assert [row["event_type"] for row in audit_rows] == ["agent_rebound"]
        assert audit_rows[0]["previous_agent_did"] == AGENT_OLD
        assert audit_rows[0]["new_agent_did"] == AGENT_NEW
        assert int(audit_rows[0]["new_revision"]) == rev_before + 1

        # 3. 旧 Agent 立即在 authorize 与 execute 双层 403，且零计费/零请求写入。
        requests_before_deny = root_count(env, "gateway_requests")
        meters_before_deny = root_count(env, "gateway_meter_events")
        receipts_before_deny = root_count(env, "gateway_receipts")
        r_old_auth = _signed_authorize(
            client,
            signer,
            operation_id="project.list",
            resource=resource,
            input_data={},
            actor_type="agent",
            agent_did=AGENT_OLD,
            account_id="gw_acct_a",
            space_id=space_one["space_id"],
        )
        assert r_old_auth.status_code == 403
        assert r_old_auth.json()["code"] == "CROSS_SPACE_DENIED"
        r_old_exec, _ = _signed_exec(
            client,
            signer,
            operation_id="project.list",
            resource=resource,
            input_data={},
            actor_type="agent",
            agent_did=AGENT_OLD,
            account_id="gw_acct_a",
            space_id=space_one["space_id"],
        )
        assert r_old_exec.status_code == 403
        assert r_old_exec.json()["code"] == "CROSS_SPACE_DENIED"
        assert root_count(env, "gateway_requests") == requests_before_deny
        assert root_count(env, "gateway_meter_events") == meters_before_deny
        assert root_count(env, "gateway_receipts") == receipts_before_deny

        r_new_auth = _signed_authorize(
            client,
            signer,
            operation_id="project.list",
            resource=resource,
            input_data={},
            actor_type="agent",
            agent_did=AGENT_NEW,
            account_id="gw_acct_a",
            space_id=space_one["space_id"],
        )
        assert r_new_auth.status_code == 200
        assert r_new_auth.json()["allowed"] is True

        # 4. 解绑 Agent 同时更新展示元数据，合并为一次 revision 递增。
        rev_after_rebind = int(rebound["revision"])
        r_unlink, _ = _signed_exec(
            client,
            signer,
            operation_id="space.update",
            resource=resource,
            input_data={
                "revision": rev_after_rebind,
                "agent_did": None,
                "display_name": "Renamed W2D Space",
                "description": "updated description",
                "status": "archived",
            },
            account_id="gw_acct_a",
            space_id=space_one["space_id"],
        )
        assert r_unlink.status_code == 200
        unlinked = r_unlink.json()["result"]
        assert unlinked["agent_did"] is None
        assert unlinked["display_name"] == "Renamed W2D Space"
        assert unlinked["description"] == "updated description"
        assert unlinked["status"] == "archived"
        assert int(unlinked["revision"]) == rev_after_rebind + 1
        assert set(unlinked["project_ids"]) == set(space_one["project_ids"])
        assert snapshot_legacy_counts(tenant_a.database_path) == counts_before
        with root_store.connect() as db:
            audit_rows = db.execute(
                """SELECT * FROM gateway_space_agent_audit_events
                   WHERE space_id = ? ORDER BY created_at ASC, rowid ASC""",
                (space_one["space_id"],),
            ).fetchall()
        assert [row["event_type"] for row in audit_rows] == [
            "agent_rebound",
            "agent_unlinked",
        ]
        assert audit_rows[1]["new_agent_did"] is None
        assert int(audit_rows[1]["new_revision"]) == int(unlinked["revision"])

        # 5. 解绑后新 Agent 也立即 403 且零计费；再次换绑后恢复授权。
        requests_before_deny = root_count(env, "gateway_requests")
        meters_before_deny = root_count(env, "gateway_meter_events")
        r_unbound_exec, _ = _signed_exec(
            client,
            signer,
            operation_id="project.list",
            resource=resource,
            input_data={},
            actor_type="agent",
            agent_did=AGENT_NEW,
            account_id="gw_acct_a",
            space_id=space_one["space_id"],
        )
        assert r_unbound_exec.status_code == 403
        assert r_unbound_exec.json()["code"] == "CROSS_SPACE_DENIED"
        assert root_count(env, "gateway_requests") == requests_before_deny
        assert root_count(env, "gateway_meter_events") == meters_before_deny

        r_rebind_again, _ = _signed_exec(
            client,
            signer,
            operation_id="space.update",
            resource=resource,
            input_data={
                "revision": int(unlinked["revision"]),
                "agent_did": AGENT_NEW,
            },
            account_id="gw_acct_a",
            space_id=space_one["space_id"],
        )
        assert r_rebind_again.status_code == 200
        rebound_again = r_rebind_again.json()["result"]
        assert rebound_again["agent_did"] == AGENT_NEW
        assert int(rebound_again["revision"]) == int(unlinked["revision"]) + 1
        assert snapshot_legacy_counts(tenant_a.database_path) == counts_before


def test_w2d_gateway_only_direct_access_middleware_end_to_end(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setenv("MEMO_VAULT_DATA_DIR", str(tmp_path / "w2d-mw-data"))
    monkeypatch.setenv("MEMO_VAULT_GATEWAY_ENABLED", "false")
    monkeypatch.delenv("MEMO_VAULT_ENFORCE_GATEWAY_ONLY", raising=False)
    assert any(
        mw.cls is GatewayOnlyDirectAccessMiddleware
        for mw in vault_app.user_middleware
    )
    blocked_body = {
        "detail": {
            "code": DIRECT_ACCESS_DISABLED_CODE,
            "message": (
                "Direct Vault business API access is disabled; "
                "route via MEMO Agent Gateway."
            ),
        }
    }
    with TestClient(vault_app) as client:
        # 默认关闭：直连私有路径不被该中间件拦截（交回后续认证/路由链）。
        r_default = client.get("/api/v1/memories")
        assert not (r_default.status_code == 403 and r_default.json() == blocked_body)

        # 开启收口：直连私有业务接口统一 403 与固定错误体。
        monkeypatch.setenv("MEMO_VAULT_ENFORCE_GATEWAY_ONLY", "true")
        blocked_paths = (
            "/api/v1/plugin/capture",
            "/api/v1/memories",
            "/api/v1/memories/mem_1",
            "/api/v1/projects",
            "/api/v1/mcp",
            "/api/v1/files/f1",
            "/api/v1/agent-chat/sessions/s1",
            "/api/v1/memories?limit=10",
            "/api/v1/%6demories",
        )
        for path in blocked_paths:
            r_blocked = client.get(path)
            assert r_blocked.status_code == 403
            assert r_blocked.json() == blocked_body

        # Gateway 适配层与健康检查路径继续放行。
        for path in (
            "/api/v1/integrations/gateway/health",
            "/health",
            "/healthz",
        ):
            r_allowed = client.get(path)
            assert not (
                r_allowed.status_code == 403 and r_allowed.json() == blocked_body
            )
