"""Vault Gateway 私有接入适配层（P0-A）端到端测试。"""

from __future__ import annotations

import json
import time
import uuid
from pathlib import Path
from typing import Any

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient
from jwt.algorithms import RSAAlgorithm

from everos.entrypoints.memo_vault.app import app as vault_app
from everos.entrypoints.memo_vault.gateway_integration.canonical import (
    canonical_sha256,
    sha256_hex,
)
from everos.entrypoints.memo_vault.gateway_integration.config import (
    GatewayIntegrationConfig,
)
from everos.entrypoints.memo_vault.gateway_integration.router import (
    install_gateway_integration,
)
from everos.entrypoints.memo_vault.storage import VaultStore

MEMO_DID_A = "did:memo:bsc:97:1111111111111111111111111111111111111111:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
MEMO_DID_B = "did:memo:bsc:97:1111111111111111111111111111111111111111:bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
AGENT_DID_1 = "did:memo:agent:bsc:97:2222222222222222222222222222222222222222:cccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccc"


class GatewayTestSigner:
    """本地 RS256 签名器，模拟 Gateway 签发短期委托 JWT 与 JWKS。"""

    def __init__(
        self, *, issuer: str = "https://gateway.test", audience: str = "vault-private"
    ) -> None:
        self.private_key = rsa.generate_private_key(
            public_exponent=65537, key_size=2048
        )
        self.kid = "gw-test-key-1"
        self.issuer = issuer
        self.audience = audience
        jwk_dict = json.loads(RSAAlgorithm.to_jwk(self.private_key.public_key()))
        jwk_dict.update({"kid": self.kid, "use": "sig", "alg": "RS256"})
        self.jwks_json = json.dumps({"keys": [jwk_dict]})

    def sign(
        self,
        *,
        method: str,
        path: str,
        phase: str,
        operation_id: str,
        request_id: str | None = None,
        attempt_id: str | None = None,
        actor_type: str = "memo",
        memo_did: str | None = MEMO_DID_A,
        owner_memo_did: str | None = MEMO_DID_A,
        agent_did: str | None = None,
        space_id: str | None = None,
        project_ids: list[str] | None = None,
        body: bytes = b"",
        environment: str = "did-testnet",
        chain_id: int = 97,
        ttl_seconds: int = 120,
        iat_offset: int = 0,
        jti: str | None = None,
        issuer: str | None = None,
        audience: str | None = None,
        account_id: str | None = None,
    ) -> tuple[str, str, str]:
        now = int(time.time()) + iat_offset
        req_id = request_id or str(uuid.uuid4())
        att_id = attempt_id or str(uuid.uuid4())
        claims: dict[str, Any] = {
            "iss": issuer or self.issuer,
            "aud": audience or self.audience,
            "iat": now,
            "exp": now + ttl_seconds,
            "jti": jti or str(uuid.uuid4()),
            "environment": environment,
            "chain_id": chain_id,
            "actor_type": actor_type,
            "memo_did": memo_did,
            "agent_did": agent_did,
            "agent_relation_revision": "1" if agent_did else None,
            "app_id": None,
            "request_id": req_id,
            "attempt_id": att_id,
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
        token = jwt.encode(
            claims,
            self.private_key,
            algorithm="RS256",
            headers={"kid": self.kid},
        )
        return token, req_id, att_id


@pytest.fixture()
def gw_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("MEMO_VAULT_DATA_DIR", str(tmp_path / "vault-data"))
    monkeypatch.setenv("MEMO_VAULT_GATEWAY_ENABLED", "false")
    signer = GatewayTestSigner()
    config = GatewayIntegrationConfig(
        enabled=True,
        environment="did-testnet",
        chain_id=97,
        service_version="0.2.0-test",
        catalog_revision=1,
        jwks_static_json=signer.jwks_json,
        issuer=signer.issuer,
        audience=signer.audience,
    )
    with TestClient(vault_app) as client:
        store = VaultStore(tmp_path / "vault-data")
        store.initialize()
        vault_app.state.vault_store = store
        install_gateway_integration(vault_app, config=config)
        yield client, signer, config


def _exec_body(
    *,
    request_id: str,
    attempt_id: str,
    operation_id: str,
    resource: dict[str, Any],
    input_data: dict[str, Any],
    billing_mode: str = "free",
    fingerprint_override: str | None = None,
) -> bytes:
    fp = fingerprint_override or canonical_sha256(
        {"op": operation_id, "resource": resource, "input": input_data}
    )
    payload = {
        "contract_version": "1",
        "request_id": request_id,
        "attempt_id": attempt_id,
        "parent_request_id": None,
        "operation_id": operation_id,
        "request_fingerprint": fp,
        "resource": resource,
        "input": input_data,
        "billing": {
            "mode": billing_mode,
            "quote_id": None,
            "order_id": None,
            "authorization_id": None,
        },
    }
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode(
        "utf-8"
    )


def test_disabled_by_default_returns_404(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setenv("MEMO_VAULT_DATA_DIR", str(tmp_path / "disabled-data"))
    monkeypatch.setenv("MEMO_VAULT_GATEWAY_ENABLED", "false")
    with TestClient(vault_app) as client:
        install_gateway_integration(
            vault_app, config=GatewayIntegrationConfig(enabled=False)
        )
        resp = client.get("/api/v1/integrations/gateway/health")
        assert resp.status_code == 404
        assert resp.json()["code"] == "NOT_FOUND"


def test_health_and_capabilities_service_auth(gw_env):
    client, signer, _ = gw_env

    # /health
    token, req_id, _ = signer.sign(
        method="GET",
        path="/api/v1/integrations/gateway/health",
        phase="reconcile",
        operation_id="system.health",
        actor_type="service",
        memo_did=None,
        owner_memo_did=None,
    )
    r = client.get(
        "/api/v1/integrations/gateway/health",
        headers={"Authorization": f"Bearer {token}"},
    )
    assert r.status_code == 200
    body = r.json()
    assert body["service_id"] == "vault"
    assert body["contract_version"] == "1"
    assert body["ready"] is True
    assert body["status"] == "healthy"
    assert r.headers["X-Request-ID"] == req_id

    # /capabilities
    cap_tok, _, _ = signer.sign(
        method="GET",
        path="/api/v1/integrations/gateway/capabilities?contract_version=1",
        phase="reconcile",
        operation_id="system.capabilities",
        actor_type="service",
        memo_did=None,
        owner_memo_did=None,
    )
    r_cap = client.get(
        "/api/v1/integrations/gateway/capabilities?contract_version=1",
        headers={"Authorization": f"Bearer {cap_tok}"},
    )
    assert r_cap.status_code == 200
    ops = {op["operation_id"] for op in r_cap.json()["operations"]}
    assert {
        "space.list",
        "space.ensure",
        "space.update",
        "project.list",
        "project.create",
    } <= ops

    # 非 service 身份访问 /capabilities 被拒绝
    user_tok, _, _ = signer.sign(
        method="GET",
        path="/api/v1/integrations/gateway/capabilities",
        phase="reconcile",
        operation_id="system.capabilities",
        actor_type="memo",
    )
    r_deny = client.get(
        "/api/v1/integrations/gateway/capabilities",
        headers={"Authorization": f"Bearer {user_tok}"},
    )
    assert r_deny.status_code == 403


def test_jwt_security_t14_replay_and_body_binding(gw_env):
    client, signer, _ = gw_env
    path = "/api/v1/integrations/gateway/authorize"
    req_id = str(uuid.uuid4())
    att_id = str(uuid.uuid4())
    raw = json.dumps(
        {
            "contract_version": "1",
            "request_id": req_id,
            "attempt_id": att_id,
            "parent_request_id": None,
            "operation_id": "space.list",
            "request_fingerprint": canonical_sha256({"op": "space.list"}),
            "resource": {"owner_memo_did": MEMO_DID_A},
            "input": {},
        }
    ).encode("utf-8")

    # T14: 跨环境 / 跨链凭据必须拒绝
    bad_env_tok, _, _ = signer.sign(
        method="POST",
        path=path,
        phase="authorize",
        operation_id="space.list",
        request_id=req_id,
        attempt_id=att_id,
        body=raw,
        environment="mainnet",
        chain_id=56,
    )
    r_env = client.post(
        path,
        content=raw,
        headers={
            "Authorization": f"Bearer {bad_env_tok}",
            "X-Request-ID": req_id,
            "X-Memo-Contract-Version": "1",
            "Content-Type": "application/json",
        },
    )
    assert r_env.status_code == 403
    assert r_env.json()["code"] == "PERMISSION_DENIED"

    # 正常请求成功
    good_tok, _, _ = signer.sign(
        method="POST",
        path=path,
        phase="authorize",
        operation_id="space.list",
        request_id=req_id,
        attempt_id=att_id,
        body=raw,
    )
    headers = {
        "Authorization": f"Bearer {good_tok}",
        "X-Request-ID": req_id,
        "X-Memo-Contract-Version": "1",
        "Content-Type": "application/json",
    }
    r_ok = client.post(path, content=raw, headers=headers)
    assert r_ok.status_code == 200
    assert r_ok.json()["allowed"] is True

    # JTI 防重放：同一 JWT 二次发送返回 401
    r_replay = client.post(path, content=raw, headers=headers)
    assert r_replay.status_code == 401
    assert r_replay.json()["code"] == "UNAUTHENTICATED"

    # body 篡改返回 403
    tampered_tok, req_id2, att_id2 = signer.sign(
        method="POST",
        path=path,
        phase="authorize",
        operation_id="space.list",
        body=raw,
    )
    r_tamper = client.post(
        path,
        content=raw + b" ",
        headers={
            "Authorization": f"Bearer {tampered_tok}",
            "X-Request-ID": req_id2,
            "X-Memo-Contract-Version": "1",
            "Content-Type": "application/json",
        },
    )
    assert r_tamper.status_code == 403

    # 严格拒绝未知字段（extra="forbid"）
    req_id3, att_id3 = str(uuid.uuid4()), str(uuid.uuid4())
    extra_body = json.dumps(
        {
            "contract_version": "1",
            "request_id": req_id3,
            "attempt_id": att_id3,
            "parent_request_id": None,
            "operation_id": "space.list",
            "request_fingerprint": canonical_sha256({"op": "space.list"}),
            "resource": {"owner_memo_did": MEMO_DID_A},
            "input": {"unexpected_field": 123},
        }
    ).encode("utf-8")
    extra_tok, _, _ = signer.sign(
        method="POST",
        path=path,
        phase="authorize",
        operation_id="space.list",
        request_id=req_id3,
        attempt_id=att_id3,
        body=extra_body,
    )
    r_extra = client.post(
        path,
        content=extra_body,
        headers={
            "Authorization": f"Bearer {extra_tok}",
            "X-Request-ID": req_id3,
            "X-Memo-Contract-Version": "1",
            "Content-Type": "application/json",
        },
    )
    assert r_extra.status_code == 422
    assert r_extra.json()["code"] == "VALIDATION_FAILED"


def test_spaces_projects_tenant_isolation_idempotency_and_reconcile(gw_env):
    client, signer, _ = gw_env
    exec_path = "/api/v1/integrations/gateway/requests"

    def call_exec(
        *,
        operation_id: str,
        resource: dict[str, Any],
        input_data: dict[str, Any],
        request_id: str | None = None,
        memo_did: str = MEMO_DID_A,
        owner_memo_did: str | None = None,
        space_id: str | None = None,
        fingerprint_override: str | None = None,
    ):
        req_id = request_id or str(uuid.uuid4())
        att_id = str(uuid.uuid4())
        raw = _exec_body(
            request_id=req_id,
            attempt_id=att_id,
            operation_id=operation_id,
            resource=resource,
            input_data=input_data,
            fingerprint_override=fingerprint_override,
        )
        tok, _, _ = signer.sign(
            method="POST",
            path=exec_path,
            phase="execute",
            operation_id=operation_id,
            request_id=req_id,
            attempt_id=att_id,
            memo_did=memo_did,
            owner_memo_did=owner_memo_did or memo_did,
            space_id=space_id,
            body=raw,
        )
        return client.post(
            exec_path,
            content=raw,
            headers={
                "Authorization": f"Bearer {tok}",
                "X-Request-ID": req_id,
                "X-Memo-Contract-Version": "1",
                "Content-Type": "application/json",
            },
        ), req_id

    # 1. 新账号 space.list 为空
    r_empty, _ = call_exec(
        operation_id="space.list",
        resource={"owner_memo_did": MEMO_DID_A},
        input_data={},
    )
    assert r_empty.status_code == 200
    assert r_empty.json()["result"] == {"items": [], "next_cursor": None}

    # 2. space.ensure 创建 Codex 空间（201）
    r_create, create_req_id = call_exec(
        operation_id="space.ensure",
        resource={"owner_memo_did": MEMO_DID_A},
        input_data={
            "platform": "codex",
            "display_name": "Codex",
            "client_space_key": "codex-main",
            "description": "工作记忆",
            "agent_did": AGENT_DID_1,
        },
    )
    assert r_create.status_code == 201
    create_data = r_create.json()
    space = create_data["result"]
    assert space["platform"] == "codex"
    assert space["revision"] == 1
    assert len(space["project_ids"]) == 1
    space_id = space["space_id"]
    receipt_id = create_data["receipt"]["receipt_id"]
    assert create_data["receipt"]["usage"][0]["metric"] == "operation_completed_count"
    assert create_data["receipt"]["usage"][0]["quantity"] == "1"

    # 3. 同一 client_space_key 再次 ensure 返回 200 复用空间
    r_ensure2, _ = call_exec(
        operation_id="space.ensure",
        resource={"owner_memo_did": MEMO_DID_A},
        input_data={
            "platform": "codex",
            "display_name": "Codex",
            "client_space_key": "codex-main",
        },
    )
    assert r_ensure2.status_code == 200
    assert r_ensure2.json()["result"]["space_id"] == space_id

    # 4. 同 key 异 platform 返回 409 SPACE_KEY_CONFLICT
    r_conflict_key, _ = call_exec(
        operation_id="space.ensure",
        resource={"owner_memo_did": MEMO_DID_A},
        input_data={
            "platform": "claude",
            "display_name": "Claude",
            "client_space_key": "codex-main",
        },
    )
    assert r_conflict_key.status_code == 409
    assert r_conflict_key.json()["code"] == "SPACE_KEY_CONFLICT"

    # 5. space.update 乐观锁更新 & 冲突校验
    r_upd, _ = call_exec(
        operation_id="space.update",
        resource={"owner_memo_did": MEMO_DID_A, "space_id": space_id},
        space_id=space_id,
        input_data={"revision": 1, "display_name": "Codex 工作记忆"},
    )
    assert r_upd.status_code == 200
    assert r_upd.json()["result"]["revision"] == 2
    assert r_upd.json()["result"]["display_name"] == "Codex 工作记忆"

    r_stale, _ = call_exec(
        operation_id="space.update",
        resource={"owner_memo_did": MEMO_DID_A, "space_id": space_id},
        space_id=space_id,
        input_data={"revision": 1, "display_name": "旧版本覆盖"},
    )
    assert r_stale.status_code == 409
    assert r_stale.json()["code"] == "SPACE_REVISION_CONFLICT"

    # 6. project.create + 同 request_id 幂等重放 + 同 request_id 异指纹 409（T06）
    proj_req_id = str(uuid.uuid4())
    proj_input = {"name": "Gateway 开发", "description": "接口设计资料"}
    r_proj, _ = call_exec(
        operation_id="project.create",
        resource={"owner_memo_did": MEMO_DID_A, "space_id": space_id},
        space_id=space_id,
        input_data=proj_input,
        request_id=proj_req_id,
    )
    assert r_proj.status_code == 201
    proj = r_proj.json()["result"]
    assert proj["name"] == "Gateway 开发"
    assert proj["space_id"] == space_id
    proj_receipt_id = r_proj.json()["receipt"]["receipt_id"]

    # 重放同 request_id + 同指纹 -> 复用原结果和原 receipt_id（不触发重名 409）
    r_proj_replay, _ = call_exec(
        operation_id="project.create",
        resource={"owner_memo_did": MEMO_DID_A, "space_id": space_id},
        space_id=space_id,
        input_data=proj_input,
        request_id=proj_req_id,
    )
    assert r_proj_replay.status_code == 201
    assert r_proj_replay.json()["result"]["project_id"] == proj["project_id"]
    assert r_proj_replay.json()["receipt"]["receipt_id"] == proj_receipt_id

    # 同 request_id + 异指纹 -> 409 IDEMPOTENCY_CONFLICT
    r_proj_diff, _ = call_exec(
        operation_id="project.create",
        resource={"owner_memo_did": MEMO_DID_A, "space_id": space_id},
        space_id=space_id,
        input_data={"name": "另一个项目"},
        request_id=proj_req_id,
    )
    assert r_proj_diff.status_code == 409
    assert r_proj_diff.json()["code"] == "IDEMPOTENCY_CONFLICT"

    # 7. project.list 返回根项目 + 新建项目
    r_plist, _ = call_exec(
        operation_id="project.list",
        resource={"owner_memo_did": MEMO_DID_A, "space_id": space_id},
        space_id=space_id,
        input_data={},
    )
    assert r_plist.status_code == 200
    assert len(r_plist.json()["result"]["items"]) == 2

    # 8. 租户隔离（T02）：MEMO_DID_B 无法列出或修改 MEMO_DID_A 的空间
    r_cross, _ = call_exec(
        operation_id="project.list",
        resource={"owner_memo_did": MEMO_DID_B, "space_id": space_id},
        space_id=space_id,
        input_data={},
        memo_did=MEMO_DID_B,
        owner_memo_did=MEMO_DID_B,
    )
    assert r_cross.status_code == 403
    assert r_cross.json()["code"] == "PERMISSION_DENIED"

    # 9. 对账接口：GET /requests/{id}、GET /receipts/{id}、GET /requests/{id}/result
    req_get_path = f"/api/v1/integrations/gateway/requests/{create_req_id}"
    tok_get, _, _ = signer.sign(
        method="GET",
        path=req_get_path,
        phase="reconcile",
        operation_id="space.ensure",
        request_id=create_req_id,
        actor_type="service",
        memo_did=None,
        owner_memo_did=None,
    )
    r_get_req = client.get(
        req_get_path,
        headers={
            "Authorization": f"Bearer {tok_get}",
            "X-Memo-Contract-Version": "1",
        },
    )
    assert r_get_req.status_code == 200
    assert r_get_req.json()["receipt_id"] == receipt_id
    assert r_get_req.json()["result_available"] is True

    rec_path = f"/api/v1/integrations/gateway/receipts/{receipt_id}?revision=1"
    tok_rec, _, _ = signer.sign(
        method="GET",
        path=rec_path,
        phase="reconcile",
        operation_id="space.ensure",
        request_id=create_req_id,
        actor_type="service",
        memo_did=None,
        owner_memo_did=None,
    )
    r_rec = client.get(
        rec_path,
        headers={
            "Authorization": f"Bearer {tok_rec}",
            "X-Memo-Contract-Version": "1",
        },
    )
    assert r_rec.status_code == 200
    assert r_rec.json()["receipt_id"] == receipt_id
    assert r_rec.json()["revision"] == 1

    res_path = f"/api/v1/integrations/gateway/requests/{create_req_id}/result"
    tok_res, _, _ = signer.sign(
        method="GET",
        path=res_path,
        phase="deliver",
        operation_id="space.ensure",
        request_id=create_req_id,
        memo_did=MEMO_DID_A,
        owner_memo_did=MEMO_DID_A,
    )
    r_res = client.get(
        res_path,
        headers={
            "Authorization": f"Bearer {tok_res}",
            "X-Memo-Contract-Version": "1",
        },
    )
    assert r_res.status_code == 200
    assert r_res.headers["X-Request-ID"] == create_req_id
    assert r_res.headers["X-Vault-Receipt"] == receipt_id
    assert r_res.headers["X-Content-SHA256"] == sha256_hex(r_res.content)
    assert r_res.json()["space_id"] == space_id

    # 越权取 /result 被拒绝
    tok_res_b, _, _ = signer.sign(
        method="GET",
        path=res_path,
        phase="deliver",
        operation_id="space.ensure",
        request_id=create_req_id,
        memo_did=MEMO_DID_B,
        owner_memo_did=MEMO_DID_B,
    )
    r_res_b = client.get(
        res_path,
        headers={
            "Authorization": f"Bearer {tok_res_b}",
            "X-Memo-Contract-Version": "1",
        },
    )
    assert r_res_b.status_code == 403
    assert r_res_b.json()["code"] == "DELIVERY_NOT_AUTHORIZED"


def test_account_id_without_memo_did_upgrades_seamlessly(gw_env):
    """对齐原型：未创建 MEMO DID 前允许按 account_id 建空间，后续补建 MEMO DID 无损升级归属。"""
    client, signer, _ = gw_env
    acc_id = "acc-proto-001"
    synthetic_did = f"did:memo:account:{acc_id}"
    req_path = "/api/v1/integrations/gateway/requests"

    # 1. 无 MEMO DID：按 account_id 创建空间
    req1_id = str(uuid.uuid4())
    att1_id = str(uuid.uuid4())
    body1 = _exec_body(
        request_id=req1_id,
        attempt_id=att1_id,
        operation_id="space.ensure",
        resource={"owner_memo_did": synthetic_did, "account_id": acc_id},
        input_data={
            "client_space_key": "proto-agent-space",
            "platform": "codex",
            "display_name": "Prototype Agent Space",
        },
    )
    tok1, _, _ = signer.sign(
        method="POST",
        path=req_path,
        phase="execute",
        operation_id="space.ensure",
        request_id=req1_id,
        attempt_id=att1_id,
        memo_did=synthetic_did,
        owner_memo_did=synthetic_did,
        body=body1,
        account_id=acc_id,
    )
    r1 = client.post(
        req_path,
        content=body1,
        headers={
            "Authorization": f"Bearer {tok1}",
            "X-Request-ID": req1_id,
            "X-Memo-Contract-Version": "1",
            "Content-Type": "application/json",
        },
    )
    assert r1.status_code == 201
    space_id = r1.json()["result"]["space_id"]
    assert r1.json()["result"]["owner_memo_did"] == synthetic_did

    # 2. 用户后续在链上创建真实 MEMO DID，带真实 memo_did + 同 account_id 查询空间
    req2_id = str(uuid.uuid4())
    att2_id = str(uuid.uuid4())
    body2 = _exec_body(
        request_id=req2_id,
        attempt_id=att2_id,
        operation_id="space.list",
        resource={"owner_memo_did": MEMO_DID_A, "account_id": acc_id},
        input_data={},
    )
    tok2, _, _ = signer.sign(
        method="POST",
        path=req_path,
        phase="execute",
        operation_id="space.list",
        request_id=req2_id,
        attempt_id=att2_id,
        memo_did=MEMO_DID_A,
        owner_memo_did=MEMO_DID_A,
        body=body2,
        account_id=acc_id,
    )
    r2 = client.post(
        req_path,
        content=body2,
        headers={
            "Authorization": f"Bearer {tok2}",
            "X-Request-ID": req2_id,
            "X-Memo-Contract-Version": "1",
            "Content-Type": "application/json",
        },
    )
    assert r2.status_code == 200
    items = r2.json()["result"]["items"]
    assert len(items) == 1
    assert items[0]["space_id"] == space_id
    assert items[0]["owner_memo_did"] == MEMO_DID_A
