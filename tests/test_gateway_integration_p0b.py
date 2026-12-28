"""Vault Gateway P0-B 全链路集成测试（通过 HTTP /api/v1/integrations/gateway/*）。"""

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
from everos.entrypoints.memo_vault.gateway_integration.ops_artifacts import (
    record_artifact_version,
)
from everos.entrypoints.memo_vault.gateway_integration.router import (
    install_gateway_integration,
)
from everos.entrypoints.memo_vault.storage import VaultStore
from everos.entrypoints.memo_vault.tenancy import manager as tenant_manager

MEMO_DID_A = "did:memo:bsc:97:1111111111111111111111111111111111111111:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
AGENT_DID_1 = "did:memo:agent:bsc:97:2222222222222222222222222222222222222222:bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
DATA_DID_1 = "did:memo:data:bsc:97:3333333333333333333333333333333333333333:dddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddd"


class _Signer:
    def __init__(self) -> None:
        self.key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        self.kid = "gw-p0b-key"
        jwk = json.loads(RSAAlgorithm.to_jwk(self.key.public_key()))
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
        space_id: str | None = None,
        grant_id: str | None = None,
        body: bytes = b"",
    ) -> str:
        now = int(time.time())
        claims = {
            "iss": "https://gateway.test",
            "aud": "vault-private",
            "iat": now,
            "exp": now + 180,
            "jti": str(uuid.uuid4()),
            "environment": "did-testnet",
            "chain_id": 97,
            "actor_type": actor_type,
            "memo_did": memo_did,
            "agent_did": agent_did,
            "agent_relation_revision": "1" if agent_did else None,
            "app_id": None,
            "request_id": request_id,
            "attempt_id": attempt_id,
            "operation_id": operation_id,
            "phase": phase,
            "owner_memo_did": owner_memo_did,
            "space_id": space_id,
            "project_ids": [],
            "grant_id": grant_id,
            "grant_revision": None,
            "billing_authorization_id": None,
            "method": method.upper(),
            "path": path,
            "body_sha256": sha256_hex(body) if body else None,
        }
        return jwt.encode(
            claims, self.key, algorithm="RS256", headers={"kid": self.kid}
        )


