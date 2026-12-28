"""Gateway Agent Chat 会话、附件、消息与 SSE 流事件操作（chat.*）。

覆盖 chat.list / chat.create / chat.detail / chat.update / chat.delete /
chat.attachment / chat.message / chat.cancel 八个 operation_id。

会话与消息复用租户库既有 ``AgentChatStore``（agent_chat_sessions /
agent_chat_messages）与 ``parse_chat_attachment`` 解析能力；Gateway 侧增量
元数据保存在租户库 ``gateway_chat_*`` 表，SSE ``StreamEvent`` 直接写入根库
``gateway_stream_events``，以支撑 ``GET /requests/{request_id}/stream`` 与
``Last-Event-ID`` 断流续传。所有函数返回 ``(http_status, result_dict, meters)``。
"""

from __future__ import annotations

import base64
import json
import re
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from fastapi import FastAPI
from pydantic import Field, ValidationError

from ..agent_chat_attachments import (
    SUPPORTED_EXTENSIONS,
    AttachmentParseError,
    parse_chat_attachment,
)
from ..agent_chat_service import AgentChatStore
from ..storage import VaultStore
from .canonical import canonical_sha256, sha256_hex, utc_now_rfc3339
from .gateway_client import GatewayServiceClient, GatewayServiceError
from .schemas import (
    CursorStr,
    GatewayContractError,
    IdStr,
    RevisionInt,
    StrictModel,
)
from .store import GatewayIntegrationStore

# 模型推理子调用在 Gateway 服务目录中的默认服务与操作标识
MODEL_SUBCALL_SERVICE_ID = "model"
MODEL_SUBCALL_OPERATION_ID = "model.generate"
MAX_CHAT_ATTACHMENTS = 30
MAX_CHAT_IMAGES = 4

_CHAT_SCHEMA = """
CREATE TABLE IF NOT EXISTS gateway_chat_sessions (
    session_id TEXT PRIMARY KEY,
    space_id TEXT NOT NULL,
    project_id TEXT NOT NULL,
    revision INTEGER NOT NULL DEFAULT 1,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_gateway_chat_sessions_space
    ON gateway_chat_sessions(space_id, project_id, updated_at);

CREATE TABLE IF NOT EXISTS gateway_chat_attachments (
    attachment_id TEXT PRIMARY KEY,
    space_id TEXT NOT NULL,
    project_id TEXT NOT NULL,
    session_id TEXT,
    name TEXT NOT NULL,
    media_type TEXT NOT NULL,
    byte_length TEXT NOT NULL,
    content_sha256 TEXT NOT NULL,
    is_image INTEGER NOT NULL DEFAULT 0,
    parsed_json TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'ready',
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_gateway_chat_attachments_space
    ON gateway_chat_attachments(space_id, project_id);

CREATE TABLE IF NOT EXISTS gateway_chat_runs (
    message_id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL,
    request_id TEXT NOT NULL,
    status TEXT NOT NULL,
    model_id TEXT,
    child_request_ids_json TEXT NOT NULL DEFAULT '[]',
    attachment_ids_json TEXT NOT NULL DEFAULT '[]',
    content TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_gateway_chat_runs_session
    ON gateway_chat_runs(session_id, created_at);
"""

# 常见媒体类型到附件文件扩展名的映射（用于从 transfer 生成解析文件名）
_MEDIA_TYPE_EXTENSIONS = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/jpg": ".jpg",
    "image/webp": ".webp",
    "image/gif": ".gif",
    "text/plain": ".txt",
    "text/markdown": ".md",
    "text/csv": ".csv",
    "text/tab-separated-values": ".tsv",
    "text/html": ".html",
    "text/xml": ".xml",
    "application/xml": ".xml",
    "application/json": ".json",
    "application/pdf": ".pdf",
    (
        "application/vnd.openxmlformats-officedocument"
        ".wordprocessingml.document"
    ): ".docx",
}
_MEDIA_TYPE_RE = re.compile(
    r"^[A-Za-z0-9!#$&^_.+-]+/[A-Za-z0-9!#$&^_.+-]+(?:\s*;.*)?$"
)
_REPLY_KEYS = (
    "text",
    "content",
    "output_text",
    "reply",
    "reply_text",
    "answer",
    "message",
    "delta",
)
_AGENT_STATUS_MAP = {
    "completed": "succeeded",
    "pending": "running",
    "failed": "failed",
    "stopped": "cancelled",
    "cancelled": "cancelled",
    "accepted": "accepted",
    "running": "running",
    "succeeded": "succeeded",
    "partial": "partial",
}


class ChatListInput(StrictModel):
    """chat.list 查询与分页输入（严格拒绝未声明字段）。"""

    q: str | None = Field(default=None, max_length=200)
    cursor: CursorStr | None = None
    limit: int = Field(default=20, ge=1, le=100)


class ChatCreateInput(StrictModel):
    """chat.create 输入（space_id / project_id 走 resource，input 仅含 title）。"""

    title: str | None = Field(default=None, min_length=0, max_length=100)


class ChatDetailInput(StrictModel):
    """chat.detail 消息分页输入。"""

    cursor: CursorStr | None = None
    limit: int = Field(default=20, ge=1, le=100)


class ChatUpdateInput(StrictModel):
    """chat.update 乐观锁重命名输入。"""

    revision: RevisionInt
    title: str = Field(min_length=1, max_length=100)


class ChatRevisionInput(StrictModel):
    """chat.delete 版本校验输入。"""

    revision: RevisionInt


class ChatMessageInput(StrictModel):
    """chat.message 消息发送输入（附件最多 30 个，图片上限由业务校验）。"""

    content: str = Field(min_length=1, max_length=20000)
    model_id: IdStr
    client_message_id: IdStr | None = None
    use_project_context: bool = True
    attachment_ids: list[IdStr] = Field(
        default_factory=list, max_length=MAX_CHAT_ATTACHMENTS
    )
    stream: bool = True


