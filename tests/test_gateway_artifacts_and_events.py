"""Vault Gateway 私有适配层 P0-B：产物版本/Data DID 与事件回调测试。"""

from __future__ import annotations

import json
import uuid
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from everos.entrypoints.memo_vault.gateway_integration.canonical import sha256_hex
from everos.entrypoints.memo_vault.gateway_integration.config import (
    GatewayIntegrationConfig,
)
from everos.entrypoints.memo_vault.gateway_integration.gateway_client import (
    GatewayEventOutboxWorker,
    GatewayServiceClient,
    GatewayServiceError,
    create_private_key_jwt_assertion,
    sign_vault_event_jws,
)
from everos.entrypoints.memo_vault.gateway_integration.ops_artifacts import (
    ensure_artifact_schema,
    op_artifact_describe,
    op_artifact_download,
    op_artifact_link_data_did,
    op_artifact_list,
    record_artifact_version,
)
from everos.entrypoints.memo_vault.gateway_integration.schemas import (
    GatewayContractError,
)
from everos.entrypoints.memo_vault.gateway_integration.store import (
    GatewayIntegrationStore,
)
from everos.entrypoints.memo_vault.storage import VaultStore

MEMO_DID = (
    "did:memo:bsc:97:"
    "1111111111111111111111111111111111111111:"
    "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
)
DATA_DID = (
    "did:memo:data:bsc:97:"
    "3333333333333333333333333333333333333333:"
    "dddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddd"
)
OTHER_DATA_DID = (
    "did:memo:data:bsc:97:"
    "4444444444444444444444444444444444444444:"
    "eeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee"
)


def _new_request_ids() -> tuple[str, str]:
    return str(uuid.uuid4()), str(uuid.uuid4())


def _space(
    space_id: str = "vs_test_01",
    projects: tuple[str, ...] = ("p_001", "p_002"),
):
    return {
        "space_id": space_id,
        "owner_memo_did": MEMO_DID,
        "project_ids": list(projects),
        "status": "active",
    }


@pytest.fixture()
def tenant_store(tmp_path: Path) -> VaultStore:
    store = VaultStore(tmp_path / "vault-data")
    store.initialize()
    ensure_artifact_schema(store)
    return store


def _link_input(
    *,
    content_sha256: str,
    byte_length: str,
    registration_request_id: str | None = None,
    data_did: str = DATA_DID,
    data_did_version: int = 1,
    transaction_hash: str = "0x" + "ab" * 32,
) -> dict[str, Any]:
    return {
        "registration_request_id": registration_request_id or str(uuid.uuid4()),
        "data_did": data_did,
        "data_did_version": data_did_version,
        "chain_id": 97,
        "registry_address": "0x" + "11" * 20,
        "transaction_hash": transaction_hash,
        "finalized_block": "123456",
        "content_sha256": content_sha256,
        "digest": "0x" + "cd" * 32,
        "byte_length": byte_length,
        "verified_at": "2026-12-22T09:15:04Z",
    }


def _record_sample(
    store: VaultStore,
    *,
    artifact_id: str = "art_001",
    version_id: str = "ver_001",
    kind: str = "web_page",
    project_id: str = "p_001",
    raw_bytes: bytes = b'{"title":"hello"}',
    space_id: str = "vs_test_01",
    name: str = "page.html",
    media_type: str = "text/html",
) -> dict[str, Any]:
    return record_artifact_version(
        store,
        artifact_id=artifact_id,
        version_id=version_id,
        space_id=space_id,
        project_id=project_id,
        kind=kind,
        name=name,
        media_type=media_type,
        raw_bytes=raw_bytes,
        source_kind="plugin_capture",
        source_ref_id="capture_0001",
    )


# --- 产物版本入库、列表、详情、下载与篡改检测 ---


def test_record_artifact_version_persists_immutable_bytes(tenant_store: VaultStore):
    raw = b"hello artifact bytes"
    version = _record_sample(
        tenant_store,
        artifact_id="art_bytes",
        version_id="ver_001",
        raw_bytes=raw,
    )
    assert version["artifact_id"] == "art_bytes"
    assert version["version_id"] == "ver_001"
    assert version["content_sha256"] == sha256_hex(raw)
    assert version["byte_length"] == str(len(raw))
    assert version["registration_status"] == "unregistered"
    assert version["data_did"] is None
    assert version["data_did_version"] is None

    blob_path = (
        Path(tenant_store.data_dir) / "gateway_artifacts" / "art_bytes" / "ver_001.bin"
    )
    assert blob_path.read_bytes() == raw

    # 同内容重复登记幂等；不同内容冲突
    again = _record_sample(
        tenant_store,
        artifact_id="art_bytes",
        version_id="ver_001",
        raw_bytes=raw,
    )
    assert again == version
    with pytest.raises(GatewayContractError) as exc_info:
        _record_sample(
            tenant_store,
            artifact_id="art_bytes",
            version_id="ver_001",
            raw_bytes=b"tampered different bytes",
        )
    assert exc_info.value.status_code == 409
    assert exc_info.value.code == "ARTIFACT_VERSION_CONFLICT"


