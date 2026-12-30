"""Vault Gateway P0-C 全链路集成测试（全量能力目录、文件导入/任务控制、Agent Chat 与 SSE 断流续传）。"""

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

EXPECTED_ALL_49_OPERATIONS = {
    # 空间与项目（5）
    "space.list",
    "space.ensure",
    "space.update",
    "project.list",
    "project.create",
    # 本人记忆管理（5）
    "memory.list",
    "memory.detail",
    "memory.update",
    "memory.delete",
    "memory.withdraw",
    # 候选审核（3）
    "candidate.list",
    "candidate.confirm",
    "candidate.reject",
    # 原始资料与 Data DID（4）
    "artifact.list",
    "artifact.describe",
    "artifact.download",
    "artifact.link_data_did",
    # MEMO Plugins 采集（5）
    "capture.web",
    "capture.conversation",
    "capture.list",
    "capture.status",
    "capture.extract",
    # 文件导入与任务控制（5）
    "import.preview",
    "import.create",
    "job.status",
    "job.retry",
    "job.cancel",
    # Agent Chat（8）
    "chat.list",
    "chat.create",
    "chat.detail",
    "chat.update",
    "chat.delete",
    "chat.attachment",
    "chat.message",
    "chat.cancel",
    # 能力与授权（5）
    "capability.list",
    "grant.list",
    "grant.create",
    "grant.revoke",
    "grant.audit",
    # 记忆包与外部委托读取 / MCP（8）
    "pack.preview",
    "pack.draft",
    "pack.info",
    "pack.deliver",
    "memory.search",
    "memory.get",
    "evidence.get",
    "context.build",
    # P1 结算回写（1）
    "settlement.record",
    # 历史账号显式确认关联与安全发现（5）
    "account.link.discover",
    "account.link.preview",
    "account.link.confirm",
    "account.link.unlink",
    "account.link.status",
}


class _Signer:
    def __init__(self) -> None:
        self.key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        self.kid = "gw-p0c-key"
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
        space_id: str | None = None,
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
            "agent_did": None,
            "agent_relation_revision": None,
            "app_id": None,
            "request_id": request_id,
            "attempt_id": attempt_id,
            "operation_id": operation_id,
            "phase": phase,
            "owner_memo_did": owner_memo_did,
            "space_id": space_id,
            "project_ids": [],
            "grant_id": None,
            "grant_revision": None,
            "billing_authorization_id": None,
            "method": method.upper(),
            "path": path,
            "body_sha256": sha256_hex(body) if body else None,
        }
        return jwt.encode(
            claims, self.key, algorithm="RS256", headers={"kid": self.kid}
        )


class _MockGatewayServiceClient:
    """模拟 Gateway 传输下载与模型推理子调用客户端。"""

    def __init__(self, transfers: dict[str, tuple[bytes, str]]) -> None:
        self.transfers = transfers
        self.subcalls: list[dict[str, Any]] = []

    async def download_transfer(
        self, transfer_id: str, request_id: str
    ) -> tuple[bytes, str, str]:
        raw, media_type = self.transfers[transfer_id]
        return raw, media_type, sha256_hex(raw)

    async def invoke_subcall(
        self, payload: dict[str, Any], *, idempotency_key: str
    ) -> dict[str, Any]:
        self.subcalls.append({"payload": payload, "idempotency_key": idempotency_key})
        return {
            "request_id": f"child_{uuid.uuid4().hex[:12]}",
            "execution_status": "succeeded",
            "result": {"text": "这是来自 Gateway 模型子调用的完整流式回复"},
        }


def _parse_sse_frames(raw_text: str) -> list[dict[str, Any]]:
    frames: list[dict[str, Any]] = []
    for block in raw_text.strip().split("\n\n"):
        if not block.strip():
            continue
        frame: dict[str, Any] = {}
        for line in block.splitlines():
            if line.startswith("id: "):
                frame["id"] = line[4:].strip()
            elif line.startswith("event: "):
                frame["event"] = line[7:].strip()
            elif line.startswith("data: "):
                frame["data"] = json.loads(line[6:].strip())
        frames.append(frame)
    return frames


