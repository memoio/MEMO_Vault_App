"""Vault Gateway 集成 P0-C 子任务 2：Agent Chat 会话、附件与 SSE 流事件测试。"""

from __future__ import annotations

import hashlib
import json
import struct
import uuid
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import FastAPI

from everos.entrypoints.memo_vault.gateway_integration.gateway_client import (
    GatewayServiceError,
)
from everos.entrypoints.memo_vault.gateway_integration.ops_chat import (
    ensure_chat_gateway_schema,
    op_chat_attachment,
    op_chat_cancel,
    op_chat_create,
    op_chat_delete,
    op_chat_detail,
    op_chat_list,
    op_chat_message,
    op_chat_update,
)
from everos.entrypoints.memo_vault.gateway_integration.schemas import (
    GatewayContractError,
    MeterEvent,
)
from everos.entrypoints.memo_vault.gateway_integration.store import (
    GatewayIntegrationStore,
)
from everos.entrypoints.memo_vault.storage import VaultStore

OWNER_DID = (
    "did:memo:bsc:97:1111111111111111111111111111111111111111:"
    "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
)
PNG_BYTES = (
    b"\x89PNG\r\n\x1a\n"
    b"\x00\x00\x00\rIHDR"
    + struct.pack(">II", 1, 1)
    + b"\x08\x02\x00\x00\x00"
)


class MockGatewayClient:
    """模拟 GatewayServiceClient 的 transfer 下载与 subcall 调用。"""

    def __init__(
        self,
        *,
        transfers: dict[str, tuple[bytes, str, str]] | None = None,
        subcall_view: dict[str, Any] | None = None,
        subcall_error: Exception | None = None,
    ) -> None:
        self.transfers = dict(transfers or {})
        self.subcall_view = subcall_view
        self.subcall_error = subcall_error
        self.downloads: list[tuple[str, str]] = []
        self.subcalls: list[dict[str, Any]] = []

    async def download_transfer(
        self, transfer_id: str, request_id: str
    ) -> tuple[bytes, str, str]:
        self.downloads.append((transfer_id, request_id))
        if transfer_id not in self.transfers:
            raise GatewayServiceError(
                status_code=404,
                code="TRANSFER_NOT_FOUND",
                message="Transfer not found.",
            )
        return self.transfers[transfer_id]

    async def invoke_subcall(
        self, payload: dict[str, Any], idempotency_key: str
    ) -> dict[str, Any]:
        self.subcalls.append(
            {"payload": payload, "idempotency_key": idempotency_key}
        )
        if self.subcall_error is not None:
            raise self.subcall_error
        assert self.subcall_view is not None
        return self.subcall_view


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _uuid() -> str:
    return str(uuid.uuid4())


def _assert_contract_error(
    exc_info: pytest.ExceptionInfo[GatewayContractError],
    *,
    status_code: int,
    code: str,
) -> None:
    assert exc_info.value.status_code == status_code
    assert exc_info.value.code == code


def _assert_meters(
    meters: list[dict[str, Any]], attempt_id: str
) -> list[MeterEvent]:
    validated: list[MeterEvent] = []
    for meter in meters:
        model = MeterEvent.model_validate(meter)
        assert model.attempt_id == attempt_id
        assert model.source == "vault"
        assert model.measurement == "actual"
        validated.append(model)
    return validated


@pytest.fixture()
def chat_env(tmp_path):
    root_store = VaultStore(tmp_path / "root")
    root_store.initialize()
    gw_store = GatewayIntegrationStore(root_store)
    gw_store.initialize()
    tenant_store = VaultStore(tmp_path / "tenant")
    tenant_store.initialize()
    project = tenant_store.create_project(
        name="Gateway Chat", parent_project_id=None, description=""
    )
    project_id = str(project["project_id"])
    ensure_chat_gateway_schema(tenant_store)
    tenant_app = FastAPI()
    tenant_app.state.vault_store = tenant_store
    space = {
        "space_id": "vs_chat_01",
        "owner_memo_did": OWNER_DID,
        "project_ids": [project_id],
    }
    return SimpleNamespace(
        root_store=root_store,
        gw_store=gw_store,
        tenant_store=tenant_store,
        tenant_app=tenant_app,
        project_id=project_id,
        space=space,
    )