def test_artifact_list_filters_pagination_and_current_version(tenant_store: VaultStore):
    _record_sample(
        tenant_store,
        artifact_id="art_a",
        version_id="v1",
        kind="web_page",
        raw_bytes=b"a-v1",
    )
    _record_sample(
        tenant_store,
        artifact_id="art_a",
        version_id="v2",
        kind="web_page",
        raw_bytes=b"a-v2",
    )
    _record_sample(
        tenant_store,
        artifact_id="art_b",
        version_id="v1",
        kind="document",
        project_id="p_002",
        raw_bytes=b"b-v1",
        name="doc.pdf",
        media_type="application/pdf",
    )
    _record_sample(
        tenant_store,
        artifact_id="art_c",
        version_id="v1",
        kind="document",
        project_id="p_002",
        raw_bytes=b"c-v1",
        name="doc2.pdf",
        media_type="application/pdf",
    )

    request_id, attempt_id = _new_request_ids()
    status, page, meters = op_artifact_list(
        tenant_store,
        space=_space(),
        request_id=request_id,
        attempt_id=attempt_id,
        raw_input={},
    )
    assert status == 200
    assert len(page["items"]) == 3
    assert page["next_cursor"] is None
    summaries = {item["artifact_id"]: item for item in page["items"]}
    assert summaries["art_a"]["version_count"] == 2
    assert summaries["art_a"]["current_version"]["version_id"] == "v2"
    assert summaries["art_a"]["current_version"]["content_sha256"] == sha256_hex(
        b"a-v2"
    )
    assert len(meters) == 1
    assert meters[0]["metric"] == "operation_completed_count"
    assert meters[0]["quantity"] == "1"
    assert meters[0]["unit"] == "call"
    assert meters[0]["attempt_id"] == attempt_id
    assert meters[0]["meter_event_id"]

    # kind 筛选 + 项目筛选
    status, page, _ = op_artifact_list(
        tenant_store,
        space=_space(),
        request_id=_new_request_ids()[0],
        attempt_id=_new_request_ids()[1],
        raw_input={"kind": "document"},
        project_id="p_002",
    )
    assert status == 200
    assert {i["artifact_id"] for i in page["items"]} == {"art_b", "art_c"}

    # 分页 limit=1 返回 next_cursor，再翻页取到其余项且不重复
    request_id, attempt_id = _new_request_ids()
    status, first_page, _ = op_artifact_list(
        tenant_store,
        space=_space(),
        request_id=request_id,
        attempt_id=attempt_id,
        raw_input={"limit": 1},
    )
    assert status == 200
    assert len(first_page["items"]) == 1
    assert first_page["next_cursor"] is not None
    status, second_page, _ = op_artifact_list(
        tenant_store,
        space=_space(),
        request_id=request_id,
        attempt_id=attempt_id,
        raw_input={"limit": 1, "cursor": first_page["next_cursor"]},
    )
    assert status == 200
    assert len(second_page["items"]) == 1
    seen_ids = {first_page["items"][0]["artifact_id"]}
    assert second_page["items"][0]["artifact_id"] not in seen_ids

    # 游标与筛选绑定：更换筛选条件后旧游标失效
    with pytest.raises(GatewayContractError) as exc_info:
        op_artifact_list(
            tenant_store,
            space=_space(),
            request_id=request_id,
            attempt_id=attempt_id,
            raw_input={
                "limit": 1,
                "kind": "document",
                "cursor": first_page["next_cursor"],
            },
        )
    assert exc_info.value.status_code == 409
    assert exc_info.value.code == "CURSOR_INVALID"

    # 非法 limit 严格校验
    with pytest.raises(GatewayContractError) as exc_info:
        op_artifact_list(
            tenant_store,
            space=_space(),
            request_id=request_id,
            attempt_id=attempt_id,
            raw_input={"limit": 101},
        )
    assert exc_info.value.status_code == 422

    # 越权项目
    with pytest.raises(GatewayContractError) as exc_info:
        op_artifact_list(
            tenant_store,
            space=_space(projects=("p_001",)),
            request_id=request_id,
            attempt_id=attempt_id,
            raw_input={},
            project_id="p_002",
        )
    assert exc_info.value.status_code == 403
    assert exc_info.value.code == "PROJECT_SCOPE_DENIED"

    # allowed_project_ids 限定列表结果
    status, scoped_page, _ = op_artifact_list(
        tenant_store,
        space=_space(),
        request_id=_new_request_ids()[0],
        attempt_id=_new_request_ids()[1],
        raw_input={},
        allowed_project_ids={"p_002"},
    )
    assert status == 200
    assert {i["artifact_id"] for i in scoped_page["items"]} == {"art_b", "art_c"}