def test_p0c_full_49_capabilities_imports_jobs_chat_and_sse_resume(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setenv("MEMO_VAULT_DATA_DIR", str(tmp_path / "vault-p0c"))
    signer = _Signer()
    config = GatewayIntegrationConfig(
        enabled=True,
        environment="did-testnet",
        chain_id=97,
        service_version="0.2.0-p0c",
        catalog_revision=3,
        jwks_static_json=signer.jwks_json,
        issuer="https://gateway.test",
        audience="vault-private",
    )

    sample_json = json.dumps(
        {"messages": [{"role": "user", "content": "Hello Vault Import"}]},
        ensure_ascii=False,
    ).encode("utf-8")
    sample_note = b"# Attachment Title\nSome markdown content for chat."
    mock_gw_client = _MockGatewayServiceClient(
        transfers={
            "tr_import_001": (sample_json, "application/json"),
            "tr_attach_001": (sample_note, "text/markdown"),
        }
    )

    with TestClient(vault_app) as client:
        store = VaultStore(tmp_path / "vault-p0c")
        store.initialize()
        vault_app.state.vault_store = store
        vault_app.state.gateway_service_client = mock_gw_client
        install_gateway_integration(vault_app, config=config)

        def call_exec(
            *,
            operation_id: str,
            resource: dict[str, Any],
            input_data: dict[str, Any],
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

        # 1. /capabilities 精准覆盖全部 53 个契约 operation_id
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
        assert op_ids == EXPECTED_ALL_49_OPERATIONS
        assert len(op_ids) == 54

        # 2. 创建空间
        r_sp, _ = call_exec(
            operation_id="space.ensure",
            resource={"owner_memo_did": MEMO_DID_A},
            input_data={
                "client_space_key": "p0c-e2e-space",
                "platform": "web",
                "display_name": "P0-C Full Space",
            },
        )
        assert r_sp.status_code == 201
        space_id = r_sp.json()["result"]["space_id"]
        root_project_id = r_sp.json()["result"]["project_ids"][0]

        # 3. import.preview -> import.create (202) -> job.status -> job.cancel -> job.retry
        r_prev, _ = call_exec(
            operation_id="import.preview",
            resource={
                "space_id": space_id,
                "project_id": root_project_id,
                "transfer_id": "tr_import_001",
            },
            input_data={
                "source": {"kind": "transfer", "transfer_id": "tr_import_001"},
                "filename": "conv.json",
            },
            space_id=space_id,
        )
        assert r_prev.status_code == 200
        preview_id = r_prev.json()["result"]["preview_id"]
        assert r_prev.json()["result"]["importable"] is True

        r_imp, _ = call_exec(
            operation_id="import.create",
            resource={
                "space_id": space_id,
                "project_id": root_project_id,
                "transfer_id": "tr_import_001",
            },
            input_data={
                "source": {"kind": "transfer", "transfer_id": "tr_import_001"},
                "preview_id": preview_id,
                "extract": False,
            },
            space_id=space_id,
        )
        assert r_imp.status_code == 202
        assert r_imp.json()["execution_status"] == "accepted"
        job_id = r_imp.json()["job_id"]
        assert job_id and job_id == r_imp.json()["result"]["job_id"]

        r_js, _ = call_exec(
            operation_id="job.status",
            resource={"space_id": space_id, "job_id": job_id},
            input_data={},
            space_id=space_id,
        )
        assert r_js.status_code == 200
        assert r_js.json()["result"]["status"] == "accepted"

        r_jc, _ = call_exec(
            operation_id="job.cancel",
            resource={"space_id": space_id, "job_id": job_id},
            input_data={"reason": "user requested"},
            space_id=space_id,
        )
        assert r_jc.status_code == 200
        assert r_jc.json()["result"]["status"] == "cancelled"

        r_jr, _ = call_exec(
            operation_id="job.retry",
            resource={"space_id": space_id, "job_id": job_id},
            input_data={"reason": "retry after cancel"},
            space_id=space_id,
        )
        assert r_jr.status_code == 202
        assert r_jr.json()["result"]["status"] == "accepted"

        # 4. chat.create -> chat.attachment -> chat.message (202 + 子调用) -> chat.detail -> chat.update
        r_cc, _ = call_exec(
            operation_id="chat.create",
            resource={"space_id": space_id, "project_id": root_project_id},
            input_data={"title": "Gateway SSE 会话"},
            space_id=space_id,
        )
        assert r_cc.status_code == 201
        session_id = r_cc.json()["result"]["session_id"]

        r_att, _ = call_exec(
            operation_id="chat.attachment",
            resource={
                "space_id": space_id,
                "project_id": root_project_id,
                "session_id": session_id,
                "transfer_id": "tr_attach_001",
            },
            input_data={},
            space_id=space_id,
        )
        assert r_att.status_code == 201
        attachment_id = r_att.json()["result"]["attachment_id"]

        r_msg, msg_req_id = call_exec(
            operation_id="chat.message",
            resource={"space_id": space_id, "session_id": session_id},
            input_data={
                "content": "请总结附件内容",
                "model_id": "deepseek-chat",
                "attachment_ids": [attachment_id],
                "stream": True,
            },
            space_id=space_id,
        )
        assert r_msg.status_code == 202
        msg_res = r_msg.json()["result"]
        assert msg_res["status"] == "succeeded"
        assert len(msg_res["child_request_ids"]) == 1
        assert len(mock_gw_client.subcalls) == 1
        assert mock_gw_client.subcalls[0]["payload"]["parent_request_id"] == msg_req_id

        # 5. GET /requests/{request_id}/stream 完整拉取 SSE 帧 + Last-Event-ID 断流续传
        stream_path = f"/api/v1/integrations/gateway/requests/{msg_req_id}/stream"
        tok_stream_1 = signer.sign(
            method="GET",
            path=stream_path,
            phase="deliver",
            operation_id="chat.message",
            request_id=msg_req_id,
            attempt_id=str(uuid.uuid4()),
            space_id=space_id,
        )
        r_sse_full = client.get(
            stream_path,
            headers={
                "Authorization": f"Bearer {tok_stream_1}",
                "X-Memo-Contract-Version": "1",
            },
        )
        assert r_sse_full.status_code == 200
        assert r_sse_full.headers["content-type"].startswith("text/event-stream")
        full_frames = _parse_sse_frames(r_sse_full.text)
        assert [f["event"] for f in full_frames] == ["status", "delta", "end"]
        assert [f["id"] for f in full_frames] == ["1", "2", "3"]
        assert (
            full_frames[1]["data"]["data"]["text_delta"]
            == "这是来自 Gateway 模型子调用的完整流式回复"
        )

        # 使用 Last-Event-ID: 1 续传，只收到第 2、3 帧
        tok_stream_2 = signer.sign(
            method="GET",
            path=stream_path,
            phase="deliver",
            operation_id="chat.message",
            request_id=msg_req_id,
            attempt_id=str(uuid.uuid4()),
            space_id=space_id,
        )
        r_sse_resume = client.get(
            stream_path,
            headers={
                "Authorization": f"Bearer {tok_stream_2}",
                "X-Memo-Contract-Version": "1",
                "Last-Event-ID": "1",
            },
        )
        assert r_sse_resume.status_code == 200
        resumed_frames = _parse_sse_frames(r_sse_resume.text)
        assert [f["id"] for f in resumed_frames] == ["2", "3"]
        assert [f["event"] for f in resumed_frames] == ["delta", "end"]

        # 6. chat.detail / chat.update / chat.list / chat.delete
        r_cd, _ = call_exec(
            operation_id="chat.detail",
            resource={"space_id": space_id, "session_id": session_id},
            input_data={},
            space_id=space_id,
        )
        assert r_cd.status_code == 200
        assert len(r_cd.json()["result"]["messages"]["items"]) == 2

        r_cu, _ = call_exec(
            operation_id="chat.update",
            resource={"space_id": space_id, "session_id": session_id},
            input_data={"revision": 1, "title": "重命名后的会话"},
            space_id=space_id,
        )
        assert r_cu.status_code == 200
        assert r_cu.json()["result"]["revision"] == 2

        r_cl, _ = call_exec(
            operation_id="chat.list",
            resource={"space_id": space_id},
            input_data={"q": "重命名"},
            space_id=space_id,
        )
        assert r_cl.status_code == 200
        assert len(r_cl.json()["result"]["items"]) == 1

        r_del, _ = call_exec(
            operation_id="chat.delete",
            resource={"space_id": space_id, "session_id": session_id},
            input_data={"revision": 2},
            space_id=space_id,
        )
        assert r_del.status_code == 200
        assert r_del.json()["result"]["deleted"] is True

        # 清理注入状态，避免污染同进程其他测试
        vault_app.state.gateway_service_client = None