def ensure_chat_gateway_schema(tenant_store: VaultStore) -> None:
    """在租户库中增量初始化 Agent Chat 的 Gateway 元数据表（幂等）。"""
    with tenant_store.connect() as db:
        db.executescript(_CHAT_SCHEMA)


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
    """编码不透明分页游标。"""
    raw = json.dumps({"o": offset, "b": binding}, separators=(",", ":")).encode(
        "utf-8"
    )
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


def _space_id(space: dict[str, Any], request_id: str) -> str:
    """取当前记忆空间的 space_id，缺失时按空间不存在处理。"""
    value = space.get("space_id") if isinstance(space, dict) else None
    if not isinstance(value, str) or not value:
        raise GatewayContractError(
            status_code=404,
            code="SPACE_NOT_FOUND",
            message="Memory space not found.",
            request_id=request_id,
        )
    return value


def _require_space_project(
    space: dict[str, Any], project_id: str, request_id: str
) -> None:
    """校验 project_id 位于当前记忆空间范围内。"""
    project_ids = {str(pid) for pid in (space.get("project_ids") or [])}
    if project_id not in project_ids:
        raise GatewayContractError(
            status_code=403,
            code="PROJECT_SCOPE_DENIED",
            message="project_id is outside the memory space scope.",
            request_id=request_id,
        )


def _normalize_timestamp(value: Any) -> str:
    """把 SQLite CURRENT_TIMESTAMP 归一化为契约 RFC 3339 UTC 时间。"""
    text = str(value or "")
    try:
        moment = datetime.strptime(text, "%Y-%m-%d %H:%M:%S").replace(tzinfo=UTC)
    except ValueError:
        return text
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def _json_str_list(raw_value: Any) -> list[str]:
    """解析 JSON 字符串数组字段，异常数据按空数组处理。"""
    if raw_value is None:
        return []
    try:
        parsed = json.loads(str(raw_value))
    except ValueError:
        return []
    if not isinstance(parsed, list):
        return []
    return [str(item) for item in parsed if isinstance(item, str)]


def _validate_title(title: str, request_id: str) -> str:
    """按 AgentChatStore 约束校验并清洗会话标题。"""
    cleaned = title.strip()
    if (
        not cleaned
        or len(cleaned) > 100
        or "\n" in cleaned
        or "\r" in cleaned
    ):
        raise GatewayContractError(
            status_code=422,
            code="VALIDATION_FAILED",
            message="Session title must contain 1 to 100 single-line characters.",
            request_id=request_id,
        )
    return cleaned


def _prepare_chat(tenant_app: FastAPI) -> tuple[VaultStore, AgentChatStore]:
    """取出/初始化租户 VaultStore 与 AgentChatStore，并确保增量表存在。"""
    store: VaultStore | None = getattr(tenant_app.state, "vault_store", None)
    if store is None:
        raise GatewayContractError(
            status_code=503,
            code="STORAGE_UNAVAILABLE",
            message="Tenant Vault store is not initialized.",
            retryable=True,
        )
    ensure_chat_gateway_schema(store)
    chat_store: AgentChatStore | None = getattr(
        tenant_app.state, "agent_chat_store", None
    )
    if chat_store is None:
        chat_store = AgentChatStore(store)
        chat_store.initialize()
        tenant_app.state.agent_chat_store = chat_store
    else:
        with store.connect() as db:
            has_table = db.execute(
                """SELECT 1 FROM sqlite_master
                   WHERE type = 'table' AND name = 'agent_chat_sessions'"""
            ).fetchone()
        if has_table is None:
            chat_store.initialize()
    return store, chat_store


