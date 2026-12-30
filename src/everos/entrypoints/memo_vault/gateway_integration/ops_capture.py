"""Gateway 插件采集与回执操作。

覆盖 capture.web / capture.conversation / capture.list / capture.status /
capture.extract 五个 operation_id。

本模块直接复用 MEMO Plugins 既有入库逻辑（Data Vault 独立 HTML 归档与 Agent Vault
UMIF/import_batches/normalized_messages 流程），并把异常统一映射为 Gateway 契约错误。
所有函数返回 ``(http_status, result_dict, meters)``，由分发器统一封装为标准回执。
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import os
import shutil
import uuid
from types import SimpleNamespace
from typing import Any, Literal
from urllib.parse import urlparse

from fastapi import FastAPI
from pydantic import Field, ValidationError

from everos.component.utils.datetime import get_utc_now
from everos.umif.package import write_package
from everos.umif.validator import validate_package

from ..import_contracts import ParsedImport, ParsedMessage
from ..imports import _content_hash, _timestamp_ms, convert_parsed_markdown
from ..routes.imports import start_extraction
from ..routes.plugin_ingest import (
    AGENT_PLUGIN_PARSER_VERSION,
    _canonical_snapshot_hash,
    _ensure_complete_html,
    _make_record_id,
)
from ..storage import VaultStore
from .canonical import canonical_sha256, utc_now_rfc3339
from .ops_artifacts import record_artifact_version
from .schemas import (
    CursorStr,
    DelegationClaims,
    GatewayContractError,
    StrictModel,
)

# 采集记录与 Gateway 原始请求的关联表（位于租户库；供 capture.list / capture.status
# 还原 gateway_request_id 与 space_id，不改动既有插件业务表结构）。
_CAPTURE_LINK_SCHEMA = """
CREATE TABLE IF NOT EXISTS gateway_capture_links (
    capture_request_id TEXT PRIMARY KEY,
    gateway_request_id TEXT NOT NULL,
    space_id TEXT NOT NULL,
    project_id TEXT NOT NULL,
    target_vault TEXT NOT NULL,
    created_at TEXT NOT NULL
);
"""


class CaptureListInput(StrictModel):
    """capture.list 的严格输入 Schema（拒绝未声明字段）。"""

    record_type: Literal["web_page", "agent_conversation"] | None = None
    cursor: CursorStr | None = None
    limit: int | None = Field(default=None, ge=1, le=200)


class _ExtractionRequest:
    """为复用 routes.imports.start_extraction 构造的最小请求代理。"""

    def __init__(self, app: FastAPI) -> None:
        self.app = app
        self.state = SimpleNamespace()


def _store_of(tenant_app: FastAPI) -> VaultStore:
    """取出租户应用绑定的 VaultStore。"""
    store = getattr(tenant_app.state, "vault_store", None)
    if store is None:
        raise GatewayContractError(
            status_code=503,
            code="STORAGE_UNAVAILABLE",
            message="Tenant Vault store is not initialized.",
            retryable=True,
        )
    return store


def _meter(
    request_id: str, attempt_id: str, metric: str, unit: str, quantity: str
) -> dict[str, str]:
    """构造契约标准产品计量事件（MeterEvent 全字段）。"""
    return {
        "meter_event_id": f"me_{request_id}_{metric}"[:128],
        "attempt_id": attempt_id,
        "metric": metric,
        "unit": unit,
        "quantity": str(quantity),
        "measurement": "actual",
        "source": "vault",
        "observed_at": utc_now_rfc3339(),
    }


def _encode_cursor(offset: int, binding: str) -> str:
    """编码不透明分页游标（与查询筛选项绑定）。"""
    raw = json.dumps({"o": offset, "b": binding}, separators=(",", ":")).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _decode_cursor(cursor: str | None, binding: str, request_id: str) -> int:
    """解码分页游标；无效或与当前查询不匹配时返回 409 CURSOR_INVALID。"""
    if cursor is None:
        return 0
    try:
        padded = cursor + "=" * (-len(cursor) % 4)
        payload = json.loads(
            base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8")
        )
        if not isinstance(payload, dict) or payload.get("b") != binding:
            raise ValueError("cursor binding mismatch")
        offset = int(payload["o"])
        if offset < 0:
            raise ValueError("negative offset")
        return offset
    except Exception as exc:
        raise GatewayContractError(
            status_code=409,
            code="CURSOR_INVALID",
            message="Pagination cursor is invalid or does not match current query.",
            request_id=request_id,
        ) from exc


def _parse_input(
    model_cls: type[Any], raw_input: dict[str, Any], request_id: str
) -> Any:
    """严格校验操作输入并映射为 422 VALIDATION_FAILED。"""
    try:
        return model_cls.model_validate(raw_input)
    except ValidationError as exc:
        field_errors = [
            {
                "field": ".".join(str(p) for p in err.get("loc", ())),
                "code": str(err.get("type", "validation_error")),
                "message": str(err.get("msg", "Invalid field")),
            }
            for err in exc.errors()
        ]
        raise GatewayContractError(
            status_code=422,
            code="VALIDATION_FAILED",
            message="Operation input failed schema validation.",
            request_id=request_id,
            field_errors=field_errors,
        ) from exc


def _require_space_project(
    space: dict[str, Any], project_id: str, request_id: str, *, store: VaultStore
) -> None:
    """校验项目属于当前记忆空间且真实存在。"""
    if project_id not in {str(pid) for pid in (space.get("project_ids") or [])}:
        raise GatewayContractError(
            status_code=403,
            code="PROJECT_SCOPE_DENIED",
            message="project_id is outside the memory space scope.",
            request_id=request_id,
        )
    if not store.has_project(project_id):
        raise GatewayContractError(
            status_code=404,
            code="PROJECT_NOT_FOUND",
            message="Target project does not exist.",
            request_id=request_id,
        )


def _extract_payload(
    raw_input: dict[str, Any], expected_type: str, request_id: str
) -> dict[str, Any]:
    """校验信封仅含 payload，并按既有 Plugin 约定校验公共字段。"""
    if (
        not isinstance(raw_input, dict)
        or set(raw_input.keys()) != {"payload"}
        or not isinstance(raw_input.get("payload"), dict)
    ):
        raise GatewayContractError(
            status_code=422,
            code="INVALID_ARGUMENTS",
            message="Capture input must contain only a 'payload' object.",
            request_id=request_id,
        )
    payload: dict[str, Any] = raw_input["payload"]
    if payload.get("schema_version") != "memo-plugins.capture/1":
        raise GatewayContractError(
            status_code=422,
            code="INVALID_SCHEMA_VERSION",
            message="Unsupported schema_version.",
            request_id=request_id,
        )
    record_type = payload.get("record_type")
    if record_type != expected_type:
        raise GatewayContractError(
            status_code=422,
            code="RECORD_TYPE_MISMATCH",
            message=(
                f"Operation only accepts record_type={expected_type!r}, "
                f"got {record_type!r}."
            ),
            request_id=request_id,
        )
    capture_request_id = str(payload.get("request_id") or "").strip()
    if not capture_request_id or len(capture_request_id) > 128:
        raise GatewayContractError(
            status_code=422,
            code="INVALID_REQUEST_ID",
            message="A valid payload request_id (1-128 chars) is required.",
            request_id=request_id,
        )
    source = payload.get("source")
    if not isinstance(source, dict):
        raise GatewayContractError(
            status_code=422,
            code="INVALID_SOURCE",
            message="source.url is required.",
            request_id=request_id,
        )
    source_url = str(source.get("url") or "").strip()
    parsed = urlparse(source_url)
    if (
        not source_url
        or len(source_url) > 2048
        or parsed.scheme not in {"http", "https"}
        or not parsed.netloc
    ):
        raise GatewayContractError(
            status_code=422,
            code="INVALID_SOURCE",
            message="source.url must be a valid http(s) URL.",
            request_id=request_id,
        )
    return payload


def _title_of(source: dict[str, Any], source_url: str) -> str:
    """按既有 Plugin 规则推导标题。"""
    title = (
        source.get("title")
        or source.get("domain")
        or source.get("platform")
        or source_url
    )
    return str(title).strip()


def _ensure_capture_link_table(store: VaultStore) -> None:
    """惰性创建 Gateway 采集关联表。"""
    with store.connect() as connection:
        connection.execute(_CAPTURE_LINK_SCHEMA)


def _save_capture_link(
    connection: Any,
    *,
    capture_request_id: str,
    gateway_request_id: str,
    space_id: str,
    project_id: str,
    target_vault: str,
    created_at: str,
) -> None:
    """在当前事务内记录采集 ID 与 Gateway 请求 / 空间的关联（首次写入保留原值）。"""
    connection.execute(
        """INSERT OR IGNORE INTO gateway_capture_links
           (capture_request_id, gateway_request_id, space_id, project_id,
            target_vault, created_at)
           VALUES (?, ?, ?, ?, ?, ?)""",
        (
            capture_request_id,
            gateway_request_id,
            space_id,
            project_id,
            target_vault,
            created_at,
        ),
    )


def _get_capture_link(
    store: VaultStore, capture_request_id: str
) -> dict[str, Any] | None:
    """读取采集 ID 的 Gateway 关联记录。"""
    _ensure_capture_link_table(store)
    with store.connect() as connection:
        row = connection.execute(
            """SELECT capture_request_id, gateway_request_id, space_id,
                      project_id, target_vault
               FROM gateway_capture_links WHERE capture_request_id = ?""",
            (capture_request_id,),
        ).fetchone()
    return dict(row) if row is not None else None


def _format_data_vault_delivery(
    row: Any,
    *,
    space_id: str,
    gateway_request_id: str,
    idempotent_replay: bool,
) -> dict[str, Any]:
    """把 Data Vault 记录转换为标准 CaptureDelivery。"""
    return {
        "capture_request_id": row["request_id"],
        "gateway_request_id": gateway_request_id,
        "record_id": row["record_id"],
        "batch_id": None,
        "space_id": space_id,
        "project_id": row["project_id"],
        "target_vault": "data_vault",
        "record_type": "web_page",
        "storage_format": "html",
        "title": row["title"],
        "source_url": row["source_url"],
        "unit_count": int(row["unit_count"]),
        "status": "archived",
        "extraction_status": "not_applicable",
        "candidate_count": 0,
        "supports_memory_extraction": False,
        "artifact_id": None,
        "artifact_version": "v1",
        "content_sha256": str(row["html_sha256"] or ""),
        "idempotent_replay": idempotent_replay,
        "archived_at": row["created_at"],
        "job_id": None,
        "error_code": None,
        "error_message": None,
    }


def _format_agent_delivery(
    store: VaultStore,
    row: Any,
    *,
    space_id: str,
    gateway_request_id: str,
    idempotent_replay: bool,
) -> dict[str, Any]:
    """把 Agent Vault 投递记录转换为标准 CaptureDelivery（含批次提取状态）。"""
    with store.connect() as connection:
        batch = connection.execute(
            """SELECT status, extraction_status, archived_at, error_code,
                      error_message, file_sha256
               FROM import_batches WHERE id = ?""",
            (row["batch_id"],),
        ).fetchone()
        candidate_count = connection.execute(
            "SELECT COUNT(*) FROM candidates WHERE batch_id = ?",
            (row["batch_id"],),
        ).fetchone()[0]
    return {
        "capture_request_id": row["request_id"],
        "gateway_request_id": gateway_request_id,
        "record_id": row["record_id"],
        "batch_id": row["batch_id"],
        "space_id": space_id,
        "project_id": row["project_id"],
        "target_vault": "agent_vault",
        "record_type": "agent_conversation",
        "storage_format": "umif",
        "title": row["title"],
        "source_url": row["source_url"],
        "unit_count": int(row["unit_count"]),
        "status": (str(batch["status"]) if batch and batch["status"] else "archived"),
        "extraction_status": (
            str(batch["extraction_status"])
            if batch and batch["extraction_status"]
            else "not_started"
        ),
        "candidate_count": int(candidate_count),
        "supports_memory_extraction": True,
        "artifact_id": None,
        "artifact_version": "v1",
        "content_sha256": (
            str(batch["file_sha256"]) if batch and batch["file_sha256"] else ""
        ),
        "idempotent_replay": idempotent_replay,
        "archived_at": (
            batch["archived_at"]
            if batch and batch["archived_at"]
            else row["created_at"]
        ),
        "job_id": None,
        "error_code": batch["error_code"] if batch else None,
        "error_message": batch["error_message"] if batch else None,
    }


def _to_rfc3339(value: Any) -> str:
    """把 SQLite 默认时间格式或 ISO 时间统一为 UTC RFC 3339 字符串。"""
    text = str(value or "").strip()
    if not text:
        return utc_now_rfc3339()
    if " " in text and "T" not in text:
        return text.replace(" ", "T") + "Z"
    if text.endswith("+00:00"):
        return text[:-6] + "Z"
    return text


_ARTIFACT_VERSION_ID = "v1"


def _ensure_web_capture_artifact(
    store: VaultStore,
    row: Any,
    *,
    space_id: str,
    project_id: str,
    raw_bytes: bytes | None = None,
) -> dict[str, Any]:
    """为 Data Vault 网页归档记录不可变原件版本（幂等且不覆盖 Data DID）。"""
    if raw_bytes is None:
        raw_bytes = (store.data_dir / str(row["html_relpath"] or "")).read_bytes()
    return record_artifact_version(
        store,
        artifact_id=str(row["record_id"]),
        version_id=_ARTIFACT_VERSION_ID,
        space_id=space_id,
        project_id=project_id,
        kind="web_page",
        name=(str(row["title"] or "").strip() or "page.html")[:240],
        media_type="text/html",
        raw_bytes=raw_bytes,
        source_kind="plugin_capture",
        source_ref_id=str(row["request_id"]),
        source_uri=str(row["source_url"] or ""),
    )


def _ensure_conversation_capture_artifact(
    store: VaultStore,
    row: Any,
    *,
    space_id: str,
    project_id: str,
    raw_bytes: bytes | None = None,
) -> dict[str, Any]:
    """为 Agent Vault 对话投递记录不可变原件版本（幂等且不覆盖 Data DID）。"""
    if raw_bytes is None:
        with store.connect() as connection:
            batch = connection.execute(
                "SELECT raw_relpath FROM import_batches WHERE id = ?",
                (row["batch_id"],),
            ).fetchone()
        rel_raw = str(batch["raw_relpath"] or "") if batch else ""
        raw_bytes = (store.data_dir / rel_raw).read_bytes()
    return record_artifact_version(
        store,
        artifact_id=str(row["record_id"]),
        version_id=_ARTIFACT_VERSION_ID,
        space_id=space_id,
        project_id=project_id,
        kind="conversation",
        name=(str(row["title"] or "").strip() or "plugin-conversation.json")[
            :240
        ],
        media_type="application/json",
        raw_bytes=raw_bytes,
        source_kind="plugin_capture",
        source_ref_id=str(row["request_id"]),
        source_uri=str(row["source_url"] or ""),
    )


async def op_capture_web(
    tenant_app: FastAPI,
    *,
    space: dict[str, Any],
    project_id: str,
    claims: DelegationClaims,
    request_id: str,
    attempt_id: str,
    raw_input: dict[str, Any],
) -> tuple[int, dict[str, Any], list[dict[str, Any]]]:
    """capture.web：把网页快照归档为 Data Vault 独立 HTML 记录。"""
    store = _store_of(tenant_app)
    _require_space_project(space, project_id, request_id, store=store)
    payload = _extract_payload(raw_input, "web_page", request_id)
    blocks = payload.get("blocks")
    if not isinstance(blocks, list) or not blocks:
        raise GatewayContractError(
            status_code=422,
            code="EMPTY_PAYLOAD",
            message="blocks must be a non-empty list.",
            request_id=request_id,
        )
    capture_request_id = str(payload["request_id"]).strip()
    source = payload["source"]
    source_url = str(source["url"]).strip()
    title = _title_of(source, source_url)
    snapshot_sha256 = _canonical_snapshot_hash(payload)

    # 1. 幂等复用与跨 Vault 冲突检查（与 plugin_ingest 保持一致）
    with store.connect() as connection:
        existing_agent = connection.execute(
            "SELECT 1 FROM agent_vault_deliveries WHERE request_id = ?",
            (capture_request_id,),
        ).fetchone()
        if existing_agent is not None:
            raise GatewayContractError(
                status_code=409,
                code="IDEMPOTENCY_CONFLICT",
                message="request_id was already used in Agent Vault.",
                request_id=request_id,
            )
        existing = connection.execute(
            "SELECT * FROM data_vault_records WHERE request_id = ?",
            (capture_request_id,),
        ).fetchone()
    if existing is not None:
        if (
            existing["project_id"] != project_id
            or existing["snapshot_sha256"] != snapshot_sha256
        ):
            raise GatewayContractError(
                status_code=409,
                code="IDEMPOTENCY_CONFLICT",
                message=(
                    "request_id was already used for a different snapshot or project."
                ),
                request_id=request_id,
            )
        link = _get_capture_link(store, capture_request_id)
        delivery = _format_data_vault_delivery(
            existing,
            space_id=str(link["space_id"]) if link else str(space["space_id"]),
            gateway_request_id=(
                str(link["gateway_request_id"]) if link else request_id
            ),
            idempotent_replay=True,
        )
        _ensure_web_capture_artifact(
            store,
            existing,
            space_id=delivery["space_id"],
            project_id=project_id,
        )
        return (
            200,
            delivery,
            [_meter(request_id, attempt_id, "operation_completed_count", "call", "1")],
        )

    # 2. 新记录：复用完整 HTML 归档存储
    html_doc = _ensure_complete_html(payload)
    html_bytes = html_doc.encode("utf-8")
    html_sha256 = hashlib.sha256(html_bytes).hexdigest()
    payload_bytes = json.dumps(
        payload, ensure_ascii=False, indent=2, sort_keys=True
    ).encode("utf-8")

    record_id = _make_record_id(f"{capture_request_id}:{uuid.uuid4().hex}")
    record_dir = store.data_vault_dir / record_id
    record_dir.mkdir(parents=True, exist_ok=False)
    html_file = record_dir / "page.html"
    payload_file = record_dir / "payload.json"
    created_at = get_utc_now().isoformat()
    capture = payload.get("capture") if isinstance(payload.get("capture"), dict) else {}
    unit_count = int(capture.get("selected_units") or len(blocks))

    _ensure_capture_link_table(store)
    try:
        tmp_html = record_dir / ".page.html.tmp"
        with tmp_html.open("xb") as handle:
            handle.write(html_bytes)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_html, html_file)

        tmp_json = record_dir / ".payload.json.tmp"
        with tmp_json.open("xb") as handle:
            handle.write(payload_bytes)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_json, payload_file)

        rel_html = str(html_file.relative_to(store.data_dir))
        rel_payload = str(payload_file.relative_to(store.data_dir))

        with store.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                """INSERT INTO data_vault_records
                   (request_id, record_id, project_id, snapshot_sha256, title,
                    source_url, domain, capture_mode, capture_scope, unit_count,
                    html_relpath, html_sha256, html_bytes, payload_relpath,
                    captured_at, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    capture_request_id,
                    record_id,
                    project_id,
                    snapshot_sha256,
                    title,
                    source_url,
                    str(source.get("domain") or ""),
                    str(capture.get("mode") or "page"),
                    str(capture.get("scope") or ""),
                    unit_count,
                    rel_html,
                    html_sha256,
                    len(html_bytes),
                    rel_payload,
                    str(payload.get("captured_at") or created_at),
                    created_at,
                ),
            )
            _save_capture_link(
                connection,
                capture_request_id=capture_request_id,
                gateway_request_id=request_id,
                space_id=str(space["space_id"]),
                project_id=project_id,
                target_vault="data_vault",
                created_at=utc_now_rfc3339(),
            )
            row = connection.execute(
                "SELECT * FROM data_vault_records WHERE request_id = ?",
                (capture_request_id,),
            ).fetchone()
    except Exception:
        shutil.rmtree(record_dir, ignore_errors=True)
        raise

    assert row is not None
    byte_len = len(html_bytes)
    _ensure_web_capture_artifact(
        store,
        row,
        space_id=str(space["space_id"]),
        project_id=project_id,
        raw_bytes=html_bytes,
    )
    delivery = _format_data_vault_delivery(
        row,
        space_id=str(space["space_id"]),
        gateway_request_id=request_id,
        idempotent_replay=False,
    )
    return (
        201,
        delivery,
        [
            _meter(request_id, attempt_id, "accepted_record_count", "record", "1"),
            _meter(request_id, attempt_id, "ingested_bytes", "byte", str(byte_len)),
        ],
    )


