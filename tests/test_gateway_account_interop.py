"""Vault × Gateway 统一身份与双向数据互通回归测试（zero-copy）。

覆盖场景：
1. 纯钱包历史账号通过独立登录会话批准令牌（legacy_approval_token）完成关联，且无既有 Gateway 租户时直接绑定真实历史 namespace（不建冗余空租户）。
2. 邮箱历史账号在 Gateway 仅有空占位租户时安全重绑至历史租户；解除关联可逆恢复原绑定且零删除；重新关联可恢复统一归属。
3. Gateway 与历史 Vault 双方均有业务数据时严禁自动覆盖或合并（tenant_rebound=False, dual_tenant_detected=True），同时保留双空间访问能力。
4. 同一历史账号禁止被第二个 Gateway 账号重复认领（409 LEGACY_ACCOUNT_CONFLICT），包含 vault_memo_did_links 维度冲突。
5. 双向读写：关联后 Gateway 新建空间与项目直接写入真实历史租户 SQLite（零复制），独立 Vault 可见。
6. account.link.discover：严格拒绝客户端传入任意钱包/邮箱（422），无签名可信声明时返回空，存在可信声明时仅返回脱敏摘要且绝不泄露项目或记忆内容。
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from pathlib import Path

import pytest

from everos.entrypoints.memo_vault.auth import hash_password
from everos.entrypoints.memo_vault.gateway_integration.ops_account_link import (
    approve_account_link_challenge,
    op_account_link_confirm,
    op_account_link_discover,
    op_account_link_preview,
    op_account_link_unlink,
)
from everos.entrypoints.memo_vault.gateway_integration.schemas import (
    DelegationClaims,
    GatewayContractError,
)
from everos.entrypoints.memo_vault.gateway_integration.store import (
    GatewayIntegrationStore,
)
from everos.entrypoints.memo_vault.storage import VaultStore
from everos.entrypoints.memo_vault.tenancy import manager as tenant_manager
from fastapi import FastAPI

ENV = "did-testnet"
NOW = "2026-12-30T08:00:00Z"


def _claims(
    *,
    account_id: str,
    memo_did: str | None = None,
    operation_id: str = "account.link.preview",
    verified_wallet: str | None = None,
    verified_email: str | None = None,
) -> DelegationClaims:
    now_ts = int(datetime.now(UTC).timestamp())
    return DelegationClaims(
        iss="https://gateway.test",
        aud="vault-private",
        iat=now_ts,
        exp=now_ts + 300,
        jti=str(uuid.uuid4()),
        environment=ENV,
        chain_id=97,
        actor_type="memo",
        memo_did=memo_did,
        agent_did=None,
        agent_relation_revision=None,
        app_id=None,
        request_id=str(uuid.uuid4()),
        attempt_id=str(uuid.uuid4()),
        operation_id=operation_id,
        phase="execute",
        owner_memo_did=memo_did,
        account_id=account_id,
        verified_wallet=verified_wallet,
        verified_email=verified_email,
        space_id=None,
        project_ids=[],
        grant_id=None,
        grant_revision=None,
        billing_authorization_id=None,
        method="POST",
        path="/api/v1/integrations/gateway/requests",
        body_sha256=None,
    )


def _setup_root(tmp_path: Path) -> tuple[VaultStore, GatewayIntegrationStore, FastAPI]:
    data_dir = tmp_path / "vault_data"
    root_store = VaultStore(data_dir)
    root_store.initialize()
    gw_store = GatewayIntegrationStore(root_store)
    gw_store.initialize()
    root_app = FastAPI()
    root_app.state.vault_store = root_store
    root_app.state.everos_adapter = None
    return root_store, gw_store, root_app


def _seed_legacy_user_with_data(
    root_store: VaultStore,
    root_app: FastAPI,
    *,
    email: str,
    password_hash: str,
    wallet: str | None = None,
    project_name: str = "Legacy Project",
    memory_title: str = "Legacy Memory",
) -> tuple[str, str, str]:
    with root_store.connect() as db:
        user_id = f"usr_{uuid.uuid4().hex[:16]}"
        db.execute(
            """INSERT INTO vault_email_users
               (id, email, password_hash, display_name, created_at, last_login_at)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (user_id, email, password_hash, "Legacy Holder", NOW, NOW),
        )
        if wallet:
            db.execute(
                """INSERT INTO vault_identity_links
                   (identity_type, identity_scope, identity_value, user_id, created_at)
                   VALUES ('wallet', 'global', ?, ?, ?)""",
                (wallet.lower(), user_id, NOW),
            )
        if "@" in email and password_hash.startswith("scrypt$"):
            db.execute(
                """INSERT INTO vault_identity_links
                   (identity_type, identity_scope, identity_value, user_id, created_at)
                   VALUES ('verified_email', 'global', ?, ?, ?)""",
                (email.lower(), user_id, NOW),
            )
    namespace = root_store.user_space(user_id)
    tenant_store = tenant_manager(root_app).for_space(namespace).state.vault_store
    proj = tenant_store.create_project(name=project_name, parent_project_id=None)
    with tenant_store.connect() as tdb:
        mem_id = f"mem_{uuid.uuid4().hex[:12]}"
        tdb.execute(
            """INSERT INTO memories
               (id, everos_memory_id, namespace, kind, memory_type, status, evidence_kind, confirmed_at)
               VALUES (?, ?, ?, 'fact', 'atomic_fact', 'confirmed', 'conversation', ?)""",
            (mem_id, f"ever_{mem_id}", namespace, NOW),
        )
    return user_id, namespace, str(proj["project_id"])