async def _create_session(
    env: SimpleNamespace, *, title: str | None = None
) -> dict[str, Any]:
    raw_input: dict[str, Any] = {}
    if title is not None:
        raw_input["title"] = title
    status, result, _ = await op_chat_create(
        env.tenant_app,
        space=env.space,
        project_id=env.project_id,
        request_id=_uuid(),
        attempt_id=_uuid(),
        raw_input=raw_input,
    )
    assert status == 201
    return result


@pytest.mark.asyncio
async def test_chat_session_schema_crud_and_pagination(chat_env):
    env: SimpleNamespace = chat_env
    expected_columns = {
        "gateway_chat_sessions": {
            "session_id",
            "space_id",
            "project_id",
            "revision",
            "updated_at",
        },
        "gateway_chat_attachments": {
            "attachment_id",
            "space_id",
            "project_id",
            "session_id",
            "name",
            "media_type",
            "byte_length",
            "content_sha256",
            "is_image",
            "parsed_json",
            "status",
            "created_at",
        },
        "gateway_chat_runs": {
            "message_id",
            "session_id",
            "request_id",
            "status",
            "model_id",
            "child_request_ids_json",
            "attachment_ids_json",
            "content",
            "created_at",
            "updated_at",
        },
    }
    with env.tenant_store.connect() as db:
        for table, columns in expected_columns.items():
            present = {
                str(row[1]) for row in db.execute(f"PRAGMA table_info({table})")
            }
            assert present == columns

    first = await _create_session(env, title="测试会话")
    assert first["space_id"] == env.space["space_id"]
    assert first["project_id"] == env.project_id
    assert first["title"] == "测试会话"
    assert first["revision"] == 1
    assert first["created_at"].endswith("Z")
    assert first["updated_at"].endswith("Z")
    second = await _create_session(env)
    assert second["title"] == "新对话"

    request_id = _uuid()
    attempt_id = _uuid()
    status, listed, meters = await op_chat_list(
        env.tenant_app,
        space=env.space,
        project_id=env.project_id,
        request_id=request_id,
        attempt_id=attempt_id,
        raw_input={"q": "", "limit": 20},
    )
    assert status == 200
    assert {item["session_id"] for item in listed["items"]} == {
        first["session_id"],
        second["session_id"],
    }
    assert listed["next_cursor"] is None
    _assert_meters(meters, attempt_id)

    _, filtered, _ = await op_chat_list(
        env.tenant_app,
        space=env.space,
        project_id=env.project_id,
        request_id=_uuid(),
        attempt_id=_uuid(),
        raw_input={"q": "测试"},
    )
    assert [item["session_id"] for item in filtered["items"]] == [
        first["session_id"]
    ]

    _, page_one, _ = await op_chat_list(
        env.tenant_app,
        space=env.space,
        project_id=env.project_id,
        request_id=_uuid(),
        attempt_id=_uuid(),
        raw_input={"limit": 1},
    )
    assert len(page_one["items"]) == 1
    assert page_one["next_cursor"] is not None
    _, page_two, _ = await op_chat_list(
        env.tenant_app,
        space=env.space,
        project_id=env.project_id,
        request_id=_uuid(),
        attempt_id=_uuid(),
        raw_input={"limit": 1, "cursor": page_one["next_cursor"]},
    )
    assert len(page_two["items"]) == 1
    assert page_two["next_cursor"] is None
    assert page_two["items"][0]["session_id"] != page_one["items"][0]["session_id"]

    with pytest.raises(GatewayContractError) as exc_info:
        await op_chat_list(
            env.tenant_app,
            space=env.space,
            project_id="foreign_project",
            request_id=_uuid(),
            attempt_id=_uuid(),
            raw_input={},
        )
    _assert_contract_error(
        exc_info, status_code=403, code="PROJECT_SCOPE_DENIED"
    )

    status, detail, _ = await op_chat_detail(
        env.tenant_app,
        space=env.space,
        session_id=first["session_id"],
        request_id=_uuid(),
        attempt_id=_uuid(),
        raw_input={},
    )
    assert status == 200
    assert detail["title"] == "测试会话"
    assert detail["messages"] == {"items": [], "next_cursor": None}

    with pytest.raises(GatewayContractError) as exc_info:
        await op_chat_detail(
            env.tenant_app,
            space={"space_id": "vs_other", "project_ids": [env.project_id]},
            session_id=first["session_id"],
            request_id=_uuid(),
            attempt_id=_uuid(),
            raw_input={},
        )
    _assert_contract_error(exc_info, status_code=403, code="PERMISSION_DENIED")

    with pytest.raises(GatewayContractError) as exc_info:
        await op_chat_detail(
            env.tenant_app,
            space=env.space,
            session_id="missing_session",
            request_id=_uuid(),
            attempt_id=_uuid(),
            raw_input={},
        )
    _assert_contract_error(exc_info, status_code=404, code="SESSION_NOT_FOUND")

    attempt_id = _uuid()
    status, updated, meters = await op_chat_update(
        env.tenant_app,
        space=env.space,
        session_id=first["session_id"],
        request_id=_uuid(),
        attempt_id=attempt_id,
        raw_input={"revision": 1, "title": "改名后的会话"},
    )
    assert status == 200
    assert updated["revision"] == 2
    assert updated["title"] == "改名后的会话"
    _assert_meters(meters, attempt_id)

    with pytest.raises(GatewayContractError) as exc_info:
        await op_chat_update(
            env.tenant_app,
            space=env.space,
            session_id=first["session_id"],
            request_id=_uuid(),
            attempt_id=_uuid(),
            raw_input={"revision": 1, "title": "过期版本"},
        )
    _assert_contract_error(
        exc_info, status_code=409, code="RESOURCE_VERSION_CONFLICT"
    )

    with pytest.raises(GatewayContractError) as exc_info:
        await op_chat_update(
            env.tenant_app,
            space=env.space,
            session_id=first["session_id"],
            request_id=_uuid(),
            attempt_id=_uuid(),
            raw_input={"revision": 2, "title": "非法\n标题"},
        )
    _assert_contract_error(exc_info, status_code=422, code="VALIDATION_FAILED")