def _load_owned_session(
    store: VaultStore,
    space: dict[str, Any],
    session_id: str,
    request_id: str,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """核验会话存在且归属当前空间，返回 (gateway 行, agent 行)。"""
    space_id = _space_id(space, request_id)
    with store.connect() as db:
        gw_row = db.execute(
            "SELECT * FROM gateway_chat_sessions WHERE session_id = ?",
            (session_id,),
        ).fetchone()
        agent_row = db.execute(
            """SELECT id, project_id, title, created_at, updated_at
               FROM agent_chat_sessions WHERE id = ?""",
            (session_id,),
        ).fetchone()
    if gw_row is not None:
        if str(gw_row["space_id"]) != space_id:
            raise GatewayContractError(
                status_code=403,
                code="PERMISSION_DENIED",
                message="Chat session belongs to another memory space.",
                request_id=request_id,
            )
        if agent_row is None:
            raise GatewayContractError(
                status_code=404,
                code="SESSION_NOT_FOUND",
                message="Chat session was not found.",
                request_id=request_id,
            )
        return dict(gw_row), dict(agent_row)
    if agent_row is not None:
        raise GatewayContractError(
            status_code=403,
            code="PERMISSION_DENIED",
            message="Chat session is not accessible from this memory space.",
            request_id=request_id,
        )
    raise GatewayContractError(
        status_code=404,
        code="SESSION_NOT_FOUND",
        message="Chat session was not found.",
        request_id=request_id,
    )


def _session_payload(
    gw_row: dict[str, Any], agent_row: dict[str, Any]
) -> dict[str, Any]:
    """将网关会话元数据与 AgentChat 会话信息组装为契约 ChatSession。"""
    return {
        "session_id": str(gw_row["session_id"]),
        "space_id": str(gw_row["space_id"]),
        "project_id": str(gw_row["project_id"]),
        "title": str(agent_row["title"]),
        "revision": int(gw_row["revision"]),
        "created_at": _normalize_timestamp(agent_row["created_at"]),
        "updated_at": _normalize_timestamp(gw_row["updated_at"]),
    }


def _agent_status_to_chat_status(status: str) -> str:
    """把 AgentChatStore 消息状态映射为契约 ChatMessage 状态。"""
    return _AGENT_STATUS_MAP.get(status, "failed")


def _chat_run_from_row(row: Any, *, stream_enabled: bool) -> dict[str, Any]:
    """将 gateway_chat_runs 行转换为契约 ChatRun。"""
    req_id = str(row["request_id"])
    return {
        "session_id": str(row["session_id"]),
        "message_id": str(row["message_id"]),
        "request_id": req_id,
        "status": str(row["status"]),
        "stream_url": (
            f"/v1/gateway/calls/{req_id}/stream" if stream_enabled else None
        ),
        "child_request_ids": _json_str_list(row["child_request_ids_json"]),
    }


def _looks_like_media_type(value: str) -> bool:
    """判断字符串是否形如 MIME 类型（例如 text/plain; charset=utf-8）。"""
    return bool(_MEDIA_TYPE_RE.match(value.strip()))


def _derive_attachment_filename(transfer_id: str, media_type: str) -> str:
    """根据 transfer_id 与媒体类型推导可用于解析的附件文件名。"""
    base = Path(transfer_id or "attachment").name.strip() or "attachment"
    if Path(base).suffix.lower() in SUPPORTED_EXTENSIONS:
        return base
    normalized = (media_type or "").split(";")[0].strip().lower()
    extension = _MEDIA_TYPE_EXTENSIONS.get(normalized)
    if extension is None and normalized.startswith("text/"):
        extension = ".txt"
    return f"{base}{extension}" if extension else base


def _unpack_transfer_bytes(
    transfer_tuple: tuple[bytes, str, str], transfer_id: str
) -> tuple[bytes, str, str]:
    """解析预取 transfer 三元组。

    兼容 (bytes, media_type, sha) 与 (bytes, filename, media_type) 两种顺序。
    """
    raw, second_raw, third_raw = transfer_tuple
    second = str(second_raw or "")
    third = str(third_raw or "")
    if _looks_like_media_type(second):
        media_type = second
        filename = _derive_attachment_filename(transfer_id, media_type)
    else:
        media_type = third
        filename = second or _derive_attachment_filename(transfer_id, media_type)
    return bytes(raw), filename, media_type


def _raise_transfer_error(exc: GatewayServiceError, request_id: str) -> None:
    """把 Gateway transfer 下载失败映射为契约错误码。"""
    if exc.status_code == 409 or exc.code == "TRANSFER_EXPIRED":
        code, status, retryable = "TRANSFER_EXPIRED", 409, False
    elif exc.status_code == 404 or exc.code == "TRANSFER_NOT_FOUND":
        code, status, retryable = "TRANSFER_NOT_FOUND", 404, False
    elif exc.status_code == 403:
        code, status, retryable = "PERMISSION_DENIED", 403, False
    elif exc.status_code == 402:
        code, status, retryable = "PAYMENT_REQUIRED", 402, False
    else:
        code, status, retryable = "UPSTREAM_UNAVAILABLE", 503, exc.retryable
    raise GatewayContractError(
        status_code=status,
        code=code,
        message=exc.message,
        retryable=retryable,
        request_id=request_id,
    ) from exc


def _raise_subcall_error(exc: GatewayServiceError, request_id: str) -> None:
    """把 Gateway 子调用失败映射为 503 MODEL_UNAVAILABLE / 402 PAYMENT_REQUIRED。"""
    if exc.status_code == 402:
        raise GatewayContractError(
            status_code=402,
            code="PAYMENT_REQUIRED",
            message=exc.message,
            retryable=False,
            request_id=request_id,
        ) from exc
    raise GatewayContractError(
        status_code=503,
        code="MODEL_UNAVAILABLE",
        message=exc.message,
        retryable=exc.retryable,
        request_id=request_id,
    ) from exc


def _extract_reply_text(result: Any) -> str:
    """从子调用 result 中提取模型回复文本，兼容常见文本字段结构。"""
    if isinstance(result, str):
        return result
    if isinstance(result, dict):
        for key in _REPLY_KEYS:
            value = result.get(key)
            if isinstance(value, str):
                return value
            if key == "message" and isinstance(value, dict):
                inner = value.get("content")
                if isinstance(inner, str):
                    return inner
        choices = result.get("choices")
        if isinstance(choices, list) and choices:
            first = choices[0]
            if isinstance(first, dict):
                message = first.get("message")
                if isinstance(message, dict) and isinstance(
                    message.get("content"), str
                ):
                    return message["content"]
                if isinstance(first.get("text"), str):
                    return first["text"]
        string_values = [v for v in result.values() if isinstance(v, str)]
        if len(string_values) == 1:
            return string_values[0]
        return ""
    if isinstance(result, list):
        return "".join(filter(None, (_extract_reply_text(item) for item in result)))
    return ""


def _append_stream_events(
    root_gw_store: GatewayIntegrationStore,
    request_id: str,
    events: list[tuple[str, dict[str, Any]]],
) -> list[dict[str, Any]]:
    """向根库 gateway_stream_events 按递增 sequence 追加 StreamEvent 帧。"""
    if not events:
        return []
    root_store = root_gw_store.root_store
    with root_store.connect() as db:
        table = db.execute(
            """SELECT 1 FROM sqlite_master
               WHERE type = 'table' AND name = 'gateway_stream_events'"""
        ).fetchone()
    if table is None:
        root_gw_store.initialize()
    payloads: list[dict[str, Any]] = []
    occurred_at = utc_now_rfc3339()
    with root_store.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute(
            """SELECT COALESCE(MAX(sequence), 0) AS max_seq
               FROM gateway_stream_events WHERE request_id = ?""",
            (request_id,),
        ).fetchone()
        sequence = int(row["max_seq"]) if row is not None else 0
        for event_type, data in events:
            sequence += 1
            payload = {
                "request_id": request_id,
                "sequence": sequence,
                "type": event_type,
                "occurred_at": occurred_at,
                "data": data,
            }
            db.execute(
                """INSERT INTO gateway_stream_events
                   (request_id, sequence, event_type, payload_json, occurred_at)
                   VALUES (?, ?, ?, ?, ?)""",
                (
                    request_id,
                    sequence,
                    event_type,
                    json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
                    occurred_at,
                ),
            )
            payloads.append(payload)
    return payloads


async def op_chat_list(
    tenant_app: FastAPI,
    *,
    space: dict[str, Any],
    project_id: str | None,
    request_id: str,
    attempt_id: str,
    raw_input: dict[str, Any],
) -> tuple[int, dict[str, Any], list[dict[str, Any]]]:
    """chat.list：按空间/项目分页查询会话，支持标题关键字筛选。"""
    inp = _parse_input(ChatListInput, raw_input, request_id)
    store, _ = _prepare_chat(tenant_app)
    space_id = _space_id(space, request_id)
    if project_id is not None:
        _require_space_project(space, project_id, request_id)
    query = inp.q or ""
    binding = canonical_sha256(
        {
            "op": "chat.list",
            "space_id": space_id,
            "project_id": project_id,
            "q": query,
        }
    )
    offset = _decode_cursor(inp.cursor, binding, request_id)
    clauses = ["s.space_id = ?"]
    params: list[Any] = [space_id]
    if project_id is not None:
        clauses.append("s.project_id = ?")
        params.append(project_id)
    if query:
        clauses.append("instr(a.title, ?) > 0")
        params.append(query)
    with store.connect() as db:
        rows = db.execute(
            f"""SELECT s.session_id, s.space_id, s.project_id, s.revision,
                       s.updated_at AS gateway_updated_at,
                       a.title, a.created_at AS agent_created_at
                FROM gateway_chat_sessions s
                JOIN agent_chat_sessions a ON a.id = s.session_id
                WHERE {" AND ".join(clauses)}
                ORDER BY s.updated_at DESC, s.session_id DESC""",
            params,
        ).fetchall()
    items = [
        {
            "session_id": str(row["session_id"]),
            "space_id": str(row["space_id"]),
            "project_id": str(row["project_id"]),
            "title": str(row["title"]),
            "revision": int(row["revision"]),
            "created_at": _normalize_timestamp(row["agent_created_at"]),
            "updated_at": _normalize_timestamp(row["gateway_updated_at"]),
        }
        for row in rows
    ]
    limit = inp.limit
    page_items = items[offset : offset + limit]
    next_cursor = (
        _encode_cursor(offset + limit, binding)
        if (offset + limit) < len(items)
        else None
    )
    return (
        200,
        {"items": page_items, "next_cursor": next_cursor},
        [_meter(request_id, attempt_id, "operation_completed_count", "call", "1")],
    )


async def op_chat_create(
    tenant_app: FastAPI,
    *,
    space: dict[str, Any],
    project_id: str,
    request_id: str,
    attempt_id: str,
    raw_input: dict[str, Any],
) -> tuple[int, dict[str, Any], list[dict[str, Any]]]:
    """chat.create：在空间项目下创建会话并写入网关会话元数据。"""
    inp = _parse_input(ChatCreateInput, raw_input, request_id)
    store, chat_store = _prepare_chat(tenant_app)
    space_id = _space_id(space, request_id)
    _require_space_project(space, project_id, request_id)
    if not store.has_project(project_id):
        raise GatewayContractError(
            status_code=404,
            code="PROJECT_NOT_FOUND",
            message="Project does not exist in this Vault.",
            request_id=request_id,
        )
    try:
        created = chat_store.create_session(project_id)
    except KeyError as exc:
        raise GatewayContractError(
            status_code=404,
            code="PROJECT_NOT_FOUND",
            message="Project does not exist in this Vault.",
            request_id=request_id,
        ) from exc
    session_id = str(created["id"])
    title = str(created["title"])
    if inp.title is not None and inp.title.strip():
        cleaned_title = _validate_title(inp.title, request_id)
        try:
            renamed = chat_store.rename_session(session_id, cleaned_title)
        except KeyError as exc:
            raise GatewayContractError(
                status_code=404,
                code="SESSION_NOT_FOUND",
                message="Chat session was not found.",
                request_id=request_id,
            ) from exc
        except ValueError as exc:
            raise GatewayContractError(
                status_code=422,
                code="VALIDATION_FAILED",
                message=str(exc),
                request_id=request_id,
            ) from exc
        title = str(renamed["title"])
    now_iso = utc_now_rfc3339()
    with store.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        db.execute(
            """INSERT INTO gateway_chat_sessions
               (session_id, space_id, project_id, revision, updated_at)
               VALUES (?, ?, ?, 1, ?)""",
            (session_id, space_id, project_id, now_iso),
        )
    gw_row = {
        "session_id": session_id,
        "space_id": space_id,
        "project_id": project_id,
        "revision": 1,
        "updated_at": now_iso,
    }
    agent_row = {"title": title, "created_at": created["created_at"]}
    return (
        201,
        _session_payload(gw_row, agent_row),
        [_meter(request_id, attempt_id, "operation_completed_count", "call", "1")],
    )


async def op_chat_detail(
    tenant_app: FastAPI,
    *,
    space: dict[str, Any],
    session_id: str,
    request_id: str,
    attempt_id: str,
    raw_input: dict[str, Any],
) -> tuple[int, dict[str, Any], list[dict[str, Any]]]:
    """chat.detail：返回会话详情及消息分页（含调用引用与附件引用）。"""
    inp = _parse_input(ChatDetailInput, raw_input, request_id)
    store, _ = _prepare_chat(tenant_app)
    space_id = _space_id(space, request_id)
    gw_row, agent_row = _load_owned_session(store, space, session_id, request_id)
    binding = canonical_sha256(
        {
            "op": "chat.detail",
            "space_id": space_id,
            "session_id": session_id,
        }
    )
    offset = _decode_cursor(inp.cursor, binding, request_id)
    with store.connect() as db:
        message_rows = db.execute(
            """SELECT id, role, content, model_id, status, request_id, created_at
               FROM agent_chat_messages WHERE session_id = ?
               ORDER BY rowid ASC""",
            (session_id,),
        ).fetchall()
        run_rows = db.execute(
            "SELECT * FROM gateway_chat_runs WHERE session_id = ? "
            "ORDER BY created_at ASC",
            (session_id,),
        ).fetchall()
    run_by_message: dict[str, dict[str, Any]] = {}
    run_by_request: dict[str, dict[str, Any]] = {}
    for run_row in run_rows:
        run_dict = dict(run_row)
        run_by_message[str(run_dict["message_id"])] = run_dict
        req_key = str(run_dict["request_id"])
        previous = run_by_request.get(req_key)
        if previous is None or str(run_dict["updated_at"]) >= str(
            previous["updated_at"]
        ):
            run_by_request[req_key] = run_dict
    messages: list[dict[str, Any]] = []
    for message in message_rows:
        message_id = str(message["id"])
        role = str(message["role"])
        req_value = message["request_id"]
        req_id = str(req_value) if req_value is not None else None
        matched_run = run_by_message.get(message_id)
        request_run = run_by_request.get(req_id) if req_id is not None else None
        if role == "assistant" and matched_run is None:
            matched_run = request_run
        if role == "assistant" and matched_run is not None:
            content = str(matched_run["content"] or "")
            if not content and message["content"]:
                content = str(message["content"])
            run_model = matched_run["model_id"]
            if run_model is not None:
                model_id: str | None = str(run_model)
            elif message["model_id"] is not None:
                model_id = str(message["model_id"])
            else:
                model_id = None
            status = str(matched_run["status"])
            child_request_ids = _json_str_list(
                matched_run["child_request_ids_json"]
            )
            attachment_ids = _json_str_list(matched_run["attachment_ids_json"])
            if req_id is None and matched_run["request_id"] is not None:
                req_id = str(matched_run["request_id"])
        else:
            content = str(message["content"])
            model_id = (
                str(message["model_id"])
                if message["model_id"] is not None
                else None
            )
            status = _agent_status_to_chat_status(str(message["status"]))
            child_request_ids = []
            attachment_ids = (
                _json_str_list(request_run["attachment_ids_json"])
                if request_run is not None
                else []
            )
        messages.append(
            {
                "message_id": message_id,
                "session_id": session_id,
                "role": role,
                "content": content,
                "status": status,
                "model_id": model_id,
                "request_id": req_id,
                "child_request_ids": child_request_ids,
                "attachment_ids": attachment_ids,
                "created_at": _normalize_timestamp(message["created_at"]),
            }
        )
    limit = inp.limit
    page_items = messages[offset : offset + limit]
    next_cursor = (
        _encode_cursor(offset + limit, binding)
        if (offset + limit) < len(messages)
        else None
    )
    result = _session_payload(gw_row, agent_row)
    result["messages"] = {"items": page_items, "next_cursor": next_cursor}
    return (
        200,
        result,
        [_meter(request_id, attempt_id, "operation_completed_count", "call", "1")],
    )


async def op_chat_update(
    tenant_app: FastAPI,
    *,
    space: dict[str, Any],
    session_id: str,
    request_id: str,
    attempt_id: str,
    raw_input: dict[str, Any],
) -> tuple[int, dict[str, Any], list[dict[str, Any]]]:
    """chat.update：按 revision 乐观锁重命名会话并递增版本。"""
    inp = _parse_input(ChatUpdateInput, raw_input, request_id)
    store, _ = _prepare_chat(tenant_app)
    space_id = _space_id(space, request_id)
    cleaned_title = _validate_title(inp.title, request_id)
    now_iso = utc_now_rfc3339()
    with store.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        gw_row = db.execute(
            "SELECT * FROM gateway_chat_sessions WHERE session_id = ?",
            (session_id,),
        ).fetchone()
        agent_row = db.execute(
            """SELECT id, project_id, title, created_at, updated_at
               FROM agent_chat_sessions WHERE id = ?""",
            (session_id,),
        ).fetchone()
        if gw_row is not None:
            if str(gw_row["space_id"]) != space_id:
                raise GatewayContractError(
                    status_code=403,
                    code="PERMISSION_DENIED",
                    message="Chat session belongs to another memory space.",
                    request_id=request_id,
                )
            if agent_row is None:
                raise GatewayContractError(
                    status_code=404,
                    code="SESSION_NOT_FOUND",
                    message="Chat session was not found.",
                    request_id=request_id,
                )
        else:
            if agent_row is not None:
                raise GatewayContractError(
                    status_code=403,
                    code="PERMISSION_DENIED",
                    message="Chat session is not accessible from this memory space.",
                    request_id=request_id,
                )
            raise GatewayContractError(
                status_code=404,
                code="SESSION_NOT_FOUND",
                message="Chat session was not found.",
                request_id=request_id,
            )
        if int(gw_row["revision"]) != inp.revision:
            raise GatewayContractError(
                status_code=409,
                code="RESOURCE_VERSION_CONFLICT",
                message="Session changed since it was loaded. Refresh before updating.",
                request_id=request_id,
            )
        db.execute(
            """UPDATE agent_chat_sessions
               SET title = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?""",
            (cleaned_title, session_id),
        )
        db.execute(
            """UPDATE gateway_chat_sessions
               SET revision = revision + 1, updated_at = ? WHERE session_id = ?""",
            (now_iso, session_id),
        )
        updated_gw = db.execute(
            "SELECT * FROM gateway_chat_sessions WHERE session_id = ?",
            (session_id,),
        ).fetchone()
        updated_agent = db.execute(
            """SELECT id, project_id, title, created_at, updated_at
               FROM agent_chat_sessions WHERE id = ?""",
            (session_id,),
        ).fetchone()
    return (
        200,
        _session_payload(dict(updated_gw), dict(updated_agent)),
        [_meter(request_id, attempt_id, "operation_completed_count", "call", "1")],
    )


async def op_chat_delete(
    tenant_app: FastAPI,
    *,
    space: dict[str, Any],
    session_id: str,
    request_id: str,
    attempt_id: str,
    raw_input: dict[str, Any],
) -> tuple[int, dict[str, Any], list[dict[str, Any]]]:
    """chat.delete：按 revision 删除会话及其 Gateway 元数据（活跃任务时拒绝）。"""
    inp = _parse_input(ChatRevisionInput, raw_input, request_id)
    store, chat_store = _prepare_chat(tenant_app)
    gw_row, _ = _load_owned_session(store, space, session_id, request_id)
    with store.connect() as db:
        active_run = db.execute(
            """SELECT 1 FROM gateway_chat_runs
               WHERE session_id = ? AND status IN ('accepted', 'running')
               LIMIT 1""",
            (session_id,),
        ).fetchone()
    if active_run is not None:
        raise GatewayContractError(
            status_code=409,
            code="SESSION_BUSY",
            message="Session has an active chat run; cancel it before deleting.",
            request_id=request_id,
        )
    if int(gw_row["revision"]) != inp.revision:
        raise GatewayContractError(
            status_code=409,
            code="RESOURCE_VERSION_CONFLICT",
            message="Session changed since it was loaded. Refresh before deleting.",
            request_id=request_id,
        )
    try:
        chat_store.delete_session(session_id)
    except KeyError as exc:
        raise GatewayContractError(
            status_code=404,
            code="SESSION_NOT_FOUND",
            message="Chat session was not found.",
            request_id=request_id,
        ) from exc
    except ValueError as exc:
        raise GatewayContractError(
            status_code=409,
            code="SESSION_BUSY",
            message=str(exc),
            request_id=request_id,
        ) from exc
    with store.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        db.execute(
            "DELETE FROM gateway_chat_runs WHERE session_id = ?", (session_id,)
        )
        db.execute(
            "DELETE FROM gateway_chat_attachments WHERE session_id = ?",
            (session_id,),
        )
        db.execute(
            "DELETE FROM gateway_chat_sessions WHERE session_id = ?",
            (session_id,),
        )
    return (
        200,
        {"session_id": session_id, "deleted": True},
        [_meter(request_id, attempt_id, "operation_completed_count", "call", "1")],
    )


async def op_chat_attachment(
    tenant_app: FastAPI,
    *,
    space: dict[str, Any],
    project_id: str,
    transfer_id: str,
    session_id: str | None = None,
    request_id: str,
    attempt_id: str,
    gateway_client: GatewayServiceClient | None = None,
    transfer_bytes: tuple[bytes, str, str] | None = None,
) -> tuple[int, dict[str, Any], list[dict[str, Any]]]:
    """chat.attachment：拉取并解析 Gateway transfer 原字节，登记稳定附件引用。"""
    store, _ = _prepare_chat(tenant_app)
    space_id = _space_id(space, request_id)
    _require_space_project(space, project_id, request_id)
    if transfer_bytes is not None:
        raw_bytes, filename, media_type = _unpack_transfer_bytes(
            transfer_bytes, transfer_id
        )
    else:
        if gateway_client is None:
            raise GatewayContractError(
                status_code=503,
                code="UPSTREAM_UNAVAILABLE",
                message="Transfer download client is not configured.",
                retryable=True,
                request_id=request_id,
            )
        try:
            downloaded = await gateway_client.download_transfer(
                transfer_id, request_id
            )
        except GatewayServiceError as exc:
            _raise_transfer_error(exc, request_id)
        raw_bytes, media_type, _ = downloaded
        filename = _derive_attachment_filename(transfer_id, media_type)
    try:
        parsed = parse_chat_attachment(
            filename=filename, media_type=media_type, raw_bytes=raw_bytes
        )
    except AttachmentParseError as exc:
        if exc.status_code == 415:
            code = "UNSUPPORTED_MEDIA_TYPE"
            status_code = 415
        elif exc.status_code == 413:
            code = "PAYLOAD_TOO_LARGE"
            status_code = 413
        else:
            code = "VALIDATION_FAILED"
            status_code = 422
        raise GatewayContractError(
            status_code=status_code,
            code=code,
            message=str(exc),
            request_id=request_id,
        ) from exc
    attachment_id = str(parsed["attachment_id"])
    content_sha256 = sha256_hex(raw_bytes)
    byte_length = str(len(raw_bytes))
    is_image = 1 if str(parsed.get("kind")) == "image" else 0
    now_iso = utc_now_rfc3339()
    with store.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        db.execute(
            """INSERT INTO gateway_chat_attachments
               (attachment_id, space_id, project_id, session_id, name, media_type,
                byte_length, content_sha256, is_image, parsed_json, status,
                created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'ready', ?)""",
            (
                attachment_id,
                space_id,
                project_id,
                session_id,
                str(parsed["filename"]),
                str(parsed["media_type"]),
                byte_length,
                content_sha256,
                is_image,
                json.dumps(parsed, ensure_ascii=False, separators=(",", ":")),
                now_iso,
            ),
        )
    result = {
        "attachment_id": attachment_id,
        "space_id": space_id,
        "project_id": project_id,
        "name": str(parsed["filename"]),
        "media_type": str(parsed["media_type"]),
        "byte_length": byte_length,
        "content_sha256": content_sha256,
        "status": "ready",
    }
    return (
        201,
        result,
        [
            _meter(request_id, attempt_id, "operation_completed_count", "call", "1"),
            _meter(request_id, attempt_id, "ingested_bytes", "byte", byte_length),
        ],
    )


async def op_chat_message(
    tenant_app: FastAPI,
    root_gw_store: GatewayIntegrationStore,
    *,
    space: dict[str, Any],
    session_id: str,
    request_id: str,
    attempt_id: str,
    raw_input: dict[str, Any],
    gateway_client: GatewayServiceClient | None = None,
) -> tuple[int, dict[str, Any], list[dict[str, Any]]]:
    """chat.message：校验附件并执行模型子调用，落库消息与 SSE StreamEvent。"""
    inp = _parse_input(ChatMessageInput, raw_input, request_id)
    store, _ = _prepare_chat(tenant_app)
    space_id = _space_id(space, request_id)
    gw_row, _ = _load_owned_session(store, space, session_id, request_id)
    project_id = str(gw_row["project_id"])
    _require_space_project(space, project_id, request_id)
    if not inp.content.strip():
        raise GatewayContractError(
            status_code=422,
            code="VALIDATION_FAILED",
            message="Message content cannot be blank.",
            request_id=request_id,
        )
    attachment_ids = [str(item) for item in inp.attachment_ids]
    if attachment_ids:
        placeholders = ",".join("?" for _ in attachment_ids)
        with store.connect() as db:
            rows = db.execute(
                f"""SELECT attachment_id, space_id, is_image
                    FROM gateway_chat_attachments
                    WHERE attachment_id IN ({placeholders})""",
                attachment_ids,
            ).fetchall()
        found: dict[str, Any] = {
            str(row["attachment_id"]): row
            for row in rows
            if str(row["space_id"]) == space_id
        }
        for attachment_id in attachment_ids:
            if attachment_id not in found:
                raise GatewayContractError(
                    status_code=404,
                    code="ATTACHMENT_NOT_FOUND",
                    message="Attachment does not exist in this memory space.",
                    request_id=request_id,
                )
        image_count = sum(
            1
            for attachment_id in attachment_ids
            if int(found[attachment_id]["is_image"]) == 1
        )
        if image_count > MAX_CHAT_IMAGES:
            raise GatewayContractError(
                status_code=422,
                code="TOO_MANY_IMAGES",
                message="A chat message supports at most 4 image attachments.",
                request_id=request_id,
            )
    with store.connect() as db:
        existing_run = db.execute(
            """SELECT * FROM gateway_chat_runs
               WHERE session_id = ? AND request_id = ?
               ORDER BY created_at DESC LIMIT 1""",
            (session_id, request_id),
        ).fetchone()
    if existing_run is not None:
        return (
            202,
            _chat_run_from_row(existing_run, stream_enabled=inp.stream),
            [_meter(request_id, attempt_id, "operation_completed_count", "call", "1")],
        )
    user_message_id = uuid.uuid4().hex
    assistant_message_id = uuid.uuid4().hex
    run_status = "accepted"
    reply_text = ""
    child_request_ids: list[str] = []
    stream_frames: list[tuple[str, dict[str, Any]]] = [
        ("status", {"execution_status": "accepted"})
    ]
    if gateway_client is not None:
        subcall_payload = {
            "parent_request_id": request_id,
            "service_id": MODEL_SUBCALL_SERVICE_ID,
            "operation_id": MODEL_SUBCALL_OPERATION_ID,
            "input": {
                "model_id": inp.model_id,
                "messages": [{"role": "user", "content": inp.content}],
                "stream": False,
            },
            "resource": {
                "space_id": space_id,
                "project_id": project_id,
                "session_id": session_id,
                "message_id": assistant_message_id,
            },
        }
        try:
            view = await gateway_client.invoke_subcall(
                subcall_payload, idempotency_key=f"subcall_{request_id}"
            )
        except GatewayServiceError as exc:
            _raise_subcall_error(exc, request_id)
        if not isinstance(view, dict):
            raise GatewayContractError(
                status_code=503,
                code="MODEL_UNAVAILABLE",
                message="Gateway subcall returned an invalid response.",
                retryable=True,
                request_id=request_id,
            )
        child_raw = view.get("request_id") or view.get("child_request_id")
        if not isinstance(child_raw, str) or not child_raw:
            raise GatewayContractError(
                status_code=503,
                code="MODEL_UNAVAILABLE",
                message="Gateway subcall did not return a child request_id.",
                retryable=True,
                request_id=request_id,
            )
        child_request_ids = [child_raw]
        subcall_result = view.get("result")
        if subcall_result is None:
            run_status = "running"
            stream_frames = [("status", {"execution_status": "running"})]
        else:
            reply_text = _extract_reply_text(subcall_result)
            run_status = "succeeded"
            stream_frames = [
                ("status", {"execution_status": "running"}),
                ("delta", {"text_delta": reply_text}),
                ("end", {"execution_status": "succeeded"}),
            ]
    now_iso = utc_now_rfc3339()
    assistant_agent_status = (
        "completed" if run_status == "succeeded" else "pending"
    )
    context_flag = 1 if inp.use_project_context else 0
    raced_row: dict[str, Any] | None = None
    with store.connect() as db:
        db.execute("BEGIN IMMEDIATE")
        raced = db.execute(
            """SELECT * FROM gateway_chat_runs
               WHERE session_id = ? AND request_id = ?
               ORDER BY created_at DESC LIMIT 1""",
            (session_id, request_id),
        ).fetchone()
        if raced is not None:
            raced_row = dict(raced)
        else:
            db.execute(
                """INSERT INTO agent_chat_messages
                   (id, session_id, role, content, model_id, agent_id, status,
                    request_id, use_project_context)
                   VALUES (?, ?, 'user', ?, ?, 'gateway', 'completed', ?, ?)""",
                (
                    user_message_id,
                    session_id,
                    inp.content,
                    inp.model_id,
                    request_id,
                    context_flag,
                ),
            )
            db.execute(
                """INSERT INTO agent_chat_messages
                   (id, session_id, role, content, model_id, agent_id, status,
                    request_id, use_project_context)
                   VALUES (?, ?, 'assistant', ?, ?, 'gateway', ?, ?, ?)""",
                (
                    assistant_message_id,
                    session_id,
                    reply_text,
                    inp.model_id,
                    assistant_agent_status,
                    request_id,
                    context_flag,
                ),
            )
            session_row = db.execute(
                "SELECT title FROM agent_chat_sessions WHERE id = ?",
                (session_id,),
            ).fetchone()
            if session_row is not None and str(session_row["title"]) == "新对话":
                auto_title = inp.content.strip().replace("\n", " ")[:40]
                db.execute(
                    """UPDATE agent_chat_sessions
                       SET title = ?, updated_at = CURRENT_TIMESTAMP
                       WHERE id = ?""",
                    (auto_title, session_id),
                )
            else:
                db.execute(
                    """UPDATE agent_chat_sessions
                       SET updated_at = CURRENT_TIMESTAMP WHERE id = ?""",
                    (session_id,),
                )
            db.execute(
                "UPDATE gateway_chat_sessions SET updated_at = ? "
                "WHERE session_id = ?",
                (now_iso, session_id),
            )
            db.execute(
                """INSERT INTO gateway_chat_runs
                   (message_id, session_id, request_id, status, model_id,
                    child_request_ids_json, attachment_ids_json, content,
                    created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    assistant_message_id,
                    session_id,
                    request_id,
                    run_status,
                    inp.model_id,
                    json.dumps(
                        child_request_ids, ensure_ascii=False, separators=(",", ":")
                    ),
                    json.dumps(
                        attachment_ids, ensure_ascii=False, separators=(",", ":")
                    ),
                    reply_text,
                    now_iso,
                    now_iso,
                ),
            )
    if raced_row is not None:
        return (
            202,
            _chat_run_from_row(raced_row, stream_enabled=inp.stream),
            [_meter(request_id, attempt_id, "operation_completed_count", "call", "1")],
        )
    _append_stream_events(root_gw_store, request_id, stream_frames)
    result = {
        "session_id": session_id,
        "message_id": assistant_message_id,
        "request_id": request_id,
        "status": run_status,
        "stream_url": (
            f"/v1/gateway/calls/{request_id}/stream" if inp.stream else None
        ),
        "child_request_ids": child_request_ids,
    }
    return (
        202,
        result,
        [_meter(request_id, attempt_id, "operation_completed_count", "call", "1")],
    )


async def op_chat_cancel(
    tenant_app: FastAPI,
    root_gw_store: GatewayIntegrationStore,
    *,
    space: dict[str, Any],
    session_id: str,
    message_id: str,
    target_request_id: str | None = None,
    request_id: str,
    attempt_id: str,
) -> tuple[int, dict[str, Any], list[dict[str, Any]]]:
    """chat.cancel：取消进行中消息运行并追加 cancelled 结束帧（幂等）。"""
    store, _ = _prepare_chat(tenant_app)
    _load_owned_session(store, space, session_id, request_id)
    with store.connect() as db:
        run_row = db.execute(
            """SELECT * FROM gateway_chat_runs
               WHERE message_id = ? AND session_id = ?""",
            (message_id, session_id),
        ).fetchone()
        if run_row is None:
            message_row = db.execute(
                """SELECT id, request_id FROM agent_chat_messages
                   WHERE id = ? AND session_id = ?""",
                (message_id, session_id),
            ).fetchone()
            if message_row is None:
                raise GatewayContractError(
                    status_code=404,
                    code="MESSAGE_NOT_FOUND",
                    message="Chat message does not exist in this session.",
                    request_id=request_id,
                )
            if message_row["request_id"] is not None:
                run_row = db.execute(
                    """SELECT * FROM gateway_chat_runs
                       WHERE session_id = ? AND request_id = ?
                       ORDER BY created_at DESC LIMIT 1""",
                    (session_id, str(message_row["request_id"])),
                ).fetchone()
            if run_row is None:
                raise GatewayContractError(
                    status_code=404,
                    code="MESSAGE_NOT_FOUND",
                    message="Chat message does not contain an execution run.",
                    request_id=request_id,
                )
    run_dict = dict(run_row)
    run_message_id = str(run_dict["message_id"])
    run_request_id = str(run_dict["request_id"])
    if str(run_dict["status"]) != "cancelled":
        now_iso = utc_now_rfc3339()
        with store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute(
                """UPDATE gateway_chat_runs
                   SET status = 'cancelled', updated_at = ?
                   WHERE message_id = ?""",
                (now_iso, run_message_id),
            )
            db.execute(
                """UPDATE agent_chat_messages SET status = 'stopped'
                   WHERE id = ? AND status = 'pending'""",
                (run_message_id,),
            )
            updated = db.execute(
                "SELECT * FROM gateway_chat_runs WHERE message_id = ?",
                (run_message_id,),
            ).fetchone()
        if updated is not None:
            run_dict = dict(updated)
        _append_stream_events(
            root_gw_store,
            run_request_id,
            [("end", {"execution_status": "cancelled"})],
        )
    result = {
        "session_id": session_id,
        "message_id": run_message_id,
        "request_id": run_request_id,
        "status": "cancelled",
        "stream_url": f"/v1/gateway/calls/{run_request_id}/stream",
        "child_request_ids": _json_str_list(
            run_dict["child_request_ids_json"]
        ),
    }
    return (
        200,
        result,
        [_meter(request_id, attempt_id, "operation_completed_count", "call", "1")],
    )
