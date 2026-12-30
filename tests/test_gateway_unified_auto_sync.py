"""统一登录自动同步 Vault 数据、namespace 复用、双向项目同步与安全边界回归测试。"""

from __future__ import annotations

import hashlib
import json
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import jwt as pyjwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import FastAPI
from fastapi.testclient import TestClient
from jwt.algorithms import RSAAlgorithm

from everos.entrypoints.memo_vault.gateway_integration import (
    GatewayIntegrationConfig,
    install_gateway_integration,
    router as gateway_router,
)
from everos.entrypoints.memo_vault.gateway_integration.canonical import canonical_sha256
from everos.entrypoints.memo_vault.gateway_integration.ops_account_link import (
    ensure_account_link_tables,
)
from everos.entrypoints.memo_vault.gateway_integration.ops_artifacts import (
    record_artifact_version,
)
from everos.entrypoints.memo_vault.auth import (
    OwnerSecurity,
    install_owner_security,
)
from everos.entrypoints.memo_vault.routes import (
    memories as memories_router,
    projects as projects_router,
)
from everos.entrypoints.memo_vault.storage import VaultStore
from everos.entrypoints.memo_vault.tenancy import manager as tenant_manager

ENV = "did-testnet"
NOW = "2026-12-30T08:00:00Z"
EXEC_PATH = "/api/v1/integrations/gateway/requests"


def _build_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[FastAPI, Any, str]:
    priv_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    kid = "gw-unified-sync-key"
    jwk = json.loads(RSAAlgorithm.to_jwk(priv_key.public_key()))
    jwk.update({"kid": kid, "use": "sig", "alg": "RS256"})
    jwks_json = json.dumps({"keys": [jwk]})

    monkeypatch.setenv("MEMO_VAULT_UI_ORIGINS", "http://testserver")
    data_dir = tmp_path / "vault_unified_data"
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
    return app, priv_key, kid


def _gw_exec(
    client: TestClient,
    priv_key: Any,
    kid: str,
    *,
    account_id: str,
    memo_did: str | None,
    operation_id: str,
    resource: dict[str, Any] | None = None,
    input_data: dict[str, Any] | None = None,
    verified_wallet: str | None = None,
    verified_email: str | None = None,
) -> Any:
    req_id = str(uuid.uuid4())
    att_id = str(uuid.uuid4())
    owner = memo_did or f"did:memo:account:{account_id}"
    res_obj = resource or {"owner_memo_did": owner}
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
    body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    now_ts = int(datetime.now(UTC).timestamp())
    claims: dict[str, Any] = {
        "iss": "https://gateway.test",
        "aud": "vault-private",
        "iat": now_ts,
        "exp": now_ts + 300,
        "jti": str(uuid.uuid4()),
        "environment": ENV,
        "chain_id": 97,
        "actor_type": "memo",
        "memo_did": owner,
        "agent_did": None,
        "agent_relation_revision": None,
        "app_id": None,
        "request_id": req_id,
        "attempt_id": att_id,
        "operation_id": operation_id,
        "phase": "execute",
        "owner_memo_did": owner,
        "account_id": account_id,
        "space_id": res_obj.get("space_id"),
        "project_ids": [],
        "grant_id": None,
        "grant_revision": None,
        "billing_authorization_id": None,
        "method": "POST",
        "path": EXEC_PATH,
        "body_sha256": hashlib.sha256(body).hexdigest(),
    }
    if verified_wallet:
        claims["verified_wallet"] = verified_wallet
    if verified_email:
        claims["verified_email"] = verified_email
    tok = pyjwt.encode(claims, priv_key, algorithm="RS256", headers={"kid": kid})
    return client.post(
        EXEC_PATH,
        content=body,
        headers={
            "Authorization": f"Bearer {tok}",
            "X-Request-ID": req_id,
            "X-Memo-Contract-Version": "1",
            "Content-Type": "application/json",
        },
    )