@pytest.mark.asyncio
async def test_chat_delete_busy_conflict_and_success(chat_env):
    env: SimpleNamespace = chat_env
    busy_session = await _create_session(env, title="忙碌会话")
    req_id = _uuid()
    status, run, _ = await op_chat_message(
        env.tenant_app,
        env.gw_store,
        space=env.space,
        session_id=busy_session["session_id"],
        request_id=req_id,
        attempt_id=_uuid(),
        raw_input={
            "content": "请稍后回复",
            "model_id": "model_demo",
            "stream": True,
        },
    )
    assert status == 202
    assert run["status"] == "accepted"

    with pytest.raises(GatewayContractError) as exc_info:
        await op_chat_delete(
            env.tenant_app,
            space=env.space,
            session_id=busy_session["session_id"],
            request_id=_uuid(),
            attempt_id=_uuid(),
            raw_input={"revision": 1},
        )
    _assert_contract_error(exc_info, status_code=409, code="SESSION_BUSY")

    cancel_status, cancelled, _ = await op_chat_cancel(
        env.tenant_app,
        env.gw_store,
        space=env.space,
        session_id=busy_session["session_id"],
        message_id=run["message_id"],
        target_request_id=req_id,
        request_id=_uuid(),
        attempt_id=_uuid(),
    )
    assert cancel_status == 200
    assert cancelled["status"] == "cancelled"

    status, deleted, meters = await op_chat_delete(
        env.tenant_app,
        space=env.space,
        session_id=busy_session["session_id"],
        request_id=_uuid(),
        attempt_id=_uuid(),
        raw_input={"revision": 1},
    )
    assert status == 200
    assert deleted == {
        "session_id": busy_session["session_id"],
        "deleted": True,
    }
    _assert_meters(meters, meters[0]["attempt_id"])
    with env.tenant_store.connect() as db:
        assert (
            db.execute(
                "SELECT 1 FROM gateway_chat_runs WHERE session_id = ?",
                (busy_session["session_id"],),
            ).fetchone()
            is None
        )
        assert (
            db.execute(
                "SELECT 1 FROM gateway_chat_sessions WHERE session_id = ?",
                (busy_session["session_id"],),
            ).fetchone()
            is None
        )
    # 历史流事件保留，便于后续核对
    assert len(env.gw_store.list_stream_events(req_id)) == 2

    conflict_session = await _create_session(env, title="版本冲突会话")
    with pytest.raises(GatewayContractError) as exc_info:
        await op_chat_delete(
            env.tenant_app,
            space=env.space,
            session_id=conflict_session["session_id"],
            request_id=_uuid(),
            attempt_id=_uuid(),
            raw_input={"revision": 9},
        )
    _assert_contract_error(
        exc_info, status_code=409, code="RESOURCE_VERSION_CONFLICT"
    )
    status, deleted, _ = await op_chat_delete(
        env.tenant_app,
        space=env.space,
        session_id=conflict_session["session_id"],
        request_id=_uuid(),
        attempt_id=_uuid(),
        raw_input={"revision": 1},
    )
    assert status == 200
    assert deleted["deleted"] is True
    with pytest.raises(GatewayContractError) as exc_info:
        await op_chat_detail(
            env.tenant_app,
            space=env.space,
            session_id=conflict_session["session_id"],
            request_id=_uuid(),
            attempt_id=_uuid(),
            raw_input={},
        )
    _assert_contract_error(exc_info, status_code=404, code="SESSION_NOT_FOUND")