async def op_capture_conversation(
    tenant_app: FastAPI,
    *,
    space: dict[str, Any],
    project_id: str,
    claims: DelegationClaims,
    request_id: str,
    attempt_id: str,
    raw_input: dict[str, Any],
) -> tuple[int, dict[str, Any], list[dict[str, Any]]]:
    """capture.conversation：把 AI 对话通过 UMIF 入库到 Agent Vault。"""
    store = _store_of(tenant_app)
    _require_space_project(space, project_id, request_id, store=store)
    payload = _extract_payload(raw_input, "agent_conversation", request_id)
    raw_messages = payload.get("messages")
    if not isinstance(raw_messages, list) or not raw_messages:
        raise GatewayContractError(
            status_code=422,
            code="EMPTY_PAYLOAD",
            message="messages must be a non-empty list.",
            request_id=request_id,
        )
    capture_request_id = str(payload["request_id"]).strip()
    source = payload["source"]
    source_url = str(source["url"]).strip()
    title = _title_of(source, source_url)
    snapshot_sha256 = _canonical_snapshot_hash(payload)

    with store.connect() as connection:
        existing_data = connection.execute(
            "SELECT 1 FROM data_vault_records WHERE request_id = ?",
            (capture_request_id,),
        ).fetchone()
        if existing_data is not None:
            raise GatewayContractError(
                status_code=409,
                code="IDEMPOTENCY_CONFLICT",
                message="request_id was already used in Data Vault.",
                request_id=request_id,
            )
        existing = connection.execute(
            "SELECT * FROM agent_vault_deliveries WHERE request_id = ?",
            (capture_request_id,),
        ).fetchone()
    if existing is not None:
        if (
            existing["project_id"] != project_id
            or existing["snapshot_sha256"] != snapshot_sha256
        ):
            raise GatewayContractError(
                status_code=409,
                code="IDEMPOTENCY_CONFLICT",
                message=(
                    "request_id was already used for a different snapshot or project."
                ),
                request_id=request_id,
            )
        link = _get_capture_link(store, capture_request_id)
        delivery = _format_agent_delivery(
            store,
            existing,
            space_id=str(link["space_id"]) if link else str(space["space_id"]),
            gateway_request_id=(
                str(link["gateway_request_id"]) if link else request_id
            ),
            idempotent_replay=True,
        )
        _ensure_conversation_capture_artifact(
            store,
            existing,
            space_id=delivery["space_id"],
            project_id=project_id,
        )
        return (
            200,
            delivery,
            [_meter(request_id, attempt_id, "operation_completed_count", "call", "1")],
        )

    # 新记录：复用 Agent Vault UMIF + import_batches + normalized_messages 流程
    batch_id = uuid.uuid4().hex
    try:
        ts_ms = _timestamp_ms(payload.get("captured_at"))
    except ValueError:
        ts_ms = None

    conv_id = str(source.get("conversation_id") or f"plugin-conv-{batch_id[:8]}")
    parsed_messages: list[ParsedMessage] = []
    seen_hashes: set[str] = set()
    duplicate_count = 0
    for index, item in enumerate(raw_messages):
        if not isinstance(item, dict):
            continue
        content = str(item.get("content") or "").strip()
        if not content:
            continue
        raw_role = str(item.get("role") or "user").lower()
        role = raw_role if raw_role in {"user", "assistant"} else "user"
        content_hash = _content_hash(content)
        is_duplicate = content_hash in seen_hashes
        seen_hashes.add(content_hash)
        duplicate_count += int(is_duplicate)
        source_id = str(
            item.get("source_message_id") or item.get("id") or f"m{index + 1}"
        )
        parsed_messages.append(
            ParsedMessage(
                conversation_id=conv_id,
                ordinal=len(parsed_messages),
                role=role,
                content=content,
                timestamp_ms=ts_ms,
                source_message_id=source_id,
                content_hash=content_hash,
                duplicate=is_duplicate,
                memory_input=True,
            )
        )
    if not parsed_messages:
        raise GatewayContractError(
            status_code=422,
            code="EMPTY_PAYLOAD",
            message="No non-empty messages in payload.",
            request_id=request_id,
        )

    parsed = ParsedImport(
        messages=tuple(parsed_messages),
        conversation_count=1,
        duplicate_message_count=duplicate_count,
        parser_version=AGENT_PLUGIN_PARSER_VERSION,
    )
    unit_count = int(
        (payload.get("capture") or {}).get("selected_units") or len(parsed_messages)
    )
    identity = store.get_identity()
    record_id = _make_record_id(batch_id)
    filename = "plugin-conversation.json"
    raw_bytes = json.dumps(
        payload, ensure_ascii=False, indent=2, sort_keys=True
    ).encode("utf-8")
    raw_file_hash = hashlib.sha256(raw_bytes).hexdigest()

    package = convert_parsed_markdown(parsed, project_id, source_identity=batch_id)
    validation = validate_package(package)
    if not validation.valid:
        raise GatewayContractError(
            status_code=422,
            code="UMIF_VALIDATION_FAILED",
            message=", ".join(validation.errors),
            request_id=request_id,
        )

    batch_dir = store.evidence_dir / batch_id
    batch_dir.mkdir(parents=True, exist_ok=False)
    target_file = batch_dir / filename
    umif_dir = batch_dir / "umif"
    archived_at = get_utc_now().isoformat()

    _ensure_capture_link_table(store)
    try:
        tmp_file = batch_dir / f".{filename}.tmp"
        with tmp_file.open("xb") as handle:
            handle.write(raw_bytes)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_file, target_file)
        write_package(package, umif_dir)

        rel_raw = str(target_file.relative_to(store.data_dir))
        rel_umif = str(umif_dir.relative_to(store.data_dir))

        with store.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                """INSERT INTO import_batches
                   (id, source_name, source_type, original_filename,
                    file_sha256, file_size, parser_version, namespace,
                    app_id, project_id, user_id, agent_id,
                    status, extraction_status, conversation_count, message_count,
                    duplicate_message_count, raw_relpath, archived_at,
                    umif_package_relpath, umif_package_id, umif_record_count,
                    umif_validation_json)
                   VALUES (?, ?, 'plugin_agent', ?, ?, ?, ?, ?, ?, ?, ?, ?, 'archived',
                           'not_started', ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    batch_id,
                    title[:120],
                    title[:120],
                    raw_file_hash,
                    len(raw_bytes),
                    AGENT_PLUGIN_PARSER_VERSION,
                    project_id,
                    identity["app_id"],
                    project_id,
                    identity["user_id"],
                    identity["agent_id"],
                    parsed.conversation_count,
                    len(parsed.messages),
                    parsed.duplicate_message_count,
                    rel_raw,
                    archived_at,
                    rel_umif,
                    package.manifest.package_id,
                    validation.record_count,
                    json.dumps(
                        {"errors": validation.errors, "warnings": validation.warnings}
                    ),
                ),
            )
            connection.execute(
                """INSERT INTO evidence_files
                   (id, batch_id, relative_path, sha256, media_type, original_name)
                   VALUES (?, ?, ?, ?, 'application/json', ?)""",
                (
                    uuid.uuid4().hex,
                    batch_id,
                    rel_raw,
                    raw_file_hash,
                    filename,
                ),
            )
            for record in (*package.principals, *package.sessions, *package.events):
                connection.execute(
                    """INSERT INTO umif_record_map
                       (batch_id, source_record_id, content_sha256, target_type, status)
                       VALUES (?, ?, ?, ?, 'archived')""",
                    (
                        batch_id,
                        record.record_id,
                        record.provenance["content_sha256"],
                        record.record_type,
                    ),
                )
            for message in parsed.messages:
                connection.execute(
                    """INSERT INTO normalized_messages
                       (id, batch_id, conversation_id, ordinal, role, content,
                        timestamp_ms, content_sha256, source_message_id,
                        is_duplicate, memory_input)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1)""",
                    (
                        uuid.uuid4().hex,
                        batch_id,
                        message.conversation_id,
                        message.ordinal,
                        message.role,
                        message.content,
                        message.timestamp_ms,
                        message.content_hash,
                        message.source_message_id,
                        int(message.duplicate),
                    ),
                )
            connection.execute(
                """INSERT INTO agent_vault_deliveries
                   (request_id, record_id, batch_id, project_id, snapshot_sha256,
                    platform, title, source_url, unit_count, payload_relpath,
                    created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    capture_request_id,
                    record_id,
                    batch_id,
                    project_id,
                    snapshot_sha256,
                    str(source.get("platform") or "chatgpt"),
                    title,
                    source_url,
                    unit_count,
                    rel_raw,
                    archived_at,
                ),
            )
            connection.execute(
                "INSERT INTO import_events (id, batch_id, event_type) "
                "VALUES (?, ?, 'archived')",
                (uuid.uuid4().hex, batch_id),
            )
            _save_capture_link(
                connection,
                capture_request_id=capture_request_id,
                gateway_request_id=request_id,
                space_id=str(space["space_id"]),
                project_id=project_id,
                target_vault="agent_vault",
                created_at=utc_now_rfc3339(),
            )
            row = connection.execute(
                "SELECT * FROM agent_vault_deliveries WHERE request_id = ?",
                (capture_request_id,),
            ).fetchone()
    except Exception:
        shutil.rmtree(batch_dir, ignore_errors=True)
        raise

    assert row is not None
    byte_len = len(raw_bytes)
    _ensure_conversation_capture_artifact(
        store,
        row,
        space_id=str(space["space_id"]),
        project_id=project_id,
        raw_bytes=raw_bytes,
    )
    delivery = _format_agent_delivery(
        store,
        row,
        space_id=str(space["space_id"]),
        gateway_request_id=request_id,
        idempotent_replay=False,
    )
    return (
        201,
        delivery,
        [
            _meter(request_id, attempt_id, "accepted_record_count", "record", "1"),
            _meter(request_id, attempt_id, "ingested_bytes", "byte", str(byte_len)),
            _meter(request_id, attempt_id, "document_count", "document", "1"),
        ],
    )