def _seed_standalone_user(
    app: FastAPI,
    *,
    user_id: str,
    namespace: str,
    email: str,
    display_name: str,
    wallet: str | None = None,
    verified_email: str | None = None,
    project_name: str | None = None,
    memory_summary: str | None = None,
) -> dict[str, Any]:
    root_store = app.state.vault_store
    with root_store.connect() as db:
        db.execute(
            """INSERT INTO vault_email_users
               (id, email, password_hash, display_name, created_at, last_login_at)
               VALUES (?, ?, '!wallet_only', ?, ?, ?)""",
            (user_id, email, display_name, NOW, NOW),
        )
        db.execute(
            "INSERT INTO vault_user_spaces (user_id, namespace) VALUES (?, ?)",
            (user_id, namespace),
        )
        if wallet:
            db.execute(
                """INSERT INTO vault_identity_links
                   (identity_type, identity_scope, identity_value, user_id, created_at)
                   VALUES ('wallet', 'global', ?, ?, ?)""",
                (wallet.lower(), user_id, NOW),
            )
        if verified_email:
            db.execute(
                """INSERT INTO vault_identity_links
                   (identity_type, identity_scope, identity_value, user_id, created_at)
                   VALUES ('verified_email', 'global', ?, ?, ?)""",
                (verified_email.lower(), user_id, NOW),
            )
        db.commit()

    tenant_app = tenant_manager(app).for_space(namespace)
    t_store = tenant_app.state.vault_store
    project = None
    if project_name:
        project = t_store.create_project(
            name=project_name, parent_project_id=None, description="standalone project"
        )
    if memory_summary and project is not None:
        mem_id = f"mem_{user_id}_1"
        with t_store.connect() as tdb:
            tdb.execute(
                """INSERT INTO memories
                   (id, everos_memory_id, namespace, kind, memory_type, status, evidence_kind, confirmed_at)
                   VALUES (?, ?, ?, 'fact', 'atomic_fact', 'confirmed', 'conversation', ?)""",
                (mem_id, f"ever_{mem_id}", str(project["project_id"]), NOW),
            )
            tdb.commit()
    return {"user_id": user_id, "namespace": namespace, "tenant_store": t_store, "project": project}