def test_wallet_user_links_directly_to_legacy_namespace_without_duplicate_tenant(
    tmp_path: Path,
) -> None:
    root_store, gw_store, root_app = _setup_root(tmp_path)
    wallet = "0x4e68a5fba65ca722682e173cdd800842f06f1f72"
    legacy_uid, legacy_ns, legacy_proj_id = _seed_legacy_user_with_data(
        root_store,
        root_app,
        email=f"wallet:{wallet}",
        password_hash="!external",
        wallet=wallet,
    )
    gw_did = "did:memo:bsc:97:wallet_holder_1"
    gw_acc = "acc_wallet_1"

    # discover 仅凭 JWT 可信 verified_wallet 命中，且不泄露项目名/记忆内容/邮箱
    disc, _ = op_account_link_discover(
        gw_store,
        _claims(
            account_id=gw_acc,
            memo_did=gw_did,
            operation_id="account.link.discover",
            verified_wallet=wallet,
        ),
        {},
    )
    assert disc["has_candidate"] is True
    assert disc["auto_linked"] is False
    assert disc["requires_holder_confirmation"] is True
    cand = disc["candidates"][0]
    assert cand == {
        "legacy_vault_user_id": legacy_uid,
        "matched_by": ["verified_wallet"],
        "status": "unlinked",
        "already_linked": False,
        "conflict": False,
        "verification_methods": ["legacy_session_approval"],
    }
    assert "Legacy Project" not in str(disc)
    assert "Secret historical memory body" not in str(disc)

    # 拒绝客户端自行指定任意钱包查询
    with pytest.raises(GatewayContractError) as bad_disc:
        op_account_link_discover(
            gw_store,
            _claims(account_id=gw_acc, memo_did=gw_did, operation_id="account.link.discover"),
            {"wallet_address": wallet},
        )
    assert bad_disc.value.status_code == 422

    # 预览 -> 纯钱包账号在独立 Vault 登录批准 -> 确认关联
    preview, _ = op_account_link_preview(
        gw_store,
        _claims(account_id=gw_acc, memo_did=gw_did, operation_id="account.link.preview"),
        {"legacy_vault_user_id": legacy_uid},
    )
    approval = approve_account_link_challenge(
        root_store,
        challenge_id=preview["challenge_id"],
        approved_by_user_id=legacy_uid,
    )
    confirm, _ = op_account_link_confirm(
        gw_store,
        _claims(account_id=gw_acc, memo_did=gw_did, operation_id="account.link.confirm"),
        {
            "challenge_id": preview["challenge_id"],
            "holder_confirmed": True,
            "legacy_approval_token": approval["legacy_approval_token"],
        },
    )
    assert confirm["status"] == "linked"
    assert confirm["tenant_rebound"] is True
    assert confirm["dual_tenant_detected"] is False
    assert confirm["unified_namespace_active"] is True
    assert confirm["counts_preserved"] is True
    assert legacy_proj_id in confirm["linked_project_ids"]

    # 直接指向真实历史 namespace，没有多创建空占位用户
    did_link = gw_store.get_memo_did_link(ENV, gw_did)
    assert did_link is not None
    assert did_link["vault_user_id"] == legacy_uid
    assert did_link["namespace"] == legacy_ns
    with root_store.connect() as db:
        total_users = db.execute("SELECT COUNT(*) FROM vault_email_users").fetchone()[0]
    assert total_users == 1

    # 双向读写：通过该 namespace 写入新项目，历史租户立即可见（零复制）
    gw_tenant = tenant_manager(root_app).for_space(did_link["namespace"]).state.vault_store
    new_proj = gw_tenant.create_project(name="Gateway Created Project", parent_project_id=None)
    legacy_tenant = tenant_manager(root_app).for_space(legacy_ns).state.vault_store
    assert legacy_tenant.has_project(new_proj["project_id"])

    # 同一历史账号禁止被另一个 Gateway 账号重复认领
    with pytest.raises(GatewayContractError) as conflict_exc:
        op_account_link_preview(
            gw_store,
            _claims(
                account_id="acc_attacker",
                memo_did="did:memo:bsc:97:attacker",
                operation_id="account.link.preview",
            ),
            {"legacy_vault_user_id": legacy_uid},
        )
    assert conflict_exc.value.status_code == 409
    assert conflict_exc.value.code == "LEGACY_ACCOUNT_CONFLICT"