async def op_capture_list(
    tenant_app: FastAPI,
    *,
    spaces: list[dict[str, Any]],
    claims: DelegationClaims,
    request_id: str,
    attempt_id: str,
    raw_input: dict[str, Any],
    project_id: str | None = None,
) -> tuple[int, dict[str, Any], list[dict[str, Any]]]:
    """capture.list：按归档时间倒序返回空间/项目范围内的采集投递。"""
    store = _store_of(tenant_app)
    inp = _parse_input(CaptureListInput, raw_input, request_id)

    # 汇总允许访问的项目及其所属空间（同一所有者共享租户库）
    project_to_space: dict[str, str] = {}
    for item in spaces:
        space_id = str(item.get("space_id") or "")
        for pid in item.get("project_ids") or []:
            project_to_space[str(pid)] = space_id
    if not project_to_space:
        return (
            200,
            {"items": [], "next_cursor": None},
            [_meter(request_id, attempt_id, "operation_completed_count", "call", "1")],
        )
    if project_id is not None and project_id not in project_to_space:
        raise GatewayContractError(
            status_code=403,
            code="PROJECT_SCOPE_DENIED",
            message="project_id is outside the accessible memory spaces.",
            request_id=request_id,
        )

    allowed_projects = (
        [project_id] if project_id is not None else sorted(project_to_space.keys())
    )
    binding = canonical_sha256(
        {
            "op": "capture.list",
            "projects": allowed_projects,
            "space_ids": sorted({project_to_space[pid] for pid in allowed_projects}),
            "record_type": inp.record_type,
        }
    )
    offset = _decode_cursor(inp.cursor, binding, request_id)
    limit = inp.limit or 50

    _ensure_capture_link_table(store)
    links: dict[str, dict[str, Any]] = {}
    with store.connect() as connection:
        for link in connection.execute(
            """SELECT capture_request_id, gateway_request_id, space_id
               FROM gateway_capture_links"""
        ).fetchall():
            links[str(link["capture_request_id"])] = dict(link)

    placeholders = ",".join("?" for _ in allowed_projects)
    deliveries: list[dict[str, Any]] = []
    with store.connect() as connection:
        if inp.record_type in (None, "web_page"):
            rows = connection.execute(
                f"""SELECT * FROM data_vault_records
                    WHERE project_id IN ({placeholders})
                    ORDER BY created_at DESC, record_id DESC""",
                allowed_projects,
            ).fetchall()
            for row in rows:
                link = links.get(str(row["request_id"]))
                deliveries.append(
                    _format_data_vault_delivery(
                        row,
                        space_id=(
                            str(link["space_id"])
                            if link
                            else project_to_space[str(row["project_id"])]
                        ),
                        gateway_request_id=(
                            str(link["gateway_request_id"]) if link else request_id
                        ),
                        idempotent_replay=False,
                    )
                )
        if inp.record_type in (None, "agent_conversation"):
            rows = connection.execute(
                f"""SELECT * FROM agent_vault_deliveries
                    WHERE project_id IN ({placeholders})
                    ORDER BY created_at DESC, record_id DESC""",
                allowed_projects,
            ).fetchall()
            for row in rows:
                link = links.get(str(row["request_id"]))
                deliveries.append(
                    _format_agent_delivery(
                        store,
                        row,
                        space_id=(
                            str(link["space_id"])
                            if link
                            else project_to_space[str(row["project_id"])]
                        ),
                        gateway_request_id=(
                            str(link["gateway_request_id"]) if link else request_id
                        ),
                        idempotent_replay=False,
                    )
                )
    deliveries.sort(
        key=lambda item: (str(item.get("archived_at") or ""), str(item["record_id"])),
        reverse=True,
    )
    page_items = deliveries[offset : offset + limit]
    next_cursor = (
        _encode_cursor(offset + limit, binding)
        if (offset + limit) < len(deliveries)
        else None
    )
    return (
        200,
        {"items": page_items, "next_cursor": next_cursor},
        [_meter(request_id, attempt_id, "operation_completed_count", "call", "1")],
    )