@pytest.mark.asyncio
async def test_chat_attachment_parse_and_message_limited(chat_env):
    env: SimpleNamespace = chat_env
    session = await _create_session(env, title="附件会话")
    text_raw = b"# Notes\nhello gateway attachment"
    image_sha = _sha(PNG_BYTES)
    text_sha = _sha(text_raw)
    client = MockGatewayClient(
        transfers={
            "tr_text": (text_raw, "text/plain", text_sha),
            "tr_img": (PNG_BYTES, "image/png", image_sha),
            "tr_zip": (b"PK\x03\x04zip", "application/zip", _sha(b"zip")),
            "tr_big": (
                b"a" * (5 * 1024 * 1024 + 1),
                "text/plain",
                _sha(b"big"),
            ),
        }
    )

    request_id = _uuid()
    attempt_id = _uuid()
    status, text_attachment, meters = await op_chat_attachment(
        env.tenant_app,
        space=env.space,
        project_id=env.project_id,
        transfer_id="tr_text",
        session_id=session["session_id"],
        request_id=request_id,
        attempt_id=attempt_id,
        gateway_client=client,
    )
    assert status == 201
    assert text_attachment["status"] == "ready"
    assert text_attachment["name"] == "tr_text.txt"
    assert text_attachment["media_type"] == "text/plain"
    assert text_attachment["byte_length"] == str(len(text_raw))
    assert text_attachment["content_sha256"] == text_sha
    assert client.downloads == [("tr_text", request_id)]
    validated = _assert_meters(meters, attempt_id)
    metric_map = {m.metric: (m.unit, m.quantity) for m in validated}
    assert metric_map == {
        "operation_completed_count": ("call", "1"),
        "ingested_bytes": ("byte", str(len(text_raw))),
    }

    status, image_attachment, _ = await op_chat_attachment(
        env.tenant_app,
        space=env.space,
        project_id=env.project_id,
        transfer_id="tr_img",
        session_id=session["session_id"],
        request_id=_uuid(),
        attempt_id=_uuid(),
        gateway_client=client,
    )
    assert status == 201
    assert image_attachment["media_type"] == "image/png"
    with env.tenant_store.connect() as db:
        row = db.execute(
            "SELECT * FROM gateway_chat_attachments WHERE attachment_id = ?",
            (image_attachment["attachment_id"],),
        ).fetchone()
        assert row is not None
        assert int(row["is_image"]) == 1
        parsed = json.loads(str(row["parsed_json"]))
        assert parsed["kind"] == "image"
        assert parsed["image_data_url"].startswith("data:image/png;base64,")

    with pytest.raises(GatewayContractError) as exc_info:
        await op_chat_attachment(
            env.tenant_app,
            space=env.space,
            project_id=env.project_id,
            transfer_id="tr_zip",
            session_id=None,
            request_id=_uuid(),
            attempt_id=_uuid(),
            gateway_client=client,
        )
    _assert_contract_error(
        exc_info, status_code=415, code="UNSUPPORTED_MEDIA_TYPE"
    )

    with pytest.raises(GatewayContractError) as exc_info:
        await op_chat_attachment(
            env.tenant_app,
            space=env.space,
            project_id=env.project_id,
            transfer_id="tr_big",
            session_id=None,
            request_id=_uuid(),
            attempt_id=_uuid(),
            gateway_client=client,
        )
    _assert_contract_error(exc_info, status_code=413, code="PAYLOAD_TOO_LARGE")

    # 优先使用预取 transfer_bytes，不再触发 Gateway 下载
    direct_raw = b"direct transfer text"
    downloads_before = len(client.downloads)
    status, direct_attachment, _ = await op_chat_attachment(
        env.tenant_app,
        space=env.space,
        project_id=env.project_id,
        transfer_id="tr_direct",
        session_id=None,
        request_id=_uuid(),
        attempt_id=_uuid(),
        gateway_client=client,
        transfer_bytes=(direct_raw, "text/plain", _sha(direct_raw)),
    )
    assert status == 201
    assert direct_attachment["byte_length"] == str(len(direct_raw))
    assert len(client.downloads) == downloads_before

    with pytest.raises(GatewayContractError) as exc_info:
        await op_chat_attachment(
            env.tenant_app,
            space=env.space,
            project_id="foreign_project",
            transfer_id="tr_text",
            session_id=None,
            request_id=_uuid(),
            attempt_id=_uuid(),
            gateway_client=client,
        )
    _assert_contract_error(
        exc_info, status_code=403, code="PROJECT_SCOPE_DENIED"
    )

    image_ids: list[str] = []
    for index in range(5):
        _, attachment, _ = await op_chat_attachment(
            env.tenant_app,
            space=env.space,
            project_id=env.project_id,
            transfer_id=f"tr_pool_{index}",
            session_id=session["session_id"],
            request_id=_uuid(),
            attempt_id=_uuid(),
            transfer_bytes=(PNG_BYTES, "image/png", image_sha),
        )
        image_ids.append(attachment["attachment_id"])
    assert len(set(image_ids)) == 5

    with pytest.raises(GatewayContractError) as exc_info:
        await op_chat_message(
            env.tenant_app,
            env.gw_store,
            space=env.space,
            session_id=session["session_id"],
            request_id=_uuid(),
            attempt_id=_uuid(),
            raw_input={
                "content": "查看这些图片",
                "model_id": "model_demo",
                "attachment_ids": image_ids,
            },
        )
    _assert_contract_error(exc_info, status_code=422, code="TOO_MANY_IMAGES")

    with pytest.raises(GatewayContractError) as exc_info:
        await op_chat_message(
            env.tenant_app,
            env.gw_store,
            space=env.space,
            session_id=session["session_id"],
            request_id=_uuid(),
            attempt_id=_uuid(),
            raw_input={
                "content": "引用不存在的附件",
                "model_id": "model_demo",
                "attachment_ids": ["att_missing"],
            },
        )
    _assert_contract_error(exc_info, status_code=404, code="ATTACHMENT_NOT_FOUND")