def test_unified_login_auto_syncs_vault_space_projects_memories_artifacts_and_bidirectional_sync(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, priv_key, kid = _build_env(tmp_path, monkeypatch)

    alice_wallet = "0x1111111111111111111111111111111111111111"
    bob_wallet = "0x2222222222222222222222222222222222222222"

    alice = _seed_standalone_user(
        app,
        user_id="usr_alice11111111",
        namespace="a1111111111111111111111111111111",
        email="alice@example.com",
        display_name="Alice",
        wallet=alice_wallet,
        project_name="Alice Standalone Proj",
        memory_summary="Alice remembers unified login works without manual linking.",
    )
    _seed_standalone_user(
        app,
        user_id="usr_bob2222222222",
        namespace="b2222222222222222222222222222222",
        email="bob@example.com",
        display_name="Bob",
        wallet=bob_wallet,
        project_name="Bob Secret Proj",
        memory_summary="Bob private memory must never leak to Alice.",
    )

    with TestClient(app) as client:
        # 1. Alice 统一登录后无需调用 account.link.*，直接 space.list 自动识别并复用现有 namespace
        res_spaces = _gw_exec(
            client,
            priv_key,
            kid,
            account_id="gw_acc_alice",
            memo_did="did:memo:alice",
            verified_wallet=alice_wallet,
            operation_id="space.list",
        )
        assert res_spaces.status_code == 200, res_spaces.text
        items = res_spaces.json()["result"]["items"]
        assert len(items) == 1
        alice_space_id = items[0]["space_id"]
        assert alice["project"]["project_id"] in items[0]["project_ids"]

        # 无重复空 namespace 创建
        with app.state.vault_store.connect() as db:
            assert db.execute("SELECT COUNT(*) FROM vault_user_spaces").fetchone()[0] == 2

        # 预置一条原始资料到 Alice 自动同步后的空间，验证 Gateway 可读
        record_artifact_version(
            alice["tenant_store"],
            artifact_id="art_alice_1",
            version_id="ver_alice_1",
            space_id=alice_space_id,
            project_id=str(alice["project"]["project_id"]),
            kind="web_page",
            name="alice-note.txt",
            media_type="text/plain",
            raw_bytes=b"Alice captured artifact bytes",
            source_kind="capture",
            source_ref_id="cap_alice_1",
        )

        # 2. 独立 Vault 新建项目后，Gateway 立即可见
        proj2 = alice["tenant_store"].create_project(
            name="Alice Live Vault Proj", parent_project_id=None, description="created in Vault"
        )
        res_projects = _gw_exec(
            client,
            priv_key,
            kid,
            account_id="gw_acc_alice",
            memo_did="did:memo:alice",
            verified_wallet=alice_wallet,
            operation_id="project.list",
            resource={"owner_memo_did": "did:memo:alice", "space_id": alice_space_id},
        )
        assert res_projects.status_code == 200, res_projects.text
        pids = {p["project_id"] for p in res_projects.json()["result"]["items"]}
        assert alice["project"]["project_id"] in pids
        assert proj2["project_id"] in pids

        # 3. Gateway 新建空间（复用已有 namespace）后，独立 Vault 可见其根项目
        res_new_space = _gw_exec(
            client,
            priv_key,
            kid,
            account_id="gw_acc_alice",
            memo_did="did:memo:alice",
            verified_wallet=alice_wallet,
            operation_id="space.ensure",
            input_data={
                "client_space_key": "gw:alice:new-space",
                "platform": "memo_plugins",
                "display_name": "GW Created Space",
            },
        )
        assert res_new_space.status_code == 201, res_new_space.text
        gw_space = res_new_space.json()["result"]
        gw_root_pid = gw_space["project_ids"][0]
        vault_pids = {p["project_id"] for p in alice["tenant_store"].list_projects()}
        assert gw_root_pid in vault_pids

        # 仍只有 2 个 namespace（无重复空 namespace）
        with app.state.vault_store.connect() as db:
            assert db.execute("SELECT COUNT(*) FROM vault_user_spaces").fetchone()[0] == 2

        # 4. Gateway 读取 Alice 记忆与采集资料（使用正确 namespace）
        from everos.entrypoints.memo_vault.adapter import EverOSMemoryRecord

        class _StubEverOSAdapter:
            async def list_user_memories(
                self, *, app_id: str, project_id: str, user_id: str, memory_type: str
            ) -> list[EverOSMemoryRecord]:
                if project_id == str(alice["project"]["project_id"]) and memory_type == "atomic_fact":
                    return [
                        EverOSMemoryRecord(
                            memory_id="ever_mem_usr_alice11111111_1",
                            memory_type="atomic_fact",
                            content="Alice remembers unified login works without manual linking.",
                            timestamp=NOW,
                            metadata={},
                        )
                    ]
                return []

        alice_tenant_app = app.state.gateway_integration_dispatcher._tenant_app_for_namespace(alice["namespace"])
        alice_tenant_app.state.everos_adapter = _StubEverOSAdapter()
        res_mem = _gw_exec(
            client,
            priv_key,
            kid,
            account_id="gw_acc_alice",
            memo_did="did:memo:alice",
            verified_wallet=alice_wallet,
            operation_id="memory.list",
            resource={
                "owner_memo_did": "did:memo:alice",
                "space_id": alice_space_id,
                "project_id": str(alice["project"]["project_id"]),
            },
            input_data={"status": "all"},
        )
        assert res_mem.status_code == 200, res_mem.text
        assert len(res_mem.json()["result"]["items"]) >= 1

        res_art = _gw_exec(
            client,
            priv_key,
            kid,
            account_id="gw_acc_alice",
            memo_did="did:memo:alice",
            verified_wallet=alice_wallet,
            operation_id="artifact.list",
            resource={"owner_memo_did": "did:memo:alice", "space_id": alice_space_id},
        )
        assert res_art.status_code == 200, res_art.text
        assert len(res_art.json()["result"]["items"]) == 1

        # 5. 跨账号隔离：Bob 看不到 Alice 空间，越权访问被拒绝
        res_bob_spaces = _gw_exec(
            client,
            priv_key,
            kid,
            account_id="gw_acc_bob",
            memo_did="did:memo:bob",
            verified_wallet=bob_wallet,
            operation_id="space.list",
        )
        assert res_bob_spaces.status_code == 200
        assert alice_space_id not in {
            s["space_id"] for s in res_bob_spaces.json()["result"]["items"]
        }

        res_bob_cross = _gw_exec(
            client,
            priv_key,
            kid,
            account_id="gw_acc_bob",
            memo_did="did:memo:bob",
            verified_wallet=bob_wallet,
            operation_id="memory.list",
            resource={"owner_memo_did": "did:memo:bob", "space_id": alice_space_id},
        )
        assert res_bob_cross.status_code == 403

        # 6. 无效 space_id 返回明确 404
        res_invalid = _gw_exec(
            client,
            priv_key,
            kid,
            account_id="gw_acc_alice",
            memo_did="did:memo:alice",
            verified_wallet=alice_wallet,
            operation_id="memory.list",
            resource={"owner_memo_did": "did:memo:alice", "space_id": "vs_missing"},
        )
        assert res_invalid.status_code == 404
        assert res_invalid.json()["code"] == "SPACE_NOT_FOUND"


def test_unified_auto_sync_blocks_dual_data_merge_and_ambiguous_matches_and_respects_unlink(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, priv_key, kid = _build_env(tmp_path, monkeypatch)

    # 歧义邮箱：两个独立 Vault 用户匹配同一 verified_email
    _seed_standalone_user(
        app,
        user_id="usr_dup_1",
        namespace="d1111111111111111111111111111111",
        email="dup-primary@example.com",
        display_name="Dup1",
        verified_email="dup@example.com",
        project_name="Dup1 Proj",
    )
    _seed_standalone_user(
        app,
        user_id="usr_dup_2",
        namespace="d2222222222222222222222222222222",
        email="dup@example.com",
        display_name="Dup2",
        project_name="Dup2 Proj",
    )

    # 双边均有业务数据：严禁自动合并
    solo_wallet = "0x3333333333333333333333333333333333333333"
    _seed_standalone_user(
        app,
        user_id="usr_solo_legacy",
        namespace="c3333333333333333333333333333333",
        email="solo@example.com",
        display_name="Solo Legacy",
        wallet=solo_wallet,
        project_name="Legacy Business Proj",
    )

    # 内部解除关联后不得静默恢复，原始数据完整保留
    unlink_wallet = "0x4444444444444444444444444444444444444444"
    unlinked_user = _seed_standalone_user(
        app,
        user_id="usr_unlinked_keep",
        namespace="e4444444444444444444444444444444",
        email="keep@example.com",
        display_name="Keep",
        wallet=unlink_wallet,
        project_name="Preserved Proj",
    )
    with app.state.vault_store.connect() as db:
        ensure_account_link_tables(db)
        db.execute(
            """INSERT INTO gateway_account_links
               (link_id, gateway_account_id, owner_memo_did, legacy_vault_user_id,
                status, created_at, confirmed_at, unlinked_at)
               VALUES ('lnk_revoked_1', 'gw_acc_keep', 'did:memo:keep', 'usr_unlinked_keep',
                       'unlinked', '2026-12-01T00:00:00Z', '2026-12-01T00:01:00Z', '2026-12-02T00:00:00Z')"""
        )
        db.commit()

    with TestClient(app) as client:
        # 歧义邮箱不自动绑定
        res_dup = _gw_exec(
            client,
            priv_key,
            kid,
            account_id="gw_acc_dup",
            memo_did="did:memo:dup",
            verified_email="dup@example.com",
            operation_id="space.list",
        )
        assert res_dup.status_code == 200
        assert res_dup.json()["result"]["items"] == []

        # Gateway 侧先创建空间（模拟双边都有业务数据）
        res_gw_first = _gw_exec(
            client,
            priv_key,
            kid,
            account_id="gw_acc_solo",
            memo_did="did:memo:solo",
            operation_id="space.ensure",
            input_data={
                "client_space_key": "gw:solo:1",
                "platform": "memo_plugins",
                "display_name": "GW Solo Space",
            },
        )
        assert res_gw_first.status_code == 201
        gw_solo_space_id = res_gw_first.json()["result"]["space_id"]

        # 随后携带同一 verified_wallet：双边都有数据 -> 严禁自动合并
        res_solo_after = _gw_exec(
            client,
            priv_key,
            kid,
            account_id="gw_acc_solo",
            memo_did="did:memo:solo",
            verified_wallet=solo_wallet,
            operation_id="space.list",
        )
        assert res_solo_after.status_code == 200
        assert [s["space_id"] for s in res_solo_after.json()["result"]["items"]] == [
            gw_solo_space_id
        ]

        # 已解除关联的账号不得被自动同步重新暴露
        res_keep = _gw_exec(
            client,
            priv_key,
            kid,
            account_id="gw_acc_keep",
            memo_did="did:memo:keep",
            verified_wallet=unlink_wallet,
            operation_id="space.list",
        )
        assert res_keep.status_code == 200
        assert res_keep.json()["result"]["items"] == []
        assert "Preserved Proj" in {p["name"] for p in unlinked_user["tenant_store"].list_projects()}

        # 无空间账号返回空列表
        res_empty = _gw_exec(
            client,
            priv_key,
            kid,
            account_id="gw_acc_fresh",
            memo_did="did:memo:fresh",
            verified_wallet="0x5555555555555555555555555555555555555555",
            operation_id="space.list",
        )
        assert res_empty.status_code == 200
        assert res_empty.json()["result"]["items"] == []