def test_artifact_describe_returns_version_and_enforces_permissions(
    tenant_store: VaultStore,
):
    version = _record_sample(tenant_store, artifact_id="art_d", version_id="ver_d1")
    request_id, attempt_id = _new_request_ids()
    status, described, meters = op_artifact_describe(
        tenant_store,
        space=_space(),
        request_id=request_id,
        attempt_id=attempt_id,
        artifact_id="art_d",
        version_id="ver_d1",
    )
    assert status == 200
    assert described == version
    assert len(meters) == 1
    assert meters[0]["metric"] == "operation_completed_count"

    with pytest.raises(GatewayContractError) as exc_info:
        op_artifact_describe(
            tenant_store,
            space=_space(),
            request_id=request_id,
            attempt_id=attempt_id,
            artifact_id="art_missing",
            version_id="ver_d1",
        )
    assert exc_info.value.status_code == 404
    assert exc_info.value.code == "ARTIFACT_NOT_FOUND"

    with pytest.raises(GatewayContractError) as exc_info:
        op_artifact_describe(
            tenant_store,
            space=_space(),
            request_id=request_id,
            attempt_id=attempt_id,
            artifact_id="art_d",
            version_id="ver_missing",
        )
    assert exc_info.value.status_code == 404
    assert exc_info.value.code == "ARTIFACT_VERSION_NOT_FOUND"

    with pytest.raises(GatewayContractError) as exc_info:
        op_artifact_describe(
            tenant_store,
            space=_space(space_id="vs_other"),
            request_id=request_id,
            attempt_id=attempt_id,
            artifact_id="art_d",
            version_id="ver_d1",
        )
    assert exc_info.value.status_code == 403
    assert exc_info.value.code == "PERMISSION_DENIED"

    with pytest.raises(GatewayContractError) as exc_info:
        op_artifact_describe(
            tenant_store,
            space=_space(),
            request_id=request_id,
            attempt_id=attempt_id,
            artifact_id="art_d",
            version_id="ver_d1",
            allowed_project_ids={"p_002"},
        )
    assert exc_info.value.status_code == 403
    assert exc_info.value.code == "PERMISSION_DENIED"


def test_artifact_download_returns_bytes_and_detects_tampering(
    tenant_store: VaultStore,
):
    raw = b"immutable original content"
    version = _record_sample(
        tenant_store,
        artifact_id="art_dl",
        version_id="ver_dl1",
        raw_bytes=raw,
    )
    request_id, attempt_id = _new_request_ids()
    status, result, meters = op_artifact_download(
        tenant_store,
        space=_space(),
        request_id=request_id,
        attempt_id=attempt_id,
        artifact_id="art_dl",
        version_id="ver_dl1",
    )
    assert status == 200
    assert result["bytes"] == raw
    assert result["media_type"] == "text/html"
    assert result["content_sha256"] == version["content_sha256"]
    assert result["byte_length"] == str(len(raw))
    assert result["name"] == "page.html"
    assert result["artifact_id"] == "art_dl"
    assert result["version_id"] == "ver_dl1"
    assert len(meters) == 1

    # 篡改磁盘上的不可变原字节后必须返回 503 CONTENT_DIGEST_MISMATCH
    blob_path = (
        Path(tenant_store.data_dir) / "gateway_artifacts" / "art_dl" / "ver_dl1.bin"
    )
    blob_path.write_bytes(b"tampered bytes of same/other length")
    with pytest.raises(GatewayContractError) as exc_info:
        op_artifact_download(
            tenant_store,
            space=_space(),
            request_id=request_id,
            attempt_id=attempt_id,
            artifact_id="art_dl",
            version_id="ver_dl1",
        )
    assert exc_info.value.status_code == 503
    assert exc_info.value.code == "CONTENT_DIGEST_MISMATCH"


# --- artifact.link_data_did 回写、幂等、冲突 ---


