"""Vault Gateway 接入适配层（P0-C）：文件预览、导入与任务控制操作测试。"""

from __future__ import annotations

import json
import sqlite3
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import FastAPI

from everos.entrypoints.memo_vault.gateway_integration import ops_imports_jobs
from everos.entrypoints.memo_vault.gateway_integration.canonical import sha256_hex
from everos.entrypoints.memo_vault.gateway_integration.ops_imports_jobs import (
    ensure_imports_jobs_schema,
    op_import_create,
    op_import_preview,
    op_job_cancel,
    op_job_retry,
    op_job_status,
)
from everos.entrypoints.memo_vault.gateway_integration.schemas import (
    GatewayContractError,
    MeterEvent,
)
from everos.entrypoints.memo_vault.storage import VaultStore

MEMO_DID = (
    "did:memo:bsc:97:1111111111111111111111111111111111111111:"
    "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
)
DATA_DID = (
    "did:memo:data:bsc:97:3333333333333333333333333333333333333333:"
    "dddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddd"
)
METER_FIELDS = {
    "meter_event_id",
    "attempt_id",
    "metric",
    "unit",
    "quantity",
    "measurement",
    "source",
    "observed_at",
}


class MockGatewayClient:
    """模拟 GatewayServiceClient，记录 transfer 拉取调用并返回预置字节。"""

    def __init__(
        self,
        content: bytes,
        media_type: str = "application/json",
        sha256: str | None = None,
    ) -> None:
        self.content = content
        self.media_type = media_type
        self.sha256 = sha256 if sha256 is not None else sha256_hex(content)
        self.calls: list[tuple[str, str]] = []

    async def download_transfer(
        self, transfer_id: str, request_id: str
    ) -> tuple[bytes, str, str]:
        self.calls.append((transfer_id, request_id))
        return self.content, self.media_type, self.sha256


@pytest.fixture()
def env(tmp_path: Path) -> SimpleNamespace:
    """创建真实租户 VaultStore、项目、空间与租户 FastAPI 应用。"""
    store = VaultStore(tmp_path / "vault-data")
    store.initialize()
    ensure_imports_jobs_schema(store)
    project = store.create_project(
        name="Gateway 导入项目", parent_project_id=None, description="导入测试"
    )
    project_id = str(project["project_id"])
    space = {
        "space_id": "vs_test_imports",
        "owner_memo_did": MEMO_DID,
        "client_space_key": "imports-main",
        "platform": "codex",
        "display_name": "导入工作空间",
        "description": "导入测试空间",
        "agent_did": None,
        "project_ids": [project_id],
        "revision": 1,
        "status": "active",
        "created_at": "2026-12-22T09:15:04Z",
        "updated_at": "2026-12-22T09:15:04Z",
    }
    tenant_app = FastAPI()
    tenant_app.state.vault_store = store
    return SimpleNamespace(
        store=store,
        project_id=project_id,
        space_id=space["space_id"],
        space=space,
        tenant_app=tenant_app,
    )


def _ids() -> tuple[str, str]:
    return str(uuid.uuid4()), str(uuid.uuid4())


def _validate_meters(meters: list[dict[str, Any]]) -> None:
    """校验计量事件满足 MeterEvent 全字段契约。"""
    for meter in meters:
        assert set(meter.keys()) == METER_FIELDS
        parsed = MeterEvent.model_validate(meter)
        assert parsed.source == "vault"
        assert parsed.observed_at


async def _expect_error(
    awaitable: Any, *, status: int, code: str
) -> GatewayContractError:
    with pytest.raises(GatewayContractError) as exc_info:
        await awaitable
    error = exc_info.value
    assert error.status_code == status
    assert error.code == code
    return error


def _json_payload() -> bytes:
    return json.dumps(
        {
            "messages": [
                {"role": "user", "content": "记录今天的导入流程"},
                {"role": "assistant", "content": "已记录导入流程"},
            ]
        },
        ensure_ascii=False,
    ).encode("utf-8")


def _markdown_payload() -> bytes:
    return (
        "# 会议记录\n\nUser: 请整理导入任务状态\n"
        "Assistant: 任务已进入处理队列\n"
    ).encode()


