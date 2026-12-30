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


def test_real_api_bidirectional_project_sync_artifacts_memories_and_full_unlink_revocation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """通过真实 FastAPI HTTP API 验证：
    1. 独立 Vault 新建项目后 Gateway 立即可查；
    2. Gateway 新建空间与项目后独立 Vault 立即可见；
    3. 记忆与采集资料双向可访问（零复制）；
    4. 解除关联同步归档关联期间新建的 Gateway 空间，彻底阻断旧记忆与资料读取；
    5. 保留全部原始数据，重新关联后恢复所有空间与数据访问。
    """
    import hashlib
    import json

    import jwt as pyjwt
    from cryptography.hazmat.primitives.asymmetric import rsa
    from fastapi.testclient import TestClient
    from jwt.algorithms import RSAAlgorithm

    from everos.entrypoints.memo_vault.auth import (
        OwnerSecurity,
        install_owner_security,
    )
    from everos.entrypoints.memo_vault.gateway_integration.canonical import (
        canonical_sha256,
    )
    from everos.entrypoints.memo_vault.gateway_integration.config import (
        GatewayIntegrationConfig,
    )
    from everos.entrypoints.memo_vault.gateway_integration.router import (
        install_gateway_integration,
        router as gateway_router,
    )
    from everos.entrypoints.memo_vault.routes import (
        memories as memories_router,
        projects as projects_router,
    )

    priv_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    kid = "gw-interop-key"
    jwk = json.loads(RSAAlgorithm.to_jwk(priv_key.public_key()))
    jwk.update({"kid": kid, "use": "sig", "alg": "RS256"})
    jwks_json = json.dumps({"keys": [jwk]})

    monkeypatch.setenv("MEMO_VAULT_UI_ORIGINS", "http://testserver")
    data_dir = tmp_path / "vault_http_data"
    root_store = VaultStore(data_dir)
    root_store.initialize()

    app = FastAPI()
    app.state.vault_store = root_store
    app.state.everos_adapter = None
    app.state.owner_security = OwnerSecurity(
        data_dir, store=root_store, allowed_origins=["http://testserver"]
    )
    app.include_router(projects_router.router, prefix="/api/v1")
    app.include_router(memories_router.router, prefix="/api/v1")
    app.include_router(gateway_router, prefix="/api/v1")
    install_owner_security(app)

    cfg = GatewayIntegrationConfig(
        enabled=True,
        environment=ENV,
        chain_id=97,
        service_version="0.2.0-test",
        catalog_revision=1,
        jwks_static_json=jwks_json,
        issuer="https://gateway.test",
        audience="vault-private",
    )
    install_gateway_integration(app, config=cfg)

    gw_did = "did:memo:bsc:97:http_interop_owner"
    gw_acc = "acc_http_interop"
    exec_path = "/api/v1/integrations/gateway/requests"

    def sign_token(
        *,
        operation_id: str,
        body_bytes: bytes,
        request_id: str,
        attempt_id: str,
        space_id: str | None = None,
    ) -> str:
        now_ts = int(datetime.now(UTC).timestamp())
        claims = {
            "iss": "https://gateway.test",
            "aud": "vault-private",
            "iat": now_ts,
            "exp": now_ts + 300,
            "jti": str(uuid.uuid4()),
            "environment": ENV,
            "chain_id": 97,
            "actor_type": "memo",
            "memo_did": gw_did,
            "agent_did": None,
            "agent_relation_revision": None,
            "app_id": None,
            "request_id": request_id,
            "attempt_id": attempt_id,
            "operation_id": operation_id,
            "phase": "execute",
            "owner_memo_did": gw_did,
            "account_id": gw_acc,
            "space_id": space_id,
            "project_ids": [],
            "grant_id": None,
            "grant_revision": None,
            "billing_authorization_id": None,
            "method": "POST",
            "path": exec_path,
            "body_sha256": hashlib.sha256(body_bytes).hexdigest(),
        }
        return pyjwt.encode(claims, priv_key, algorithm="RS256", headers={"kid": kid})

    def gw_exec(
        client: TestClient,
        operation_id: str,
        *,
        resource: dict | None = None,
        input_data: dict | None = None,
    ):
        req_id = str(uuid.uuid4())
        att_id = str(uuid.uuid4())
        res_obj = resource or {"owner_memo_did": gw_did}
        inp_obj = input_data or {}
        payload = {
            "contract_version": "1",
            "request_id": req_id,
            "attempt_id": att_id,
            "parent_request_id": None,
            "operation_id": operation_id,
            "request_fingerprint": canonical_sha256(
                {"op": operation_id, "resource": res_obj, "input": inp_obj}
            ),
            "resource": res_obj,
            "input": inp_obj,
            "billing": {
                "mode": "free",
                "quote_id": None,
                "order_id": None,
                "authorization_id": None,
            },
        }
        body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode(
            "utf-8"
        )
        tok = sign_token(
            operation_id=operation_id,
            body_bytes=body,
            request_id=req_id,
            attempt_id=att_id,
            space_id=res_obj.get("space_id"),
        )
        return client.post(
            exec_path,
            content=body,
            headers={
                "Authorization": f"Bearer {tok}",
                "X-Request-ID": req_id,
                "X-Memo-Contract-Version": "1",
                "Content-Type": "application/json",
            },
        )

    with TestClient(app) as client:
        # 1. 独立 Vault 注册邮箱账号并创建初始项目 + 记忆
        reg = client.post(
            "/api/v1/auth/register",
            json={"email": "interop@example.com", "password": "StrongPassword123!"},
            headers={"Origin": "http://testserver"},
        )
        assert reg.status_code == 201, reg.text
        csrf = reg.json()["csrf_token"]
        legacy_uid = reg.json()["user"]["id"]
        owner_headers = {"Origin": "http://testserver", "X-Vault-CSRF": csrf}

        p_init = client.post(
            "/api/v1/projects",
            json={"name": "Vault-Initial-Project"},
            headers=owner_headers,
        )
        assert p_init.status_code in (200, 201), p_init.text
        p_init_id = p_init.json()["data"]["project_id"]

        # 在历史租户中插入一条正式记忆，用于验证读写与撤权拦截
        legacy_ns = app.state.vault_store.user_space(legacy_uid)
        legacy_tenant = tenant_manager(app).for_space(legacy_ns).state.vault_store
        mem_id = f"mem_{uuid.uuid4().hex[:10]}"
        with legacy_tenant.connect() as tdb:
            tdb.execute(
                """INSERT INTO memories
                   (id, everos_memory_id, namespace, kind, memory_type, status, evidence_kind, confirmed_at)
                   VALUES (?, ?, ?, 'fact', 'atomic_fact', 'confirmed', 'conversation', ?)""",
                (mem_id, f"ever_{mem_id}", legacy_ns, NOW),
            )

        # 2. Gateway 预览 -> 独立 Vault 登录态批准 -> Gateway 确认关联
        r_prev = gw_exec(
            client,
            "account.link.preview",
            input_data={"legacy_vault_user_id": legacy_uid},
        )
        assert r_prev.status_code == 200, r_prev.text
        challenge_id = r_prev.json()["result"]["challenge_id"]

        r_approve = client.post(
            "/api/v1/auth/account-link/approve",
            json={"challenge_id": challenge_id},
            headers=owner_headers,
        )
        assert r_approve.status_code == 200, r_approve.text
        approval_token = r_approve.json()["legacy_approval_token"]

        r_conf = gw_exec(
            client,
            "account.link.confirm",
            input_data={
                "challenge_id": challenge_id,
                "holder_confirmed": True,
                "legacy_approval_token": approval_token,
            },
        )
        assert r_conf.status_code == 200, r_conf.text
        conf_data = r_conf.json()["result"]
        legacy_space_id = conf_data["linked_space_id"]
        link_id = conf_data["link_id"]
        assert conf_data["tenant_rebound"] is True

        # 3. 关联后，独立 Vault 再新建一个项目 -> Gateway 立即可查询（实时同步，不依赖静态快照！）
        p_after = client.post(
            "/api/v1/projects",
            json={"name": "Vault-Created-After-Link"},
            headers=owner_headers,
        )
        assert p_after.status_code in (200, 201), p_after.text
        p_after_id = p_after.json()["data"]["project_id"]

        r_plist = gw_exec(
            client,
            "project.list",
            resource={"owner_memo_did": gw_did, "space_id": legacy_space_id},
        )
        assert r_plist.status_code == 200, r_plist.text
        gw_pids = {p["project_id"] for p in r_plist.json()["result"]["items"]}
        assert {p_init_id, p_after_id} <= gw_pids

        # 4. Gateway 在关联期间新建一个空间 + 项目 + 采集网页（生成 artifact）-> 独立 Vault 立即可见！
        r_new_sp = gw_exec(
            client,
            "space.ensure",
            input_data={
                "client_space_key": "linked-agent-space",
                "platform": "web",
                "display_name": "GW-Linked-Space",
            },
        )
        assert r_new_sp.status_code in (200, 201), r_new_sp.text
        new_space_id = r_new_sp.json()["result"]["space_id"]
        assert new_space_id != legacy_space_id

        r_new_proj = gw_exec(
            client,
            "project.create",
            resource={"owner_memo_did": gw_did, "space_id": new_space_id},
            input_data={"name": "GW-Created-Subproject"},
        )
        assert r_new_proj.status_code in (200, 201), r_new_proj.text
        gw_sub_pid = r_new_proj.json()["result"]["project_id"]

        # 独立 Vault API 查看 Gateway 新建的空间根项目与子项目
        v_projs = client.get("/api/v1/projects", headers=owner_headers)
        assert v_projs.status_code == 200, v_projs.text
        v_pids = {p["project_id"] for p in v_projs.json()["data"]["projects"]}
        assert gw_sub_pid in v_pids
        assert p_after_id in v_pids

        # 通过 Gateway 采集一篇网页，验证 artifact 可被 Gateway 查询
        r_cap = gw_exec(
            client,
            "capture.web",
            resource={
                "owner_memo_did": gw_did,
                "space_id": legacy_space_id,
                "project_id": p_after_id,
            },
            input_data={
                "payload": {
                    "schema_version": "memo-plugins.capture/1",
                    "request_id": f"cap_web_{uuid.uuid4().hex[:10]}",
                    "record_type": "web_page",
                    "captured_at": NOW,
                    "client": {"name": "memo-plugins", "version": "2.0.14"},
                    "source": {
                        "kind": "web",
                        "url": "https://example.com/interop-article",
                        "domain": "example.com",
                        "title": "Interop Article",
                    },
                    "capture": {
                        "mode": "page",
                        "scope": "full",
                        "status": "complete",
                        "truncated": False,
                        "total_units": 1,
                        "selected_units": 1,
                    },
                    "blocks": [{"id": "b1", "order": 1, "type": "paragraph", "text": "Hello interop"}],
                },
            },
        )
        assert r_cap.status_code in (200, 201), r_cap.text
        r_arts_before = gw_exec(
            client,
            "artifact.list",
            resource={"owner_memo_did": gw_did, "space_id": legacy_space_id},
        )
        assert r_arts_before.status_code == 200, r_arts_before.text
        assert len(r_arts_before.json()["result"]["items"]) >= 1

        # Gateway 可读取历史租户中的记忆
        r_mem_before = gw_exec(
            client,
            "memory.list",
            resource={"owner_memo_did": gw_did, "space_id": legacy_space_id},
        )
        assert r_mem_before.status_code == 200, r_mem_before.text

        # 5. 解除关联：必须同步归档 legacy_space_id 和关联期间新建的 new_space_id！
        r_unlink = gw_exec(
            client,
            "account.link.unlink",
            input_data={"link_id": link_id},
        )
        assert r_unlink.status_code == 200, r_unlink.text
        unlink_data = r_unlink.json()["result"]
        assert unlink_data["historical_data_deleted"] is False
        assert unlink_data["binding_restored"] is True
        assert {legacy_space_id, new_space_id} <= set(unlink_data["archived_space_ids"])

        # 解除关联后：活跃空间为空、无 space_id 项目列表为空
        r_sp_after = gw_exec(client, "space.list")
        assert r_sp_after.status_code == 200
        assert r_sp_after.json()["result"]["items"] == []

        r_pl_empty = gw_exec(client, "project.list")
        assert r_pl_empty.status_code == 200
        assert r_pl_empty.json()["result"]["items"] == []

        # 解除关联后：用旧 legacy_space_id 或新建 new_space_id 访问项目、记忆、资料全部被 403 ACCOUNT_LINK_REVOKED 拒绝！
        for revoked_sid in (legacy_space_id, new_space_id):
            for op_id in ("project.list", "memory.list", "artifact.list"):
                denied = gw_exec(
                    client,
                    op_id,
                    resource={"owner_memo_did": gw_did, "space_id": revoked_sid},
                )
                assert denied.status_code == 403, f"{op_id} on {revoked_sid}: {denied.status_code} {denied.text}"
                assert denied.json()["code"] == "ACCOUNT_LINK_REVOKED"

        # 独立 Vault 中全部原始数据完整保留！
        v_projs_after = client.get("/api/v1/projects", headers=owner_headers)
        assert v_projs_after.status_code == 200
        assert {p_init_id, p_after_id, gw_sub_pid} <= {
            p["project_id"] for p in v_projs_after.json()["data"]["projects"]
        }

        # 6. 重新关联：恢复 legacy_space_id 和关联期间新建的 new_space_id 及全部数据访问！
        r_prev2 = gw_exec(
            client,
            "account.link.preview",
            input_data={"legacy_vault_user_id": legacy_uid},
        )
        assert r_prev2.status_code == 200, r_prev2.text
        ch2 = r_prev2.json()["result"]["challenge_id"]
        r_app2 = client.post(
            "/api/v1/auth/account-link/approve",
            json={"challenge_id": ch2},
            headers=owner_headers,
        )
        assert r_app2.status_code == 200, r_app2.text
        r_conf2 = gw_exec(
            client,
            "account.link.confirm",
            input_data={
                "challenge_id": ch2,
                "holder_confirmed": True,
                "legacy_approval_token": r_app2.json()["legacy_approval_token"],
            },
        )
        assert r_conf2.status_code == 200, r_conf2.text
        assert {legacy_space_id, new_space_id} <= set(
            r_conf2.json()["result"]["restored_space_ids"]
        )

        # 恢复后项目与资料再次可读
        r_plist2 = gw_exec(
            client,
            "project.list",
            resource={"owner_memo_did": gw_did, "space_id": legacy_space_id},
        )
        assert r_plist2.status_code == 200
        assert {p_init_id, p_after_id, gw_sub_pid} <= {
            p["project_id"] for p in r_plist2.json()["result"]["items"]
        }
        r_arts2 = gw_exec(
            client,
            "artifact.list",
            resource={"owner_memo_did": gw_did, "space_id": legacy_space_id},
        )
        assert r_arts2.status_code == 200
        assert len(r_arts2.json()["result"]["items"]) >= 1
        r_mem2 = gw_exec(
            client,
            "memory.list",
            resource={"owner_memo_did": gw_did, "space_id": legacy_space_id},
        )
        assert r_mem2.status_code == 200