def test_p0b_end_to_end_http_dispatch_capture_artifacts_and_capabilities(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setenv("MEMO_VAULT_DATA_DIR", str(tmp_path / "vault-p0b"))
    signer = _Signer()
    config = GatewayIntegrationConfig(
        enabled=True,
        environment="did-testnet",
        chain_id=97,
        service_version="0.2.0-p0b",
        catalog_revision=2,
        jwks_static_json=signer.jwks_json,
        issuer="https://gateway.test",
        audience="vault-private",
    )

    with TestClient(vault_app) as client:
        store = VaultStore(tmp_path / "vault-p0b")
        store.initialize()
        vault_app.state.vault_store = store
        install_gateway_integration(vault_app, config=config)

        def call_exec(
            *,
            operation_id: str,
            resource: dict[str, Any],
            input_data: dict[str, Any],
            actor_type: str = "memo",
            memo_did: str | None = MEMO_DID_A,
            owner_memo_did: str | None = MEMO_DID_A,
            space_id: str | None = None,
        ):
            req_id = str(uuid.uuid4())
            att_id = str(uuid.uuid4())
            body = json.dumps(
                {
                    "contract_version": "1",
                    "request_id": req_id,
                    "attempt_id": att_id,
                    "parent_request_id": None,
                    "operation_id": operation_id,
                    "request_fingerprint": canonical_sha256(
                        {"op": operation_id, "r": resource, "i": input_data}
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
            path = "/api/v1/integrations/gateway/requests"
            tok = signer.sign(
                method="POST",
                path=path,
                phase="execute",
                operation_id=operation_id,
                request_id=req_id,
                attempt_id=att_id,
                actor_type=actor_type,
                memo_did=memo_did,
                owner_memo_did=owner_memo_did,
                space_id=space_id,
                body=body,
            )
            return client.post(
                path,
                content=body,
                headers={
                    "Authorization": f"Bearer {tok}",
                    "X-Request-ID": req_id,
                    "X-Memo-Contract-Version": "1",
                    "Content-Type": "application/json",
                },
            ), req_id

        # 1. /capabilities 声明全部 49 个操作（含 P0-A + P0-B + P0-C + P1 settlement）
        cap_path = "/api/v1/integrations/gateway/capabilities"
        cap_tok = signer.sign(
            method="GET",
            path=cap_path,
            phase="reconcile",
            operation_id="system.capabilities",
            request_id=str(uuid.uuid4()),
            attempt_id=str(uuid.uuid4()),
            actor_type="service",
            memo_did=None,
            owner_memo_did=None,
        )
        r_cap = client.get(cap_path, headers={"Authorization": f"Bearer {cap_tok}"})
        assert r_cap.status_code == 200
        op_ids = {o["operation_id"] for o in r_cap.json()["operations"]}
        assert len(op_ids) == 49
        assert {
            "capture.web",
            "artifact.link_data_did",
            "pack.deliver",
            "memory.search",
            "settlement.record",
        } <= op_ids

        # 2. 创建空间
        r_sp, _ = call_exec(
            operation_id="space.ensure",
            resource={"owner_memo_did": MEMO_DID_A},
            input_data={
                "platform": "claude",
                "display_name": "Claude",
                "client_space_key": "claude-main",
                "agent_did": AGENT_DID_1,
            },
        )
        assert r_sp.status_code == 201
        space = r_sp.json()["result"]
        space_id = space["space_id"]
        pid = space["project_ids"][0]

        # 3. 插件网页采集 capture.web + capture.list + capture.status
        r_cap_web, _ = call_exec(
            operation_id="capture.web",
            resource={
                "owner_memo_did": MEMO_DID_A,
                "space_id": space_id,
                "project_id": pid,
            },
            space_id=space_id,
            input_data={
                "payload": {
                    "schema_version": "memo-plugins.capture/1",
                    "request_id": "cap_web_e2e_001",
                    "record_type": "web_page",
                    "captured_at": "2026-12-28T03:00:00Z",
                    "client": {"name": "memo-plugins", "version": "2.0.14"},
                    "source": {
                        "kind": "web",
                        "url": "https://example.com/e2e",
                        "domain": "example.com",
                        "title": "E2E Web",
                    },
                    "capture": {
                        "mode": "page",
                        "scope": "full",
                        "status": "complete",
                        "truncated": False,
                        "total_units": 1,
                        "selected_units": 1,
                    },
                    "blocks": [
                        {
                            "id": "b1",
                            "order": 1,
                            "type": "paragraph",
                            "text": "Hello E2E",
                        }
                    ],
                }
            },
        )
        assert r_cap_web.status_code == 201
        assert r_cap_web.json()["result"]["capture_request_id"] == "cap_web_e2e_001"
        metrics = {m["metric"] for m in r_cap_web.json()["receipt"]["usage"]}
        assert {"accepted_record_count", "ingested_bytes"} <= metrics

        r_cap_list, _ = call_exec(
            operation_id="capture.list",
            resource={"owner_memo_did": MEMO_DID_A, "space_id": space_id},
            space_id=space_id,
            input_data={},
        )
        assert r_cap_list.status_code == 200
        assert len(r_cap_list.json()["result"]["items"]) == 1

        # 4. 产物版本入库 -> artifact.download -> GET /result 二进制核验 -> artifact.link_data_did 回写（T10）
        gw_store = vault_app.state.gateway_integration_store
        link = gw_store.get_memo_did_link("did-testnet", MEMO_DID_A)
        t_store = (
            tenant_manager(vault_app).for_space(link["namespace"]).state.vault_store
        )
        raw_doc = b"# Immutable Artifact v1\nHello Data DID!"
        art = record_artifact_version(
            t_store,
            artifact_id="art_e2e_01",
            version_id="ver_e2e_01",
            space_id=space_id,
            project_id=pid,
            kind="document",
            name="spec.md",
            media_type="text/markdown",
            raw_bytes=raw_doc,
        )
        r_dl, dl_req_id = call_exec(
            operation_id="artifact.download",
            resource={
                "owner_memo_did": MEMO_DID_A,
                "space_id": space_id,
                "artifact_id": art["artifact_id"],
                "version_id": art["version_id"],
            },
            space_id=space_id,
            input_data={},
        )
        assert r_dl.status_code == 200

        res_path = f"/api/v1/integrations/gateway/requests/{dl_req_id}/result"
        res_tok = signer.sign(
            method="GET",
            path=res_path,
            phase="deliver",
            operation_id="artifact.download",
            request_id=dl_req_id,
            attempt_id=str(uuid.uuid4()),
            space_id=space_id,
        )
        r_bin = client.get(
            res_path,
            headers={
                "Authorization": f"Bearer {res_tok}",
                "X-Memo-Contract-Version": "1",
            },
        )
        assert r_bin.status_code == 200
        assert r_bin.content == raw_doc
        assert r_bin.headers["X-Content-SHA256"] == sha256_hex(raw_doc)
        assert "spec.md" in r_bin.headers["Content-Disposition"]

        r_link, _ = call_exec(
            operation_id="artifact.link_data_did",
            resource={
                "owner_memo_did": MEMO_DID_A,
                "space_id": space_id,
                "project_id": pid,
                "artifact_id": art["artifact_id"],
                "version_id": art["version_id"],
            },
            space_id=space_id,
            actor_type="service",
            memo_did=None,
            owner_memo_did=MEMO_DID_A,
            input_data={
                "registration_request_id": str(uuid.uuid4()),
                "data_did": DATA_DID_1,
                "data_did_version": 1,
                "chain_id": 97,
                "registry_address": "0x" + "1" * 40,
                "transaction_hash": "0x" + "2" * 64,
                "finalized_block": "999999",
                "content_sha256": sha256_hex(raw_doc),
                "digest": "0x" + "3" * 64,
                "byte_length": str(len(raw_doc)),
                "verified_at": "2026-12-28T03:10:00Z",
            },
        )
        assert r_link.status_code == 200
        assert r_link.json()["result"]["registration_status"] == "registered"
        assert r_link.json()["result"]["data_did"] == DATA_DID_1