def test_email_user_rebinds_empty_placeholder_is_reversible_and_relinkable(
    tmp_path: Path,
) -> None:
    root_store, gw_store, root_app = _setup_root(tmp_path)
    email = "alice@example.com"
    pw = "StrongPassword123!"
    legacy_uid, legacy_ns, _ = _seed_legacy_user_with_data(
        root_store,
        root_app,
        email=email,
        password_hash=hash_password(pw),
    )
    gw_did = "did:memo:bsc:97:alice"
    gw_acc = "acc_alice"

    # 先产生一个空占位 Gateway 租户（无任何业务数据）
    placeholder = gw_store.ensure_memo_did_link(ENV, gw_did, account_id=gw_acc)
    assert placeholder["namespace"] != legacy_ns

    disc, _ = op_account_link_discover(
        gw_store,
        _claims(
            account_id=gw_acc,
            memo_did=gw_did,
            operation_id="account.link.discover",
            verified_email=email,
        ),
        {},
    )
    assert disc["candidates"][0]["verification_methods"] == [
        "legacy_password",
        "legacy_session_approval",
    ]

    preview, _ = op_account_link_preview(
        gw_store,
        _claims(account_id=gw_acc, memo_did=gw_did, operation_id="account.link.preview"),
        {"legacy_vault_user_id": legacy_uid},
    )
    confirm, _ = op_account_link_confirm(
        gw_store,
        _claims(account_id=gw_acc, memo_did=gw_did, operation_id="account.link.confirm"),
        {
            "challenge_id": preview["challenge_id"],
            "holder_confirmed": True,
            "legacy_email": email,
            "legacy_password": pw,
        },
    )
    assert confirm["tenant_rebound"] is True
    assert confirm["dual_tenant_detected"] is False
    assert gw_store.get_memo_did_link(ENV, gw_did)["namespace"] == legacy_ns

    # 解除关联：恢复原占位绑定、零删除历史数据
    unlinked, _ = op_account_link_unlink(
        gw_store,
        _claims(account_id=gw_acc, memo_did=gw_did, operation_id="account.link.unlink"),
        {"link_id": confirm["link_id"]},
    )
    assert unlinked["historical_data_deleted"] is False
    assert unlinked["binding_restored"] is True
    assert unlinked["counts_preserved"] is True
    assert gw_store.get_memo_did_link(ENV, gw_did)["namespace"] == placeholder["namespace"]

    # 重新关联：再次无损重绑到真实历史 namespace
    preview2, _ = op_account_link_preview(
        gw_store,
        _claims(account_id=gw_acc, memo_did=gw_did, operation_id="account.link.preview"),
        {"legacy_vault_user_id": legacy_uid},
    )
    confirm2, _ = op_account_link_confirm(
        gw_store,
        _claims(account_id=gw_acc, memo_did=gw_did, operation_id="account.link.confirm"),
        {
            "challenge_id": preview2["challenge_id"],
            "holder_confirmed": True,
            "legacy_email": email,
            "legacy_password": pw,
        },
    )
    assert confirm2["tenant_rebound"] is True
    assert confirm2["counts_preserved"] is True
    assert gw_store.get_memo_did_link(ENV, gw_did)["namespace"] == legacy_ns