@pytest.mark.asyncio
async def test_chat_message_subcall_stream_events_and_last_event_id(chat_env):
    env: SimpleNamespace = chat_env
    session = await _create_session(env, title="对话会话")
    text_raw = b"attachment content"
    _, attachment, _ = await op_chat_attachment(
        env.tenant_app,
        space=env.space,
        project_id=env.project_id,
        transfer_id="tr_note",
        session_id=session["session_id"],
        request_id=_uuid(),
        attempt_id=_uuid(),
        transfer_bytes=(text_raw, "text/plain", _sha(text_raw)),
    )
    attachment_id = attachment["attachment_id"]
    request_id = _uuid()
    attempt_id = _uuid()
    child_request_id = _uuid()
    reply_text = "已找到相关记忆"
    client = MockGatewayClient(
        subcall_view={
            "request_id": child_request_id,
            "parent_request_id": request_id,
            "service_id": "model",
            "operation_id": "model.generate",
            "request_status": "succeeded",
            "result": {"text": reply_text},
        }
    )
    status, run, meters = await op_chat_message(
        env.tenant_app,
        env.gw_store,
        space=env.space,
        session_id=session["session_id"],
        request_id=request_id,
        attempt_id=attempt_id,
        raw_input={
            "content": "总结上次的接入设计",
            "model_id": "model_demo",
            "use_project_context": True,
            "attachment_ids": [attachment_id],
            "stream": True,
        },
        gateway_client=client,
    )
    assert status == 202
    assert run["session_id"] == session["session_id"]
    assert run["request_id"] == request_id
    assert run["status"] == "succeeded"
    assert run["stream_url"] == f"/v1/gateway/calls/{request_id}/stream"
    assert run["child_request_ids"] == [child_request_id]
    assert run["message_id"]
    _assert_meters(meters, attempt_id)
    assert len(client.subcalls) == 1
    subcall = client.subcalls[0]
    assert subcall["idempotency_key"] == f"subcall_{request_id}"
    assert subcall["payload"]["parent_request_id"] == request_id
    assert subcall["payload"]["input"]["model_id"] == "model_demo"
    assert subcall["payload"]["resource"]["session_id"] == session["session_id"]

    with env.tenant_store.connect() as db:
        run_row = db.execute(
            "SELECT * FROM gateway_chat_runs WHERE message_id = ?",
            (run["message_id"],),
        ).fetchone()
        assert run_row is not None
        assert str(run_row["status"]) == "succeeded"
        assert str(run_row["model_id"]) == "model_demo"
        assert str(run_row["content"]) == reply_text
        assert json.loads(str(run_row["child_request_ids_json"])) == [
            child_request_id
        ]
        assert json.loads(str(run_row["attachment_ids_json"])) == [
            attachment_id
        ]

    events = env.gw_store.list_stream_events(request_id)
    assert [event["sequence"] for event in events] == [1, 2, 3]
    assert [event["event_type"] for event in events] == [
        "status",
        "delta",
        "end",
    ]
    for event in events:
        payload = event["payload"]
        assert payload["request_id"] == request_id
        assert payload["sequence"] == event["sequence"]
        assert payload["type"] == event["event_type"]
        assert payload["occurred_at"].endswith("Z")
    assert events[1]["payload"]["data"]["text_delta"] == reply_text
    assert events[2]["payload"]["data"]["execution_status"] == "succeeded"

    # 模拟 Last-Event-ID 断流续传：仅返回序号大于游标的事件
    resumed = env.gw_store.list_stream_events(request_id, after_sequence=1)
    assert [event["sequence"] for event in resumed] == [2, 3]
    tail = env.gw_store.list_stream_events(request_id, after_sequence=2)
    assert [event["sequence"] for event in tail] == [3]
    assert env.gw_store.list_stream_events(request_id, after_sequence=3) == []

    status, detail, _ = await op_chat_detail(
        env.tenant_app,
        space=env.space,
        session_id=session["session_id"],
        request_id=_uuid(),
        attempt_id=_uuid(),
        raw_input={},
    )
    assert status == 200
    messages = detail["messages"]["items"]
    assert len(messages) == 2
    user_message, assistant_message = messages
    assert user_message["role"] == "user"
    assert user_message["content"] == "总结上次的接入设计"
    assert user_message["attachment_ids"] == [attachment_id]
    assert assistant_message["role"] == "assistant"
    assert assistant_message["message_id"] == run["message_id"]
    assert assistant_message["content"] == reply_text
    assert assistant_message["status"] == "succeeded"
    assert assistant_message["model_id"] == "model_demo"
    assert assistant_message["request_id"] == request_id
    assert assistant_message["child_request_ids"] == [child_request_id]
    assert assistant_message["attachment_ids"] == [attachment_id]

    _, page_one, _ = await op_chat_detail(
        env.tenant_app,
        space=env.space,
        session_id=session["session_id"],
        request_id=_uuid(),
        attempt_id=_uuid(),
        raw_input={"limit": 1},
    )
    assert len(page_one["messages"]["items"]) == 1
    assert page_one["messages"]["next_cursor"] is not None
    _, page_two, _ = await op_chat_detail(
        env.tenant_app,
        space=env.space,
        session_id=session["session_id"],
        request_id=_uuid(),
        attempt_id=_uuid(),
        raw_input={"limit": 1, "cursor": page_one["messages"]["next_cursor"]},
    )
    assert len(page_two["messages"]["items"]) == 1
    assert page_two["messages"]["next_cursor"] is None

    # 同 request_id 重试幂等复用，不重复调用子服务或追加流事件
    status, replay, _ = await op_chat_message(
        env.tenant_app,
        env.gw_store,
        space=env.space,
        session_id=session["session_id"],
        request_id=request_id,
        attempt_id=_uuid(),
        raw_input={
            "content": "总结上次的接入设计",
            "model_id": "model_demo",
            "attachment_ids": [attachment_id],
        },
        gateway_client=client,
    )
    assert status == 202
    assert replay["message_id"] == run["message_id"]
    assert len(client.subcalls) == 1
    assert len(env.gw_store.list_stream_events(request_id)) == 3

    # 子调用上游不可用映射 503 MODEL_UNAVAILABLE
    failing_client = MockGatewayClient(
        subcall_error=GatewayServiceError(
            status_code=503,
            code="UPSTREAM_UNAVAILABLE",
            message="model service down",
            retryable=True,
        )
    )
    failed_request_id = _uuid()
    with pytest.raises(GatewayContractError) as exc_info:
        await op_chat_message(
            env.tenant_app,
            env.gw_store,
            space=env.space,
            session_id=session["session_id"],
            request_id=failed_request_id,
            attempt_id=_uuid(),
            raw_input={"content": "触发失败", "model_id": "model_demo"},
            gateway_client=failing_client,
        )
    _assert_contract_error(
        exc_info, status_code=503, code="MODEL_UNAVAILABLE"
    )
    assert env.gw_store.list_stream_events(failed_request_id) == []