async def _create_preview(
    env: SimpleNamespace,
    *,
    raw: bytes | None = None,
    filename: str | None = "chat.json",
    media_type: str = "application/json",
    transfer_id: str = "tr_flow_1",
) -> tuple[str, str, dict[str, Any], list[dict[str, Any]]]:
    raw_bytes = raw if raw is not None else _json_payload()
    request_id, attempt_id = _ids()
    client = MockGatewayClient(raw_bytes, media_type)
    raw_input: dict[str, Any] = {
        "source": {"kind": "transfer", "transfer_id": transfer_id}
    }
    if filename is not None:
        raw_input["filename"] = filename
    _status, preview, meters = await op_import_preview(
        env.tenant_app,
        space=env.space,
        project_id=env.project_id,
        transfer_id=transfer_id,
        request_id=request_id,
        attempt_id=attempt_id,
        raw_input=raw_input,
        gateway_client=client,
    )
    return request_id, attempt_id, preview, meters


# --- import.preview ---


async def test_import_preview_detects_json_and_markdown(env: SimpleNamespace) -> None:
    """Mock download_transfer 成功识别 JSON/Markdown 并校验 SHA-256。"""
    json_raw = _json_payload()
    request_id, attempt_id = _ids()
    client = MockGatewayClient(json_raw, "application/json")
    status, preview, meters = await op_import_preview(
        env.tenant_app,
        space=env.space,
        project_id=env.project_id,
        transfer_id="tr_json_1",
        request_id=request_id,
        attempt_id=attempt_id,
        raw_input={
            "source": {"kind": "transfer", "transfer_id": "tr_json_1"},
            "filename": "chat.json",
            "media_type": "application/json",
        },
        gateway_client=client,
    )

    assert status == 200
    assert client.calls == [("tr_json_1", request_id)]
    assert preview["project_id"] == env.project_id
    assert preview["detected_format"] == "json"
    assert preview["content_sha256"] == sha256_hex(json_raw)
    assert preview["document_count"] == 2
    assert preview["importable"] is True
    assert preview["warnings"] == []
    assert preview["preview_id"]
    expires_at = datetime.fromisoformat(
        preview["expires_at"].replace("Z", "+00:00")
    )
    expected_min = datetime.now(UTC) + timedelta(minutes=20)
    expected_max = datetime.now(UTC) + timedelta(minutes=40)
    assert expected_min <= expires_at <= expected_max

    _validate_meters(meters)
    assert [meter["metric"] for meter in meters] == ["operation_completed_count"]
    assert meters[0]["quantity"] == "1"
    assert meters[0]["unit"] == "call"

    # 校验原字节已暂存到租户目录，并持久化到 gateway_import_previews
    staging = (
        env.store.data_dir
        / "gateway_import_staging"
        / f"{preview['preview_id']}.bin"
    )
    assert staging.is_file()
    assert staging.read_bytes() == json_raw
    with env.store.connect() as db:
        row = db.execute(
            "SELECT * FROM gateway_import_previews WHERE preview_id = ?",
            (preview["preview_id"],),
        ).fetchone()
    assert row is not None
    assert row["space_id"] == env.space_id
    assert row["project_id"] == env.project_id
    assert row["transfer_id"] == "tr_json_1"
    assert row["content_sha256"] == sha256_hex(json_raw)
    assert int(row["byte_length"]) == len(json_raw)
    assert row["detected_format"] == "json"
    assert int(row["document_count"]) == 2
    assert int(row["importable"]) == 1
    assert row["raw_relpath"] == (
        f"gateway_import_staging/{preview['preview_id']}.bin"
    )

    # Markdown 识别：使用 Data DID 来源声明并校验摘要
    md_raw = _markdown_payload()
    md_request, md_attempt = _ids()
    md_client = MockGatewayClient(md_raw, "text/markdown")
    md_status, md_preview, md_meters = await op_import_preview(
        env.tenant_app,
        space=env.space,
        project_id=env.project_id,
        transfer_id="tr_md_1",
        request_id=md_request,
        attempt_id=md_attempt,
        raw_input={
            "source": {
                "kind": "data_did",
                "data_did": DATA_DID,
                "version": 3,
            },
            "filename": "notes.md",
        },
        gateway_client=md_client,
    )
    assert md_status == 200
    assert md_client.calls == [("tr_md_1", md_request)]
    assert md_preview["detected_format"] == "markdown"
    assert md_preview["document_count"] == 1
    assert md_preview["importable"] is True
    assert md_preview["content_sha256"] == sha256_hex(md_raw)
    _validate_meters(md_meters)
    with env.store.connect() as db:
        md_row = db.execute(
            "SELECT * FROM gateway_import_previews WHERE preview_id = ?",
            (md_preview["preview_id"],),
        ).fetchone()
    assert md_row is not None
    source = json.loads(md_row["source_json"])
    assert source == {"kind": "data_did", "data_did": DATA_DID, "version": 3}