def test_artifact_link_data_did_success_idempotent_and_conflicts(
    tenant_store: VaultStore,
):
    raw = b"data did content"
    version = _record_sample(
        tenant_store,
        artifact_id="art_did",
        version_id="ver_did1",
        kind="document",
        project_id="p_002",
        raw_bytes=raw,
    )
    reg_request_id = str(uuid.uuid4())
    link_input = _link_input(
        content_sha256=version["content_sha256"],
        byte_length=version["byte_length"],
        registration_request_id=reg_request_id,
    )
    request_id, attempt_id = _new_request_ids()

    status, result, meters = op_artifact_link_data_did(
        tenant_store,
        space=_space(),
        request_id=request_id,
        attempt_id=attempt_id,
        artifact_id="art_did",
        version_id="ver_did1",
        raw_input=link_input,
    )
    assert status == 200
    assert result["artifact_id"] == "art_did"
    assert result["version_id"] == "ver_did1"
    assert result["data_did"] == DATA_DID
    assert result["data_did_version"] == 1
    assert result["registration_status"] == "registered"
    assert isinstance(result["linked_at"], str) and result["linked_at"]
    assert len(meters) == 1

    # describe 反映关联回写结果
    _, described, _ = op_artifact_describe(
        tenant_store,
        space=_space(),
        request_id=request_id,
        attempt_id=attempt_id,
        artifact_id="art_did",
        version_id="ver_did1",
    )
    assert described["registration_status"] == "registered"
    assert described["data_did"] == DATA_DID
    assert described["data_did_version"] == 1

    # 同凭证幂等重放返回完全相同的 LinkResult（含 linked_at）
    status, replay, _ = op_artifact_link_data_did(
        tenant_store,
        space=_space(),
        request_id=str(uuid.uuid4()),
        attempt_id=str(uuid.uuid4()),
        artifact_id="art_did",
        version_id="ver_did1",
        raw_input=link_input,
    )
    assert status == 200
    assert replay == result

    # 不同 DID 冲突
    conflict_input = dict(link_input)
    conflict_input["data_did"] = OTHER_DATA_DID
    with pytest.raises(GatewayContractError) as exc_info:
        op_artifact_link_data_did(
            tenant_store,
            space=_space(),
            request_id=request_id,
            attempt_id=attempt_id,
            artifact_id="art_did",
            version_id="ver_did1",
            raw_input=conflict_input,
        )
    assert exc_info.value.status_code == 409
    assert exc_info.value.code == "DATA_DID_LINK_CONFLICT"

    # 同 DID 但交易哈希不同也属于冲突
    tx_conflict_input = dict(link_input)
    tx_conflict_input["transaction_hash"] = "0x" + "99" * 32
    with pytest.raises(GatewayContractError) as exc_info:
        op_artifact_link_data_did(
            tenant_store,
            space=_space(),
            request_id=request_id,
            attempt_id=attempt_id,
            artifact_id="art_did",
            version_id="ver_did1",
            raw_input=tx_conflict_input,
        )
    assert exc_info.value.status_code == 409
    assert exc_info.value.code == "DATA_DID_LINK_CONFLICT"

    # content_sha256 不匹配 409 ARTIFACT_VERSION_CONFLICT
    bad_hash_input = dict(link_input)
    bad_hash_input["content_sha256"] = "0" * 64
    with pytest.raises(GatewayContractError) as exc_info:
        op_artifact_link_data_did(
            tenant_store,
            space=_space(),
            request_id=request_id,
            attempt_id=attempt_id,
            artifact_id="art_did",
            version_id="ver_did1",
            raw_input=bad_hash_input,
        )
    assert exc_info.value.status_code == 409
    assert exc_info.value.code == "ARTIFACT_VERSION_CONFLICT"

    # byte_length 不匹配 409 ARTIFACT_VERSION_CONFLICT
    bad_length_input = dict(link_input)
    bad_length_input["byte_length"] = str(len(raw) + 1)
    with pytest.raises(GatewayContractError) as exc_info:
        op_artifact_link_data_did(
            tenant_store,
            space=_space(),
            request_id=request_id,
            attempt_id=attempt_id,
            artifact_id="art_did",
            version_id="ver_did1",
            raw_input=bad_length_input,
        )
    assert exc_info.value.status_code == 409
    assert exc_info.value.code == "ARTIFACT_VERSION_CONFLICT"

    # 严格 Schema：未知字段与非法 UUID 均 422
    extra_field_input = dict(link_input)
    extra_field_input["unexpected_field"] = "x"
    with pytest.raises(GatewayContractError) as exc_info:
        op_artifact_link_data_did(
            tenant_store,
            space=_space(),
            request_id=request_id,
            attempt_id=attempt_id,
            artifact_id="art_did",
            version_id="ver_did1",
            raw_input=extra_field_input,
        )
    assert exc_info.value.status_code == 422

    bad_uuid_input = dict(link_input)
    bad_uuid_input["registration_request_id"] = "not-a-uuid"
    with pytest.raises(GatewayContractError) as exc_info:
        op_artifact_link_data_did(
            tenant_store,
            space=_space(),
            request_id=request_id,
            attempt_id=attempt_id,
            artifact_id="art_did",
            version_id="ver_did1",
            raw_input=bad_uuid_input,
        )
    assert exc_info.value.status_code == 422


# --- private_key_jwt 与 X-Vault-Signature JWS 验签 ---


def _generate_rsa_keypair():
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = private_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    )
    return private_key, pem