@pytest.mark.asyncio
async def test_chat_cancel_appends_cancelled_end_frame(chat_env):
    env: SimpleNamespace = chat_env
    session = await _create_session(env, title="取消会话")
    request_id = _uuid()
    status, run, _ = await op_chat_message(
        env.tenant_app,
        env.gw_store,
        space=env.space,
        session_id=session["session_id"],
        request_id=request_id,
        attempt_id=_uuid(),
        raw_input={
            "content": "等待外部模型回复",
            "model_id": "model_demo",
            "stream": True,
        },
    )
    assert status == 202
    assert run["status"] == "accepted"
    assert run["child_request_ids"] == []
    assert run["stream_url"] == f"/v1/gateway/calls/{request_id}/stream"
    initial_events = env.gw_store.list_stream_events(request_id)
    assert [event["event_type"] for event in initial_events] == ["status"]
    assert (
        initial_events[0]["payload"]["data"]["execution_status"] == "accepted"
    )

    cancel_request_id = _uuid()
    attempt_id = _uuid()
    status, cancelled, meters = await op_chat_cancel(
        env.tenant_app,
        env.gw_store,
        space=env.space,
        session_id=session["session_id"],
        message_id=run["message_id"],
        target_request_id=request_id,
        request_id=cancel_request_id,
        attempt_id=attempt_id,
    )
    assert status == 200
    assert cancelled["session_id"] == session["session_id"]
    assert cancelled["message_id"] == run["message_id"]
    assert cancelled["request_id"] == request_id
    assert cancelled["status"] == "cancelled"
    assert cancelled["child_request_ids"] == []
    _assert_meters(meters, attempt_id)

    with env.tenant_store.connect() as db:
        run_row = db.execute(
            "SELECT status FROM gateway_chat_runs WHERE message_id = ?",
            (run["message_id"],),
        ).fetchone()
        assert str(run_row["status"]) == "cancelled"
        agent_row = db.execute(
            "SELECT status FROM agent_chat_messages WHERE id = ?",
            (run["message_id"],),
        ).fetchone()
        assert str(agent_row["status"]) == "stopped"

    events = env.gw_store.list_stream_events(request_id)
    assert [event["sequence"] for event in events] == [1, 2]
    assert [event["event_type"] for event in events] == ["status", "end"]
    end_payload = events[1]["payload"]
    assert end_payload["type"] == "end"
    assert end_payload["request_id"] == request_id
    assert end_payload["data"]["execution_status"] == "cancelled"
    resumed = env.gw_store.list_stream_events(request_id, after_sequence=1)
    assert [event["sequence"] for event in resumed] == [2]

    _, detail, _ = await op_chat_detail(
        env.tenant_app,
        space=env.space,
        session_id=session["session_id"],
        request_id=_uuid(),
        attempt_id=_uuid(),
        raw_input={},
    )
    assistant = detail["messages"]["items"][1]
    assert assistant["message_id"] == run["message_id"]
    assert assistant["status"] == "cancelled"

    # 重复取消保持幂等，不再追加重复结束帧
    status, again, _ = await op_chat_cancel(
        env.tenant_app,
        env.gw_store,
        space=env.space,
        session_id=session["session_id"],
        message_id=run["message_id"],
        target_request_id=request_id,
        request_id=_uuid(),
        attempt_id=_uuid(),
    )
    assert status == 200
    assert again["status"] == "cancelled"
    assert len(env.gw_store.list_stream_events(request_id)) == 2

    with pytest.raises(GatewayContractError) as exc_info:
        await op_chat_cancel(
            env.tenant_app,
            env.gw_store,
            space=env.space,
            session_id=session["session_id"],
            message_id="missing_message",
            target_request_id=None,
            request_id=_uuid(),
            attempt_id=_uuid(),
        )
    _assert_contract_error(exc_info, status_code=404, code="MESSAGE_NOT_FOUND")

    with pytest.raises(GatewayContractError) as exc_info:
        await op_chat_cancel(
            env.tenant_app,
            env.gw_store,
            space=env.space,
            session_id="missing_session",
            message_id=run["message_id"],
            target_request_id=None,
            request_id=_uuid(),
            attempt_id=_uuid(),
        )
    _assert_contract_error(exc_info, status_code=404, code="SESSION_NOT_FOUND")