def _resolve_lookup_space(
    space_lookup: dict[str, str], *, stored_space_id: str | None, project_id: str
) -> str | None:
    """从调用方提供的空间查找表解析所属空间。

    兼容 project_id -> space_id 与 space_id -> namespace 两种映射约定。
    """
    if not space_lookup:
        return None
    if project_id in space_lookup:
        return str(space_lookup[project_id])
    if stored_space_id:
        if stored_space_id in space_lookup:
            return stored_space_id
        if stored_space_id in space_lookup.values():
            return stored_space_id
    return None


async def op_capture_status(
    tenant_app: FastAPI,
    *,
    space_lookup: dict[str, str],
    claims: DelegationClaims,
    request_id: str,
    attempt_id: str,
    capture_request_id: str,
) -> tuple[int, dict[str, Any], list[dict[str, Any]]]:
    """capture.status：按租户与采集 ID 查询单条投递。"""
    if (
        not isinstance(capture_request_id, str)
        or not capture_request_id.strip()
        or len(capture_request_id.strip()) > 128
    ):
        raise GatewayContractError(
            status_code=422,
            code="INVALID_ARGUMENTS",
            message="capture_request_id must be 1-128 characters.",
            request_id=request_id,
        )
    lookup_id = capture_request_id.strip()
    store = _store_of(tenant_app)
    with store.connect() as connection:
        data_row = connection.execute(
            """SELECT * FROM data_vault_records
               WHERE request_id = ? OR record_id = ?""",
            (lookup_id, lookup_id),
        ).fetchone()
        agent_row = None
        if data_row is None:
            agent_row = connection.execute(
                """SELECT * FROM agent_vault_deliveries
                   WHERE request_id = ? OR record_id = ? OR batch_id = ?""",
                (lookup_id, lookup_id, lookup_id),
            ).fetchone()
    if data_row is None and agent_row is None:
        raise GatewayContractError(
            status_code=404,
            code="DELIVERY_NOT_FOUND",
            message="Delivery record not found.",
            request_id=request_id,
        )
    target_row = data_row if data_row is not None else agent_row
    assert target_row is not None
    link = _get_capture_link(store, str(target_row["request_id"]))
    stored_space_id = str(link["space_id"]) if link else None
    resolved_space_id = _resolve_lookup_space(
        space_lookup,
        stored_space_id=stored_space_id,
        project_id=str(target_row["project_id"]),
    )
    if resolved_space_id is None:
        raise GatewayContractError(
            status_code=403,
            code="PERMISSION_DENIED",
            message="Not authorized to read this capture delivery.",
            request_id=request_id,
        )
    gateway_request_id = str(link["gateway_request_id"]) if link else request_id
    if data_row is not None:
        delivery = _format_data_vault_delivery(
            data_row,
            space_id=resolved_space_id,
            gateway_request_id=gateway_request_id,
            idempotent_replay=False,
        )
    else:
        delivery = _format_agent_delivery(
            store,
            target_row,
            space_id=resolved_space_id,
            gateway_request_id=gateway_request_id,
            idempotent_replay=False,
        )
    return (
        200,
        delivery,
        [_meter(request_id, attempt_id, "operation_completed_count", "call", "1")],
    )