def test_private_key_jwt_assertion_signature_and_claims():
    private_key, pem = _generate_rsa_keypair()
    token_endpoint = "https://identity.test/oauth2/token"
    assertion = create_private_key_jwt_assertion(
        client_id="vault-service",
        token_endpoint=token_endpoint,
        private_key_pem=pem,
        kid="vault-kid-1",
        ttl_seconds=60,
    )
    header = jwt.get_unverified_header(assertion)
    assert header["alg"] == "RS256"
    assert header["kid"] == "vault-kid-1"

    claims = jwt.decode(
        assertion,
        private_key.public_key(),
        algorithms=["RS256"],
        audience=token_endpoint,
        issuer="vault-service",
    )
    assert claims["iss"] == "vault-service"
    assert claims["sub"] == "vault-service"
    assert claims["aud"] == token_endpoint
    assert claims["exp"] - claims["iat"] == 60
    uuid.UUID(claims["jti"])
    assert claims["jti"] == str(uuid.UUID(claims["jti"]))


def test_sign_vault_event_jws_verifies_payload_binding():
    private_key, pem = _generate_rsa_keypair()
    event_id = "vev_abc123"
    timestamp = "2026-12-22T09:15:04Z"
    nonce = "nonce_123456"
    body_sha = sha256_hex(b'{"event_id":"vev_abc123"}')
    jws = sign_vault_event_jws(
        private_key_pem=pem,
        kid="vault-kid-1",
        event_id=event_id,
        timestamp=timestamp,
        nonce=nonce,
        body_sha256=body_sha,
    )
    header = jwt.get_unverified_header(jws)
    assert header["alg"] == "RS256"
    assert header["kid"] == "vault-kid-1"

    decoded = jwt.decode(
        jws,
        private_key.public_key(),
        algorithms=["RS256"],
        options={"verify_aud": False, "verify_exp": False, "verify_iat": False},
    )
    assert decoded == {
        "event_id": event_id,
        "timestamp": timestamp,
        "nonce": nonce,
        "body_sha256": body_sha,
    }

    # 被篡改的 payload 无法通过验签
    tampered = jws[:-4] + ("AAAA" if not jws.endswith("AAAA") else "BBBB")
    with pytest.raises(jwt.PyJWTError):
        jwt.decode(
            tampered,
            private_key.public_key(),
            algorithms=["RS256"],
            options={"verify_aud": False, "verify_exp": False, "verify_iat": False},
        )


# --- GatewayServiceClient ---


def _make_service_config(
    tmp_path: Path,
    pem: bytes | None = None,
    *,
    key_path: Path | None = None,
) -> GatewayIntegrationConfig:
    if key_path is None:
        key_path = tmp_path / "service_private_key.pem"
        if pem is not None:
            key_path.write_bytes(pem)
    return GatewayIntegrationConfig(
        enabled=True,
        environment="did-testnet",
        chain_id=97,
        identity_issuer="https://identity.test",
        gateway_internal_base="https://gateway.test",
        service_client_id="vault-service",
        service_private_key_path=str(key_path),
    )


def _verify_event_signature(request: httpx.Request, public_key: Any) -> dict[str, Any]:
    timestamp = request.headers["x-vault-timestamp"]
    nonce = request.headers["x-vault-nonce"]
    signature = request.headers["x-vault-signature"]
    header = jwt.get_unverified_header(signature)
    assert header["alg"] == "RS256"
    assert header["kid"] == "vault-kid-1"
    claims = jwt.decode(
        signature,
        public_key,
        algorithms=["RS256"],
        options={"verify_aud": False, "verify_exp": False, "verify_iat": False},
    )
    assert claims["timestamp"] == timestamp
    assert claims["nonce"] == nonce
    assert claims["body_sha256"] == sha256_hex(request.content)
    return claims