def test_dual_tenant_with_data_on_both_sides_never_auto_overwrites_or_merges(
    tmp_path: Path,
) -> None:
    root_store, gw_store, root_app = _setup_root(tmp_path)
    wallet = "0x87102fe0b6c53d69ee642e4ab7dce7982177ee6d"
    legacy_uid, legacy_ns, _ = _seed_legacy_user_with_data(
        root_store,
        root_app,
        email=f"wallet:{wallet}",
        password_hash="!external",
        wallet=wallet,
    )
    gw_did = "did:memo:bsc:97:dual"
    gw_acc = "acc_dual"

    # Gateway 租户已经写入了真实项目数据
    gw_link = gw_store.ensure_memo_did_link(ENV, gw_did, account_id=gw_acc)
    gw_tenant = tenant_manager(root_app).for_space(gw_link["namespace"]).state.vault_store
    gw_proj = gw_tenant.create_project(name="Existing Gateway Project", parent_project_id=None)

    preview, _ = op_account_link_preview(
        gw_store,
        _claims(account_id=gw_acc, memo_did=gw_did, operation_id="account.link.preview"),
        {"legacy_vault_user_id": legacy_uid},
    )
    approval = approve_account_link_challenge(
        root_store,
        challenge_id=preview["challenge_id"],
        approved_by_user_id=legacy_uid,
    )
    confirm, _ = op_account_link_confirm(
        gw_store,
        _claims(account_id=gw_acc, memo_did=gw_did, operation_id="account.link.confirm"),
        {
            "challenge_id": preview["challenge_id"],
            "holder_confirmed": True,
            "legacy_approval_token": approval["legacy_approval_token"],
        },
    )
    assert confirm["status"] == "linked"
    assert confirm["tenant_rebound"] is False
    assert confirm["dual_tenant_detected"] is True
    assert confirm["unified_namespace_active"] is False
    # 绝不覆盖既有 Gateway 绑定，且保留历史数据
    assert gw_store.get_memo_did_link(ENV, gw_did)["namespace"] == gw_link["namespace"]
    assert gw_tenant.has_project(gw_proj["project_id"])
    assert confirm["linked_space_id"].startswith("vs_legacy_")


def test_discover_without_verified_claims_returns_empty_and_conflict_flag_works(
    tmp_path: Path,
) -> None:
    root_store, gw_store, root_app = _setup_root(tmp_path)
    wallet = "0x1111111111111111111111111111111111111111"
    legacy_uid, legacy_ns, _ = _seed_legacy_user_with_data(
        root_store,
        root_app,
        email=f"wallet:{wallet}",
        password_hash="!external",
        wallet=wallet,
    )

    empty_disc, _ = op_account_link_discover(
        gw_store,
        _claims(account_id="acc_no_claims", memo_did=None, operation_id="account.link.discover"),
        {},
    )
    assert empty_disc["has_candidate"] is False
    assert empty_disc["reason"] == "NO_VERIFIED_IDENTITY_CLAIMS"

    # 已被另一 Gateway owner_memo_did 活跃绑定时，discover 标记 conflict=True
    with root_store.connect() as db:
        db.execute(
            """INSERT INTO vault_memo_did_links
               (environment, memo_did, vault_user_id, namespace, account_id, status, created_at, updated_at)
               VALUES (?, 'did:memo:bsc:97:other_owner', ?, ?, 'acc_other', 'active', ?, ?)""",
            (ENV, legacy_uid, legacy_ns, NOW, NOW),
        )
    conflict_disc, _ = op_account_link_discover(
        gw_store,
        _claims(
            account_id="acc_new",
            memo_did="did:memo:bsc:97:new_owner",
            operation_id="account.link.discover",
            verified_wallet=wallet,
        ),
        {},
    )
    assert conflict_disc["candidates"][0]["conflict"] is True
    assert conflict_disc["candidates"][0]["status"] == "conflict"