_JOB_STATUS_BY_EXTRACTION = {
    "not_started": "accepted",
    "queued": "accepted",
    "running": "running",
    "extracted": "succeeded",
    "failed": "failed",
    "cancelled": "cancelled",
}


async def op_capture_extract(
    tenant_app: FastAPI,
    *,
    space: dict[str, Any],
    claims: DelegationClaims,
    request_id: str,
    attempt_id: str,
    capture_request_id: str,
) -> tuple[int, dict[str, Any], list[dict[str, Any]]]:
    """capture.extract：为 Agent Vault 对话触发或复用异步候选提取任务。"""
    if (
        not isinstance(capture_request_id, str)
        or not capture_request_id.strip()
        or len(capture_request_id.strip()) > 128
    ):
        raise GatewayContractError(
            status_code=422,
            code="INVALID_ARGUMENTS",
            message="capture_request_id must be 1-128 characters.",
            request_id=request_id,
        )
    lookup_id = capture_request_id.strip()
    store = _store_of(tenant_app)
    space_projects = {str(pid) for pid in (space.get("project_ids") or [])}

    with store.connect() as connection:
        data_row = connection.execute(
            """SELECT * FROM data_vault_records
               WHERE request_id = ? OR record_id = ?""",
            (lookup_id, lookup_id),
        ).fetchone()
        if data_row is not None:
            if str(data_row["project_id"]) not in space_projects:
                raise GatewayContractError(
                    status_code=404,
                    code="DELIVERY_NOT_FOUND",
                    message="Delivery record not found in this space.",
                    request_id=request_id,
                )
            raise GatewayContractError(
                status_code=422,
                code="EXTRACTION_NOT_SUPPORTED_FOR_DATA_VAULT",
                message=(
                    "Data Vault stores standalone HTML and does not run "
                    "memory extraction."
                ),
                request_id=request_id,
            )
        row = connection.execute(
            """SELECT * FROM agent_vault_deliveries
               WHERE request_id = ? OR record_id = ? OR batch_id = ?""",
            (lookup_id, lookup_id, lookup_id),
        ).fetchone()
    if row is None or str(row["project_id"]) not in space_projects:
        raise GatewayContractError(
            status_code=404,
            code="DELIVERY_NOT_FOUND",
            message="Agent Vault delivery record not found.",
            request_id=request_id,
        )
    batch_id = str(row["batch_id"])
    with store.connect() as connection:
        batch = connection.execute(
            "SELECT * FROM import_batches WHERE id = ?", (batch_id,)
        ).fetchone()
    if batch is None:
        raise GatewayContractError(
            status_code=404,
            code="IMPORT_BATCH_NOT_FOUND",
            message="Linked import batch was not found.",
            request_id=request_id,
        )

    # 仅在未运行/未排队/未提取时触发后台任务；已存在任务直接复用原状态
    if str(batch["extraction_status"]) not in {"running", "queued", "extracted"}:
        if not hasattr(tenant_app.state, "extraction_semaphore"):
            tenant_app.state.extraction_semaphore = asyncio.Semaphore(1)
        if not hasattr(tenant_app.state, "extraction_tasks"):
            tenant_app.state.extraction_tasks = set()
        await start_extraction(batch_id, _ExtractionRequest(tenant_app))
        with store.connect() as connection:
            batch = connection.execute(
                "SELECT * FROM import_batches WHERE id = ?", (batch_id,)
            ).fetchone()
        if batch is None:
            raise GatewayContractError(
                status_code=404,
                code="IMPORT_BATCH_NOT_FOUND",
                message="Linked import batch was not found.",
                request_id=request_id,
            )

    legacy_status = str(batch["extraction_status"] or "not_started")
    job_status = _JOB_STATUS_BY_EXTRACTION.get(legacy_status, "accepted")
    with store.connect() as connection:
        candidate_count = connection.execute(
            "SELECT COUNT(*) FROM candidates WHERE batch_id = ?", (batch_id,)
        ).fetchone()[0]
    total = int(batch["message_count"] or 0)
    processed = total if legacy_status == "extracted" else 0
    error: dict[str, Any] | None = None
    if legacy_status == "failed":
        error = {
            "code": str(batch["error_code"] or "EXTRACTION_FAILED"),
            "message": str(batch["error_message"] or "Extraction failed."),
            "retryable": True,
        }
    job_view = {
        "job_id": batch_id,
        "request_id": request_id,
        "space_id": str(space["space_id"]),
        "project_id": str(row["project_id"]),
        "batch_id": batch_id,
        "operation_id": "capture.extract",
        "status": job_status,
        "progress": {"processed": processed, "total": total if total > 0 else None},
        "candidate_count": int(candidate_count),
        "receipt_id": None,
        "error": error,
        "created_at": _to_rfc3339(batch["created_at"]),
        "updated_at": utc_now_rfc3339(),
    }
    return (
        202,
        job_view,
        [_meter(request_id, attempt_id, "operation_completed_count", "call", "1")],
    )