async def test_import_preview_errors_and_binary(
    env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """预览校验项目归属、上游缺失、大小上限与未知二进制。"""
    request_id, attempt_id = _ids()
    await _expect_error(
        op_import_preview(
            env.tenant_app,
            space=env.space,
            project_id="p_outside",
            transfer_id="tr_1",
            request_id=request_id,
            attempt_id=attempt_id,
            raw_input={"source": {"kind": "transfer", "transfer_id": "tr_1"}},
            transfer_bytes=(b"{}", "application/json", sha256_hex(b"{}")),
        ),
        status=403,
        code="PROJECT_SCOPE_DENIED",
    )

    # 未配置 Gateway 客户端且无透传字节 -> 503 UPSTREAM_UNAVAILABLE
    request_id, attempt_id = _ids()
    await _expect_error(
        op_import_preview(
            env.tenant_app,
            space=env.space,
            project_id=env.project_id,
            transfer_id="tr_1",
            request_id=request_id,
            attempt_id=attempt_id,
            raw_input={"source": {"kind": "transfer", "transfer_id": "tr_1"}},
        ),
        status=503,
        code="UPSTREAM_UNAVAILABLE",
    )

    # 输入严格校验：未知字段 -> 422 VALIDATION_FAILED
    request_id, attempt_id = _ids()
    await _expect_error(
        op_import_preview(
            env.tenant_app,
            space=env.space,
            project_id=env.project_id,
            transfer_id="tr_1",
            request_id=request_id,
            attempt_id=attempt_id,
            raw_input={
                "source": {"kind": "transfer", "transfer_id": "tr_1"},
                "unexpected": True,
            },
            transfer_bytes=(b"{}", "application/json", sha256_hex(b"{}")),
        ),
        status=422,
        code="VALIDATION_FAILED",
    )

    # 未知二进制内容返回 importable=False 与告警
    request_id, attempt_id = _ids()
    raw_binary = b"\x00\x01\x02\x03\xff\xfe"
    status, preview, _ = await op_import_preview(
        env.tenant_app,
        space=env.space,
        project_id=env.project_id,
        transfer_id="tr_bin",
        request_id=request_id,
        attempt_id=attempt_id,
        raw_input={"source": {"kind": "transfer", "transfer_id": "tr_bin"}},
        transfer_bytes=(
            raw_binary,
            "application/octet-stream",
            sha256_hex(raw_binary),
        ),
    )
    assert status == 200
    assert preview["importable"] is False
    assert preview["detected_format"] == "binary"
    assert preview["warnings"]
    assert preview["warnings"][0]["code"] == "UNSUPPORTED_IMPORT_FORMAT"

    # 超过大小上限 -> 413 PAYLOAD_TOO_LARGE
    monkeypatch.setenv("MEMO_VAULT_MAX_IMPORT_BYTES", "10")
    oversized = b"x" * 11
    request_id, attempt_id = _ids()
    await _expect_error(
        op_import_preview(
            env.tenant_app,
            space=env.space,
            project_id=env.project_id,
            transfer_id="tr_big",
            request_id=request_id,
            attempt_id=attempt_id,
            raw_input={"source": {"kind": "transfer", "transfer_id": "tr_big"}},
            transfer_bytes=(oversized, "text/plain", sha256_hex(oversized)),
        ),
        status=413,
        code="PAYLOAD_TOO_LARGE",
    )


# --- import.create ---


async def test_import_create_from_preview_and_meters(env: SimpleNamespace) -> None:
    """基于 preview_id 返回 202 JobView 并上报字节与文档计量。"""
    _req, _att, preview, _ = await _create_preview(env)
    request_id, attempt_id = _ids()
    status, job, meters = await op_import_create(
        env.tenant_app,
        space=env.space,
        project_id=env.project_id,
        transfer_id="tr_flow_1",
        request_id=request_id,
        attempt_id=attempt_id,
        raw_input={
            "source": {"kind": "transfer", "transfer_id": "tr_flow_1"},
            "preview_id": preview["preview_id"],
            "extract": True,
        },
    )

    assert status == 202
    assert job["job_id"]
    assert job["request_id"] == request_id
    assert job["space_id"] == env.space_id
    assert job["project_id"] == env.project_id
    assert job["batch_id"]
    assert job["operation_id"] == "import.create"
    assert job["status"] == "accepted"
    assert job["progress"] == {"processed": 0, "total": 2}
    assert job["candidate_count"] == 0
    assert job["receipt_id"] is None
    assert job["error"] is None
    assert job["created_at"] == job["updated_at"]

    _validate_meters(meters)
    by_metric = {meter["metric"]: meter for meter in meters}
    assert set(by_metric) == {
        "accepted_record_count",
        "ingested_bytes",
        "document_count",
    }
    raw_json = _json_payload()
    assert by_metric["accepted_record_count"]["quantity"] == "1"
    assert by_metric["accepted_record_count"]["unit"] == "record"
    assert by_metric["ingested_bytes"]["quantity"] == str(len(raw_json))
    assert by_metric["ingested_bytes"]["unit"] == "byte"
    assert by_metric["document_count"]["quantity"] == "2"
    assert by_metric["document_count"]["unit"] == "document"

    # gateway_jobs 与 import_batches 均已持久化
    with env.store.connect() as db:
        job_row = db.execute(
            "SELECT * FROM gateway_jobs WHERE job_id = ?", (job["job_id"],)
        ).fetchone()
        batch_row = db.execute(
            "SELECT * FROM import_batches WHERE id = ?", (job["batch_id"],)
        ).fetchone()
    assert job_row is not None
    assert job_row["request_id"] == request_id
    assert job_row["batch_id"] == job["batch_id"]
    assert job_row["operation_id"] == "import.create"
    assert job_row["status"] == "accepted"
    assert int(job_row["processed"]) == 0
    assert int(job_row["total"]) == 2
    assert int(job_row["extract_flag"]) == 1
    assert job_row["preview_id"] == preview["preview_id"]
    assert int(job_row["retryable"]) == 1
    source = json.loads(job_row["source_json"])
    assert source == {"kind": "transfer", "transfer_id": "tr_flow_1"}
    assert batch_row is not None
    assert batch_row["file_sha256"] == sha256_hex(raw_json)
    assert int(batch_row["file_size"]) == len(raw_json)
    assert batch_row["project_id"] == env.project_id
    assert batch_row["original_filename"] == "chat.json"
    assert batch_row["status"] == "archived"
    assert batch_row["extraction_status"] == "not_started"
    archived = env.store.data_dir / batch_row["raw_relpath"]
    assert archived.is_file()
    assert archived.read_bytes() == raw_json


async def test_import_create_without_preview_uses_transfer_bytes(
    env: SimpleNamespace,
) -> None:
    """未提供 preview_id 时基于透传字节识别格式并创建任务。"""
    raw_md = _markdown_payload()
    request_id, attempt_id = _ids()
    status, job, meters = await op_import_create(
        env.tenant_app,
        space=env.space,
        project_id=env.project_id,
        transfer_id="tr_md_direct",
        request_id=request_id,
        attempt_id=attempt_id,
        raw_input={
            "source": {"kind": "transfer", "transfer_id": "tr_md_direct"}
        },
        transfer_bytes=(raw_md, "text/markdown", sha256_hex(raw_md)),
    )
    assert status == 202
    assert job["status"] == "accepted"
    assert job["progress"] == {"processed": 0, "total": 1}
    _validate_meters(meters)
    by_metric = {meter["metric"]: meter for meter in meters}
    assert by_metric["ingested_bytes"]["quantity"] == str(len(raw_md))
    assert by_metric["document_count"]["quantity"] == "1"
    with env.store.connect() as db:
        batch_row = db.execute(
            "SELECT * FROM import_batches WHERE id = ?", (job["batch_id"],)
        ).fetchone()
    assert batch_row is not None
    assert batch_row["original_filename"] == "upload.md"
    assert int(batch_row["file_size"]) == len(raw_md)


async def test_import_create_preview_errors(env: SimpleNamespace) -> None:
    """过期预览 409、内容变更 409、不可导入格式 422。"""
    _req, _att, preview, _ = await _create_preview(env)

    # 过期预览 -> 409 PREVIEW_EXPIRED
    with env.store.connect() as db:
        db.execute(
            """UPDATE gateway_import_previews SET expires_at = ?
               WHERE preview_id = ?""",
            ("2000-01-01T00:00:00Z", preview["preview_id"]),
        )
    request_id, attempt_id = _ids()
    await _expect_error(
        op_import_create(
            env.tenant_app,
            space=env.space,
            project_id=env.project_id,
            transfer_id="tr_flow_1",
            request_id=request_id,
            attempt_id=attempt_id,
            raw_input={
                "source": {"kind": "transfer", "transfer_id": "tr_flow_1"},
                "preview_id": preview["preview_id"],
            },
            transfer_bytes=(
                _json_payload(),
                "application/json",
                sha256_hex(_json_payload()),
            ),
        ),
        status=409,
        code="PREVIEW_EXPIRED",
    )

    # 重新生成预览后校验内容变更 -> 409 PREVIEW_CONTENT_CHANGED
    _req2, _att2, fresh_preview, _ = await _create_preview(
        env, transfer_id="tr_flow_2"
    )
    changed = b'{"messages":[{"role":"user","content":"changed"}]}'
    request_id, attempt_id = _ids()
    await _expect_error(
        op_import_create(
            env.tenant_app,
            space=env.space,
            project_id=env.project_id,
            transfer_id="tr_flow_2",
            request_id=request_id,
            attempt_id=attempt_id,
            raw_input={
                "source": {"kind": "transfer", "transfer_id": "tr_flow_2"},
                "preview_id": fresh_preview["preview_id"],
            },
            transfer_bytes=(changed, "application/json", sha256_hex(changed)),
        ),
        status=409,
        code="PREVIEW_CONTENT_CHANGED",
    )

    # 即使透传的摘要头是旧摘要，只要字节摘要变化同样返回内容变更
    request_id, attempt_id = _ids()
    await _expect_error(
        op_import_create(
            env.tenant_app,
            space=env.space,
            project_id=env.project_id,
            transfer_id="tr_flow_2",
            request_id=request_id,
            attempt_id=attempt_id,
            raw_input={
                "source": {"kind": "transfer", "transfer_id": "tr_flow_2"},
                "preview_id": fresh_preview["preview_id"],
            },
            transfer_bytes=(
                changed,
                "application/json",
                fresh_preview["content_sha256"],
            ),
        ),
        status=409,
        code="PREVIEW_CONTENT_CHANGED",
    )

    # 不可导入预览 -> 422 IMPORT_NOT_SUPPORTED
    binary = b"\x00\x01\x02\xff"
    request_id, attempt_id = _ids()
    _st, bin_preview, _ = await op_import_preview(
        env.tenant_app,
        space=env.space,
        project_id=env.project_id,
        transfer_id="tr_bin",
        request_id=request_id,
        attempt_id=attempt_id,
        raw_input={
            "source": {"kind": "transfer", "transfer_id": "tr_bin"}
        },
        transfer_bytes=(
            binary,
            "application/octet-stream",
            sha256_hex(binary),
        ),
    )
    assert bin_preview["importable"] is False
    request_id, attempt_id = _ids()
    await _expect_error(
        op_import_create(
            env.tenant_app,
            space=env.space,
            project_id=env.project_id,
            transfer_id="tr_bin",
            request_id=request_id,
            attempt_id=attempt_id,
            raw_input={
                "source": {"kind": "transfer", "transfer_id": "tr_bin"},
                "preview_id": bin_preview["preview_id"],
            },
        ),
        status=422,
        code="IMPORT_NOT_SUPPORTED",
    )

    # 预览属于其他项目范围 -> 403 PROJECT_SCOPE_DENIED
    request_id, attempt_id = _ids()
    other_space = dict(env.space, space_id="vs_other", project_ids=["p_other"])
    preview_scope_status, scope_preview, _ = await op_import_preview(
        env.tenant_app,
        space=env.space,
        project_id=env.project_id,
        transfer_id="tr_scope",
        request_id=request_id,
        attempt_id=attempt_id,
        raw_input={
            "source": {"kind": "transfer", "transfer_id": "tr_scope"}
        },
        transfer_bytes=(
            _json_payload(),
            "application/json",
            sha256_hex(_json_payload()),
        ),
    )
    assert preview_scope_status == 200
    request_id, attempt_id = _ids()
    await _expect_error(
        op_import_create(
            env.tenant_app,
            space=other_space,
            project_id="p_other",
            transfer_id="tr_scope",
            request_id=request_id,
            attempt_id=attempt_id,
            raw_input={
                "source": {"kind": "transfer", "transfer_id": "tr_scope"},
                "preview_id": scope_preview["preview_id"],
            },
        ),
        status=403,
        code="PROJECT_SCOPE_DENIED",
    )


# --- job.status ---


async def test_job_status_query_and_access_control(env: SimpleNamespace) -> None:
    """正常查询、跨空间 403、不存在 404 以及 extract_ 前缀兼容。"""
    _req, _att, preview, _ = await _create_preview(env)
    create_request, create_attempt = _ids()
    _st, job, _ = await op_import_create(
        env.tenant_app,
        space=env.space,
        project_id=env.project_id,
        transfer_id="tr_flow_1",
        request_id=create_request,
        attempt_id=create_attempt,
        raw_input={
            "source": {"kind": "transfer", "transfer_id": "tr_flow_1"},
            "preview_id": preview["preview_id"],
        },
    )

    request_id, attempt_id = _ids()
    status, view, meters = await op_job_status(
        env.tenant_app,
        spaces=[env.space],
        job_id=job["job_id"],
        request_id=request_id,
        attempt_id=attempt_id,
    )
    assert status == 200
    assert view == job
    _validate_meters(meters)
    assert [meter["metric"] for meter in meters] == ["operation_completed_count"]
    assert meters[0]["quantity"] == "1"

    # 跨空间访问 -> 403 JOB_ACCESS_DENIED
    other_space = dict(env.space, space_id="vs_other_space", project_ids=["p_x"])
    request_id, attempt_id = _ids()
    await _expect_error(
        op_job_status(
            env.tenant_app,
            spaces=[other_space],
            job_id=job["job_id"],
            request_id=request_id,
            attempt_id=attempt_id,
        ),
        status=403,
        code="JOB_ACCESS_DENIED",
    )

    # 不存在 -> 404 JOB_NOT_FOUND
    request_id, attempt_id = _ids()
    await _expect_error(
        op_job_status(
            env.tenant_app,
            spaces=[env.space],
            job_id="job_missing",
            request_id=request_id,
            attempt_id=attempt_id,
        ),
        status=404,
        code="JOB_NOT_FOUND",
    )

    # 兼容 extract_<batch_id> 任务（从 import_batches 还原）
    request_id, attempt_id = _ids()
    extract_job_id = f"extract_{job['batch_id']}"
    status, extract_view, extract_meters = await op_job_status(
        env.tenant_app,
        spaces=[env.space],
        job_id=extract_job_id,
        request_id=request_id,
        attempt_id=attempt_id,
    )
    assert status == 200
    assert extract_view["job_id"] == extract_job_id
    assert extract_view["batch_id"] == job["batch_id"]
    assert extract_view["operation_id"] == "capture.extract"
    assert extract_view["space_id"] == env.space_id
    assert extract_view["status"] == "accepted"
    assert extract_view["progress"] == {"processed": 0, "total": 2}
    _validate_meters(extract_meters)

    # 标记提取完成后状态映射为 succeeded
    with env.store.connect() as db:
        db.execute(
            "UPDATE import_batches SET extraction_status = 'extracted' WHERE id = ?",
            (job["batch_id"],),
        )
    request_id, attempt_id = _ids()
    status, extracted_view, _ = await op_job_status(
        env.tenant_app,
        spaces=[env.space],
        job_id=extract_job_id,
        request_id=request_id,
        attempt_id=attempt_id,
    )
    assert status == 200
    assert extracted_view["status"] == "succeeded"
    assert extracted_view["progress"] == {"processed": 2, "total": 2}


# --- job.cancel / job.retry ---


async def test_job_cancel_then_retry_restores_request_id(
    env: SimpleNamespace,
) -> None:
    """取消运行中任务保留进度，重试恢复原 request_id 返回 202。"""
    _req, _att, preview, _ = await _create_preview(env)
    original_request, create_attempt = _ids()
    _st, job, _ = await op_import_create(
        env.tenant_app,
        space=env.space,
        project_id=env.project_id,
        transfer_id="tr_flow_1",
        request_id=original_request,
        attempt_id=create_attempt,
        raw_input={
            "source": {"kind": "transfer", "transfer_id": "tr_flow_1"},
            "preview_id": preview["preview_id"],
        },
    )
    with env.store.connect() as db:
        db.execute(
            """UPDATE gateway_jobs
               SET status = 'running', processed = 3, total = 5
               WHERE job_id = ?""",
            (job["job_id"],),
        )

    # 取消运行中任务 -> 200 cancelled 且保留 processed=3
    cancel_request, cancel_attempt = _ids()
    status, cancelled, cancel_meters = await op_job_cancel(
        env.tenant_app,
        spaces=[env.space],
        job_id=job["job_id"],
        target_request_id=None,
        request_id=cancel_request,
        attempt_id=cancel_attempt,
        raw_input={"reason": "用户取消导入"},
    )
    assert status == 200
    assert cancelled["status"] == "cancelled"
    assert cancelled["progress"] == {"processed": 3, "total": 5}
    assert cancelled["request_id"] == original_request
    _validate_meters(cancel_meters)

    # 再次取消已终态任务 -> 200 幂等返回原视图
    request_id, attempt_id = _ids()
    status, cancelled_again, _ = await op_job_cancel(
        env.tenant_app,
        spaces=[env.space],
        job_id=job["job_id"],
        target_request_id=None,
        request_id=request_id,
        attempt_id=attempt_id,
        raw_input={},
    )
    assert status == 200
    assert cancelled_again == cancelled

    # 重试恢复原 request_id -> 202 accepted
    retry_request, retry_attempt = _ids()
    status, retried, retry_meters = await op_job_retry(
        env.tenant_app,
        spaces=[env.space],
        job_id=job["job_id"],
        target_request_id=None,
        request_id=retry_request,
        attempt_id=retry_attempt,
        raw_input={"reason": "重新执行导入"},
    )
    assert status == 202
    assert retried["status"] == "accepted"
    assert retried["request_id"] == original_request
    assert retried["error"] is None
    assert retried["progress"]["processed"] == 3
    assert retried["batch_id"] == job["batch_id"]
    _validate_meters(retry_meters)

    # 对已成功任务重试 -> 200 复用原视图与原 request_id
    with env.store.connect() as db:
        db.execute(
            """UPDATE gateway_jobs
               SET status = 'succeeded', receipt_id = 'receipt_1'
               WHERE job_id = ?""",
            (job["job_id"],),
        )
    new_target = str(uuid.uuid4())
    retry_request, retry_attempt = _ids()
    status, succeeded_view, succeeded_meters = await op_job_retry(
        env.tenant_app,
        spaces=[env.space],
        job_id=job["job_id"],
        target_request_id=new_target,
        request_id=retry_request,
        attempt_id=retry_attempt,
        raw_input={},
    )
    assert status == 200
    assert succeeded_view["status"] == "succeeded"
    assert succeeded_view["request_id"] == original_request
    assert succeeded_view["receipt_id"] == "receipt_1"
    _validate_meters(succeeded_meters)

    # 已终态任务取消 -> 200 返回原视图
    request_id, attempt_id = _ids()
    status, terminal_cancel, _ = await op_job_cancel(
        env.tenant_app,
        spaces=[env.space],
        job_id=job["job_id"],
        target_request_id=None,
        request_id=request_id,
        attempt_id=attempt_id,
        raw_input={},
    )
    assert status == 200
    assert terminal_cancel["status"] == "succeeded"
    assert terminal_cancel["receipt_id"] == "receipt_1"


async def test_job_retry_not_retryable_and_target_request(
    env: SimpleNamespace,
) -> None:
    """不可重试失败 409；提供 target_request_id 时恢复为指定请求 ID。"""
    _req, _att, preview, _ = await _create_preview(env)
    create_request, create_attempt = _ids()
    _st, job, _ = await op_import_create(
        env.tenant_app,
        space=env.space,
        project_id=env.project_id,
        transfer_id="tr_flow_1",
        request_id=create_request,
        attempt_id=create_attempt,
        raw_input={
            "source": {"kind": "transfer", "transfer_id": "tr_flow_1"},
            "preview_id": preview["preview_id"],
        },
    )

    # 运行中任务不可重试 -> 409 JOB_NOT_RETRYABLE
    with env.store.connect() as db:
        db.execute(
            "UPDATE gateway_jobs SET status = 'running' WHERE job_id = ?",
            (job["job_id"],),
        )
    request_id, attempt_id = _ids()
    await _expect_error(
        op_job_retry(
            env.tenant_app,
            spaces=[env.space],
            job_id=job["job_id"],
            target_request_id=None,
            request_id=request_id,
            attempt_id=attempt_id,
            raw_input={},
        ),
        status=409,
        code="JOB_NOT_RETRYABLE",
    )

    # 不可重试失败（retryable=0）-> 409 JOB_NOT_RETRYABLE
    with env.store.connect() as db:
        db.execute(
            """UPDATE gateway_jobs
               SET status = 'failed', retryable = 0, error_json = ?
               WHERE job_id = ?""",
            (
                json.dumps(
                    {
                        "code": "IMPORT_FAILED",
                        "message": "Import failed.",
                        "retryable": False,
                    }
                ),
                job["job_id"],
            ),
        )
    request_id, attempt_id = _ids()
    await _expect_error(
        op_job_retry(
            env.tenant_app,
            spaces=[env.space],
            job_id=job["job_id"],
            target_request_id=None,
            request_id=request_id,
            attempt_id=attempt_id,
            raw_input={},
        ),
        status=409,
        code="JOB_NOT_RETRYABLE",
    )

    # 可重试失败且提供 target_request_id -> 202 采用 target_request_id
    with env.store.connect() as db:
        db.execute(
            """UPDATE gateway_jobs
               SET status = 'failed', retryable = 1 WHERE job_id = ?""",
            (job["job_id"],),
        )
    target_request = str(uuid.uuid4())
    request_id, attempt_id = _ids()
    status, retried, _ = await op_job_retry(
        env.tenant_app,
        spaces=[env.space],
        job_id=job["job_id"],
        target_request_id=target_request,
        request_id=request_id,
        attempt_id=attempt_id,
        raw_input={"reason": "按原订单恢复"},
    )
    assert status == 202
    assert retried["status"] == "accepted"
    assert retried["request_id"] == target_request
    assert retried["error"] is None

    # cancel / retry 跨空间与不存在错误
    other_space = dict(env.space, space_id="vs_other_space", project_ids=["p_x"])
    request_id, attempt_id = _ids()
    await _expect_error(
        op_job_cancel(
            env.tenant_app,
            spaces=[other_space],
            job_id=job["job_id"],
            target_request_id=None,
            request_id=request_id,
            attempt_id=attempt_id,
            raw_input={},
        ),
        status=403,
        code="JOB_ACCESS_DENIED",
    )
    request_id, attempt_id = _ids()
    await _expect_error(
        op_job_retry(
            env.tenant_app,
            spaces=[env.space],
            job_id="job_missing",
            target_request_id=None,
            request_id=request_id,
            attempt_id=attempt_id,
            raw_input={},
        ),
        status=404,
        code="JOB_NOT_FOUND",
    )
    request_id, attempt_id = _ids()
    await _expect_error(
        op_job_cancel(
            env.tenant_app,
            spaces=[env.space],
            job_id="job_missing",
            target_request_id=None,
            request_id=request_id,
            attempt_id=attempt_id,
            raw_input={},
        ),
        status=404,
        code="JOB_NOT_FOUND",
    )

    # 控制输入严格校验：reason 超长 -> 422 VALIDATION_FAILED
    request_id, attempt_id = _ids()
    await _expect_error(
        op_job_cancel(
            env.tenant_app,
            spaces=[env.space],
            job_id=job["job_id"],
            target_request_id=None,
            request_id=request_id,
            attempt_id=attempt_id,
            raw_input={"reason": "x" * 501},
        ),
        status=422,
        code="VALIDATION_FAILED",
    )


def test_ensure_imports_jobs_schema_columns(tmp_path: Path) -> None:
    """增量表结构包含契约约定的全部字段。"""
    store = VaultStore(tmp_path / "schema-vault")
    store.initialize()
    ensure_imports_jobs_schema(store)
    ensure_imports_jobs_schema(store)
    with sqlite3.connect(store.database_path) as db:
        preview_columns = [
            str(row[1])
            for row in db.execute(
                "PRAGMA table_info(gateway_import_previews)"
            ).fetchall()
        ]
        job_columns = [
            str(row[1])
            for row in db.execute("PRAGMA table_info(gateway_jobs)").fetchall()
        ]
    assert preview_columns == [
        "preview_id",
        "space_id",
        "project_id",
        "transfer_id",
        "source_json",
        "filename",
        "media_type",
        "detected_format",
        "content_sha256",
        "byte_length",
        "document_count",
        "importable",
        "warnings_json",
        "raw_relpath",
        "expires_at",
        "created_at",
    ]
    assert job_columns == [
        "job_id",
        "request_id",
        "space_id",
        "project_id",
        "batch_id",
        "operation_id",
        "status",
        "processed",
        "total",
        "candidate_count",
        "receipt_id",
        "error_json",
        "source_json",
        "preview_id",
        "extract_flag",
        "retryable",
        "created_at",
        "updated_at",
    ]
    assert ops_imports_jobs.PREVIEW_TTL_SECONDS == 1800