async def test_gateway_service_client_token_cache_and_events_signature(
    tmp_path: Path,
):
    private_key, pem = _generate_rsa_keypair()
    public_key = private_key.public_key()
    config = _make_service_config(tmp_path, pem)
    captured: list[httpx.Request] = []
    token_calls: list[dict[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/oauth2/token":
            form = parse_qs(request.content.decode("utf-8"))
            token_calls.append({k: v[0] for k, v in form.items()})
            assertion = form["client_assertion"][0]
            claims = jwt.decode(
                assertion,
                public_key,
                algorithms=["RS256"],
                audience="https://identity.test/oauth2/token",
                issuer="vault-service",
            )
            assert claims["sub"] == "vault-service"
            return httpx.Response(
                200,
                json={
                    "access_token": f"svc-token-{form['scope'][0]}",
                    "token_type": "Bearer",
                    "expires_in": 3600,
                },
            )
        captured.append(request)
        if request.url.path == "/v1/integrations/vault/authorization/check":
            return httpx.Response(
                200,
                json={
                    "request_id": "9f1c2c4e-1111-2222-3333-444455556666",
                    "allowed": True,
                    "reason_code": None,
                },
            )
        if request.url.path == "/v1/integrations/vault/events":
            body = json.loads(request.content.decode("utf-8"))
            return httpx.Response(
                200, json={"event_id": body["event_id"], "accepted": True}
            )
        if request.url.path == "/v1/integrations/vault/orders/ord_123":
            return httpx.Response(
                200,
                json={
                    "order_id": "ord_123",
                    "request_id": request.url.params["request_id"],
                    "authorized_to_execute": True,
                },
            )
        if request.url.path == "/v1/integrations/vault/subcalls":
            return httpx.Response(
                200,
                json={
                    "request_id": "sub-req-1",
                    "parent_request_id": "parent-1",
                    "result": {"text": "ok"},
                },
            )
        return httpx.Response(404, json={"code": "NOT_FOUND", "message": "missing"})

    transport = httpx.MockTransport(handler)
    async with GatewayServiceClient(
        config=config, transport=transport, kid="vault-kid-1"
    ) as client:
        # 首次请求获取 Token 并缓存；第二次同 scope 复用
        decision = await client.check_authorization(
            {"request_id": "req-1", "operation_id": "artifact.list"}
        )
        assert decision["allowed"] is True
        await client.check_authorization(
            {"request_id": "req-2", "operation_id": "artifact.describe"}
        )
        assert len(token_calls) == 1
        assert token_calls[0]["grant_type"] == "client_credentials"
        assert token_calls[0]["client_id"] == "vault-service"
        assert token_calls[0]["resource"] == "https://gateway.test/v1/integrations/vault"
        assert token_calls[0]["client_assertion_type"] == (
            "urn:ietf:params:oauth:client-assertion-type:jwt-bearer"
        )
        assert token_calls[0]["scope"] == "vault.integration.authorization.read"
        assert captured[0].headers["authorization"].startswith("Bearer svc-token-")
        assert json.loads(captured[0].content.decode("utf-8")) == {
            "request_id": "req-1",
            "operation_id": "artifact.list",
        }

        # 事件发送：每次生成新的 timestamp/nonce/signature 并绑定 body_sha256
        event_payload = {
            "contract_version": "1",
            "event_id": "vev_001",
            "service_id": "vault",
            "request_id": str(uuid.uuid4()),
            "sequence": 1,
            "occurred_at": "2026-12-22T09:15:04Z",
            "type": "execution.updated",
            "data": {"execution_status": "succeeded", "provider_request_id": "vpr_1"},
        }
        first = await client.send_event(event_payload)
        assert first == {"event_id": "vev_001", "accepted": True}
        second = await client.send_event(event_payload)
        assert second == {"event_id": "vev_001", "accepted": True}

        events_requests = [
            r for r in captured if r.url.path == "/v1/integrations/vault/events"
        ]
        assert len(events_requests) == 2
        first_event, second_event = events_requests
        first_claims = _verify_event_signature(first_event, public_key)
        second_claims = _verify_event_signature(second_event, public_key)
        assert first_claims["event_id"] == "vev_001"
        assert second_claims["event_id"] == "vev_001"
        # 保持原 event_id 与请求体，但每次重签使用新 nonce
        assert first_event.content == second_event.content
        assert json.loads(first_event.content.decode("utf-8"))["event_id"] == "vev_001"
        assert (
            first_event.headers["x-vault-nonce"]
            != second_event.headers["x-vault-nonce"]
        )
        assert (
            first_event.headers["x-vault-signature"]
            != second_event.headers["x-vault-signature"]
        )

        # 订单查询、子调用
        order = await client.get_order("ord_123", "req-order-1")
        assert order["order_id"] == "ord_123"
        assert order["request_id"] == "req-order-1"
        subcall = await client.invoke_subcall(
            {
                "parent_request_id": str(uuid.uuid4()),
                "service_id": "model",
                "operation_id": "chat.complete",
                "input": {"prompt": "hi"},
            },
            idempotency_key="idem-key-00000001",
        )
        assert subcall["result"] == {"text": "ok"}
        subcall_request = captured[-1]
        assert subcall_request.headers["idempotency-key"] == "idem-key-00000001"

        # 不同 scope 会单独获取并缓存 Token
        scopes = [call["scope"] for call in token_calls]
        assert "vault.integration.events.write" in scopes
        assert "vault.integration.orders.read" in scopes
        assert "vault.integration.subcalls.invoke" in scopes
        # events.write 两次发送复用同一 Token
        assert scopes.count("vault.integration.events.write") == 1


async def test_gateway_service_client_token_refresh_before_expiry(
    tmp_path: Path,
):
    _, pem = _generate_rsa_keypair()
    config = _make_service_config(tmp_path, pem)
    token_counter = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/oauth2/token":
            token_counter["n"] += 1
            # expires_in 小于提前刷新窗口 30s，下一次请求必须重新获取
            return httpx.Response(
                200,
                json={
                    "access_token": f"short-lived-{token_counter['n']}",
                    "token_type": "Bearer",
                    "expires_in": 20,
                },
            )
        return httpx.Response(200, json={"allowed": True})

    transport = httpx.MockTransport(handler)
    async with GatewayServiceClient(
        config=config,
        transport=transport,
        private_key_pem=pem,
    ) as client:
        first_token = await client.get_service_token(
            "vault.integration.authorization.read"
        )
        second_token = await client.get_service_token(
            "vault.integration.authorization.read"
        )
        assert first_token == "short-lived-1"
        assert second_token == "short-lived-2"
        assert token_counter["n"] == 2


async def test_gateway_service_client_download_transfer_verifies_digest(
    tmp_path: Path,
):
    _, pem = _generate_rsa_keypair()
    config = _make_service_config(tmp_path, pem)
    content = b"transfer-bytes-payload"
    digest = sha256_hex(content)
    state = {"tamper": False}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/oauth2/token":
            return httpx.Response(
                200, json={"access_token": "svc-token", "expires_in": 3600}
            )
        if request.url.path == "/v1/integrations/vault/transfers/tr_001/content":
            headers = {
                "Content-Type": "application/json",
                "X-Content-SHA256": ("0" * 64) if state["tamper"] else digest,
            }
            return httpx.Response(200, content=content, headers=headers)
        return httpx.Response(404, json={"code": "TRANSFER_NOT_FOUND"})

    transport = httpx.MockTransport(handler)
    async with GatewayServiceClient(config=config, transport=transport) as client:
        raw, media_type, returned_sha = await client.download_transfer(
            "tr_001", "req-transfer-1"
        )
        assert raw == content
        assert media_type.startswith("application/json")
        assert returned_sha == digest

        state["tamper"] = True
        with pytest.raises(GatewayServiceError) as exc_info:
            await client.download_transfer("tr_001", "req-transfer-2")
        assert exc_info.value.status_code == 503
        assert exc_info.value.code == "CONTENT_DIGEST_MISMATCH"


# --- GatewayEventOutboxWorker ---


async def test_gateway_event_outbox_worker_backoff_retry_and_ack(
    tmp_path: Path,
):
    private_key, pem = _generate_rsa_keypair()
    public_key = private_key.public_key()
    root_store = VaultStore(tmp_path / "vault-data")
    root_store.initialize()
    gateway_store = GatewayIntegrationStore(root_store)
    gateway_store.initialize()

    request_id = str(uuid.uuid4())
    payload = gateway_store.enqueue_outbox_event(
        request_id=request_id,
        event_type="execution.updated",
        payload={"execution_status": "succeeded", "provider_request_id": "vpr_001"},
    )
    event_id = payload["event_id"]
    with root_store.connect() as db:
        before = dict(
            db.execute(
                "SELECT * FROM gateway_event_outbox WHERE event_id = ?", (event_id,)
            ).fetchone()
        )
    original_payload_json = before["payload_json"]
    assert before["status"] == "pending"
    assert before["retry_count"] == 0

    config = _make_service_config(tmp_path, pem)
    token_requests: list[httpx.Request] = []
    event_requests: list[httpx.Request] = []
    event_attempts = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/oauth2/token":
            token_requests.append(request)
            return httpx.Response(
                200, json={"access_token": "svc-token-events", "expires_in": 3600}
            )
        if request.url.path == "/v1/integrations/vault/events":
            event_requests.append(request)
            event_attempts["n"] += 1
            if event_attempts["n"] == 1:
                return httpx.Response(
                    503,
                    json={
                        "code": "UPSTREAM_UNAVAILABLE",
                        "message": "temporary failure",
                        "retryable": True,
                    },
                )
            body = json.loads(request.content.decode("utf-8"))
            return httpx.Response(
                200, json={"event_id": body["event_id"], "accepted": True}
            )
        return httpx.Response(404, json={"code": "NOT_FOUND"})

    transport = httpx.MockTransport(handler)
    async with GatewayServiceClient(
        config=config,
        transport=transport,
        private_key_pem=pem,
        kid="vault-kid-1",
    ) as client:
        worker = GatewayEventOutboxWorker(gateway_store, client)
        first_stats = await worker.flush_once()
        assert first_stats == {
            "processed": 1,
            "acked": 0,
            "failed": 1,
            "dead_lettered": 0,
        }
        assert len(event_requests) == 1
        assert len(token_requests) == 1

        with root_store.connect() as db:
            after_fail = dict(
                db.execute(
                    "SELECT * FROM gateway_event_outbox WHERE event_id = ?", (event_id,)
                ).fetchone()
            )
        assert after_fail["status"] == "pending"
        assert after_fail["retry_count"] == 1
        assert after_fail["acked_at"] is None
        assert after_fail["next_retry_at"] is not None
        assert after_fail["next_retry_at"] > after_fail["created_at"]
        assert "UPSTREAM_UNAVAILABLE" in after_fail["last_error"]
        # 原 event_id 与 payload_json 必须保持不变
        assert after_fail["event_id"] == event_id
        assert after_fail["payload_json"] == original_payload_json

        # 退避窗口内再次扫描不会发送
        immediate_stats = await worker.flush_once()
        assert immediate_stats["processed"] == 0
        assert len(event_requests) == 1

        # 模拟退避时间到期后再次扫描：使用新 nonce 重签并成功 ack
        with root_store.connect() as db:
            db.execute(
                "UPDATE gateway_event_outbox SET next_retry_at = ? WHERE event_id = ?",
                ("2000-01-01T00:00:00Z", event_id),
            )
        second_stats = await worker.flush_once()
        assert second_stats == {
            "processed": 1,
            "acked": 1,
            "failed": 0,
            "dead_lettered": 0,
        }
        assert len(event_requests) == 2
        # 同一 Token 缓存复用，不重复请求身份中心
        assert len(token_requests) == 1

        with root_store.connect() as db:
            after_ack = dict(
                db.execute(
                    "SELECT * FROM gateway_event_outbox WHERE event_id = ?", (event_id,)
                ).fetchone()
            )
        assert after_ack["status"] == "acked"
        assert after_ack["acked_at"] is not None
        assert after_ack["retry_count"] == 1
        assert after_ack["payload_json"] == original_payload_json
        assert after_ack["event_id"] == event_id

        first_event, second_event = event_requests
        # 重试保持同一 event_id 与同一请求体，但使用新 nonce 重新签名
        assert first_event.content == second_event.content
        first_claims = _verify_event_signature(first_event, public_key)
        second_claims = _verify_event_signature(second_event, public_key)
        assert first_claims["event_id"] == event_id
        assert second_claims["event_id"] == event_id
        assert first_claims["body_sha256"] == second_claims["body_sha256"]
        assert (
            first_event.headers["x-vault-nonce"]
            != second_event.headers["x-vault-nonce"]
        )
        assert (
            first_event.headers["x-vault-signature"]
            != second_event.headers["x-vault-signature"]
        )
        body = json.loads(second_event.content.decode("utf-8"))
        assert body["event_id"] == event_id
        assert body["data"]["provider_request_id"] == "vpr_001"

        # 已 ack 的事件不会再次发送
        final_stats = await worker.flush_once()
        assert final_stats["processed"] == 0
        assert len(event_requests) == 2


async def test_gateway_event_outbox_worker_dead_letters_after_max_retries(
    tmp_path: Path,
):
    _, pem = _generate_rsa_keypair()
    root_store = VaultStore(tmp_path / "vault-data")
    root_store.initialize()
    gateway_store = GatewayIntegrationStore(root_store)
    gateway_store.initialize()
    payload = gateway_store.enqueue_outbox_event(
        request_id=str(uuid.uuid4()),
        event_type="execution.updated",
        payload={"execution_status": "failed", "provider_request_id": "vpr_002"},
    )
    event_id = payload["event_id"]
    with root_store.connect() as db:
        db.execute(
            """UPDATE gateway_event_outbox
               SET retry_count = 8, next_retry_at = ?
               WHERE event_id = ?""",
            ("2000-01-01T00:00:00Z", event_id),
        )

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/oauth2/token":
            return httpx.Response(
                200, json={"access_token": "svc-token", "expires_in": 3600}
            )
        return httpx.Response(
            503,
            json={
                "code": "UPSTREAM_UNAVAILABLE",
                "message": "still failing",
                "retryable": True,
            },
        )

    transport = httpx.MockTransport(handler)
    config = _make_service_config(tmp_path, pem)
    async with GatewayServiceClient(
        config=config, transport=transport, private_key_pem=pem
    ) as client:
        worker = GatewayEventOutboxWorker(root_store, client)
        stats = await worker.flush_once()
        assert stats["processed"] == 1
        assert stats["failed"] == 1
        assert stats["dead_lettered"] == 1

    with root_store.connect() as db:
        row = dict(
            db.execute(
                "SELECT * FROM gateway_event_outbox WHERE event_id = ?", (event_id,)
            ).fetchone()
        )
    assert row["status"] == "dead_letter"
    assert row["retry_count"] == 9
    assert row["next_retry_at"] is None
    assert "UPSTREAM_UNAVAILABLE" in row["last_error"]
