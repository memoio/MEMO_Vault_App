"""Gateway 本人记忆管理与候选审核操作（memory.* 与 candidate.*）。

复用既有 ``MemoVaultLibraryService``（EverOS 规范记忆读写与生命周期）以及租户库
``candidates`` 表，将既有业务语义适配为 Gateway 契约的输入/输出与错误码。
所有函数返回 ``(http_status, result_dict, meters)``。
"""

from __future__ import annotations

import base64
import json
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

from fastapi import FastAPI
from pydantic import Field, ValidationError

from ..adapter import EverOSAdapterError, EverOSHttpAdapter
from ..config import get_settings
from ..evidence import archived_source_status, evidence_status, select_evidence_excerpt
from ..library import LibraryError, MemoVaultLibraryService
from ..storage import VaultStore
from .canonical import canonical_sha256, utc_now_rfc3339
from .schemas import (
    CursorStr,
    GatewayContractError,
    RevisionInt,
    StrictModel,
)

MemoryKindLiteral = Literal[
    "preference", "fact", "decision", "todo", "episode", "profile"
]


class MemoryListInput(StrictModel):
    """memory.list 输入 Schema。"""

    q: str | None = Field(default=None, max_length=500)
    status: Literal["valid", "expired", "all"] | None = None
    cursor: CursorStr | None = None
    limit: int = Field(default=20, ge=1, le=100)


class MemoryUpdateInput(StrictModel):
    """memory.update 输入 Schema。"""

    revision: RevisionInt
    content: str = Field(min_length=1, max_length=4000)
    external_use: Literal["allow", "ask", "deny"]
    note: str | None = Field(default=None, max_length=500)


class MemoryRevisionInput(StrictModel):
    """memory.delete / memory.withdraw 输入 Schema。"""

    revision: RevisionInt


class CandidateListInput(StrictModel):
    """candidate.list 筛选与分页输入 Schema。"""

    status: Literal["all", "pending", "confirmed", "rejected"] | None = None
    kind: MemoryKindLiteral | None = None
    origin: Literal["import", "agent", "manual"] | None = None
    evidence: Literal["valid", "invalid", "not_required"] | None = None
    cursor: CursorStr | None = None
    limit: int = Field(default=20, ge=1, le=100)


class CandidateConfirmInput(StrictModel):
    """candidate.confirm 输入 Schema（space_id / target_project_id 走 resource）。"""

    revision: RevisionInt
    kind: MemoryKindLiteral
    evidence_kind: Literal["human_verified", "human_authored"]
    content: str | None = Field(default=None, min_length=1, max_length=4000)
    external_use: Literal["allow", "ask", "deny"] = "ask"
    validity_days: Literal[30, 90] | None = None
    confirm_as_manual: bool = False


class CandidateRejectInput(StrictModel):
    """candidate.reject 输入 Schema。"""

    revision: RevisionInt
    reason: str | None = Field(default=None, max_length=500)


# 生命周期动作对应的契约冲突错误码
_LIFECYCLE_ERROR_CODES = {
    "correct": ("MEMORY_NOT_EDITABLE", 409),
    "delete": ("MEMORY_NOT_DELETABLE", 409),
    "withdraw": ("MEMORY_NOT_WITHDRAWABLE", 409),
}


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


def _adapter_of(tenant_app: FastAPI) -> Any:
    """取出租户应用的 EverOS 适配器（测试可注入 Mock）。"""
    adapter = getattr(tenant_app.state, "everos_adapter", None)
    if adapter is None:
        settings = get_settings()
        adapter = EverOSHttpAdapter(
            settings.everos_base_url, timeout_seconds=settings.everos_timeout_seconds
        )
    return adapter


def _service_of(tenant_app: FastAPI) -> tuple[VaultStore, MemoVaultLibraryService]:
    """构造记忆库服务。"""
    store = _store_of(tenant_app)
    return store, MemoVaultLibraryService(store, _adapter_of(tenant_app))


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
    space: dict[str, Any], project_id: str, request_id: str
) -> None:
    """校验 project_id 位于当前记忆空间内。"""
    if project_id not in {str(pid) for pid in (space.get("project_ids") or [])}:
        raise GatewayContractError(
            status_code=403,
            code="PROJECT_SCOPE_DENIED",
            message="project_id is outside the memory space scope.",
            request_id=request_id,
        )


def _raise_library_error(
    exc: LibraryError, request_id: str, *, action: str | None = None
) -> None:
    """把 LibraryError 映射为 Gateway 契约错误码并抛出。"""
    code = exc.code
    status_code = exc.status_code
    if code == "MEMORY_INDEX_SYNCING":
        # 契约约定索引未同步统一为 MEMORY_SYNC_PENDING
        code = "MEMORY_SYNC_PENDING"
    elif code == "MEMORY_REVISION_CONFLICT":
        # 契约统一版本冲突错误码
        code = "RESOURCE_VERSION_CONFLICT"
    elif code == "MEMORY_LIFECYCLE_CONFLICT" and action in _LIFECYCLE_ERROR_CODES:
        code, status_code = _LIFECYCLE_ERROR_CODES[action]
    raise GatewayContractError(
        status_code=status_code,
        code=code,
        message=str(exc),
        retryable=status_code >= 500,
        request_id=request_id,
    ) from exc


def _memory_summary(item: dict[str, Any], space: dict[str, Any]) -> dict[str, Any]:
    """把 Vault 记忆库条目映射为契约 MemorySummary。"""
    return {
        "memory_id": item["id"],
        "space_id": str(space["space_id"]),
        "project_id": item["project_id"],
        "kind": item["kind"],
        "memory_type": item["memory_type"],
        "content_preview": item["content_preview"],
        "timestamp": item["timestamp"],
        "external_use": item["external_use"],
        "status": item["status"],
        "lifecycle_status": item["lifecycle_status"],
        "revision": int(item["revision"]),
        "evidence_kind": item["evidence_kind"],
        "valid_until": item["valid_until"],
    }


def _evidence_list(item: dict[str, Any]) -> list[dict[str, Any]]:
    """把 Vault 证据条目裁剪为契约 LibraryEvidence 字段。"""
    result: list[dict[str, Any]] = []
    for entry in item.get("evidence") or []:
        if not isinstance(entry, dict):
            continue
        result.append(
            {
                "filename": str(entry.get("filename") or ""),
                "message_id": str(entry.get("message_id") or ""),
                "role": str(entry.get("role") or ""),
                "timestamp_ms": entry.get("timestamp_ms"),
                "quote": str(entry.get("quote") or ""),
                "available": bool(entry.get("available")),
                "excerpt_matched": bool(
                    entry.get("excerpt_matched", entry.get("matched", False))
                ),
                "archive_status": str(entry.get("archive_status") or "missing"),
            }
        )
    return result


def _memory_detail(item: dict[str, Any], space: dict[str, Any]) -> dict[str, Any]:
    """把 Vault 记忆库详情映射为契约 MemoryDetail。"""
    detail = _memory_summary(item, space)
    metadata = item.get("metadata")
    detail.update(
        {
            "content": str(item.get("content") or ""),
            "metadata": metadata if isinstance(metadata, dict) else {},
            "evidence": _evidence_list(item),
            "evidence_available": bool(item.get("evidence_available", False)),
            "lifecycle_note": item.get("lifecycle_note"),
        }
    )
    return detail


# --- 本人记忆管理 5 个操作 ---


async def op_memory_list(
    tenant_app: FastAPI,
    *,
    space: dict[str, Any],
    project_id: str,
    request_id: str,
    attempt_id: str,
    raw_input: dict[str, Any],
) -> tuple[int, dict[str, Any], list[dict[str, Any]]]:
    """memory.list：查询项目内已确认记忆（默认 status=valid）。"""
    inp = _parse_input(MemoryListInput, raw_input, request_id)
    _require_space_project(space, project_id, request_id)
    _, service = _service_of(tenant_app)
    query = inp.q or ""
    status = inp.status or "valid"
    try:
        data = await service.list_memories(
            project_id=project_id, query=query, status=status
        )
    except LibraryError as exc:
        _raise_library_error(exc, request_id)
    items = list(data.get("memories") or [])
    binding = canonical_sha256(
        {
            "op": "memory.list",
            "space_id": str(space["space_id"]),
            "project_id": project_id,
            "q": query,
            "status": status,
        }
    )
    offset = _decode_cursor(inp.cursor, binding, request_id)
    limit = inp.limit
    page_items = items[offset : offset + limit]
    summaries = [_memory_summary(item, space) for item in page_items]
    next_cursor = (
        _encode_cursor(offset + limit, binding)
        if (offset + limit) < len(items)
        else None
    )
    result = {
        "items": summaries,
        "next_cursor": next_cursor,
        "visible_total": int(data.get("visible_total", len(items))),
        "syncing_count": len(data.get("missing_index_ids") or []),
    }
    return (
        200,
        result,
        [
            _meter(request_id, attempt_id, "operation_completed_count", "call", "1"),
            _meter(
                request_id,
                attempt_id,
                "returned_memory_count",
                "item",
                str(len(summaries)),
            ),
        ],
    )


async def op_memory_detail(
    tenant_app: FastAPI,
    *,
    space: dict[str, Any],
    project_id: str,
    memory_id: str,
    request_id: str,
    attempt_id: str,
) -> tuple[int, dict[str, Any], list[dict[str, Any]]]:
    """memory.detail：返回单条记忆完整详情（含证据）。"""
    _require_space_project(space, project_id, request_id)
    _, service = _service_of(tenant_app)
    try:
        item = await service.get_memory(project_id=project_id, memory_id=memory_id)
    except LibraryError as exc:
        _raise_library_error(exc, request_id)
    return (
        200,
        _memory_detail(item, space),
        [
            _meter(request_id, attempt_id, "operation_completed_count", "call", "1"),
            _meter(request_id, attempt_id, "returned_memory_count", "item", "1"),
        ],
    )


async def op_memory_update(
    tenant_app: FastAPI,
    *,
    space: dict[str, Any],
    project_id: str,
    memory_id: str,
    request_id: str,
    attempt_id: str,
    raw_input: dict[str, Any],
) -> tuple[int, dict[str, Any], list[dict[str, Any]]]:
    """memory.update：按乐观锁修订记忆正文、外部使用策略与备注。"""
    inp = _parse_input(MemoryUpdateInput, raw_input, request_id)
    _require_space_project(space, project_id, request_id)
    _, service = _service_of(tenant_app)
    note = inp.note.strip() if inp.note and inp.note.strip() else None
    try:
        item = await service.apply_lifecycle(
            project_id=project_id,
            memory_id=memory_id,
            action="correct",
            expected_revision=inp.revision,
            content=inp.content,
            external_use=inp.external_use,
            note=note,
        )
    except LibraryError as exc:
        _raise_library_error(exc, request_id, action="correct")
    return (
        200,
        _memory_detail(item, space),
        [_meter(request_id, attempt_id, "operation_completed_count", "call", "1")],
    )


async def op_memory_delete(
    tenant_app: FastAPI,
    *,
    space: dict[str, Any],
    project_id: str,
    memory_id: str,
    request_id: str,
    attempt_id: str,
    raw_input: dict[str, Any],
) -> tuple[int, dict[str, Any], list[dict[str, Any]]]:
    """memory.delete：按版本删除记忆（清空正文与证据链接）。"""
    inp = _parse_input(MemoryRevisionInput, raw_input, request_id)
    _require_space_project(space, project_id, request_id)
    _, service = _service_of(tenant_app)
    try:
        item = await service.apply_lifecycle(
            project_id=project_id,
            memory_id=memory_id,
            action="delete",
            expected_revision=inp.revision,
        )
    except LibraryError as exc:
        _raise_library_error(exc, request_id, action="delete")
    return (
        200,
        _memory_detail(item, space),
        [_meter(request_id, attempt_id, "operation_completed_count", "call", "1")],
    )


async def op_memory_withdraw(
    tenant_app: FastAPI,
    *,
    space: dict[str, Any],
    project_id: str,
    memory_id: str,
    request_id: str,
    attempt_id: str,
    raw_input: dict[str, Any],
) -> tuple[int, dict[str, Any], list[dict[str, Any]]]:
    """memory.withdraw：按版本撤回记忆并停止外部使用。"""
    inp = _parse_input(MemoryRevisionInput, raw_input, request_id)
    _require_space_project(space, project_id, request_id)
    _, service = _service_of(tenant_app)
    try:
        item = await service.apply_lifecycle(
            project_id=project_id,
            memory_id=memory_id,
            action="withdraw",
            expected_revision=inp.revision,
        )
    except LibraryError as exc:
        _raise_library_error(exc, request_id, action="withdraw")
    return (
        200,
        _memory_detail(item, space),
        [_meter(request_id, attempt_id, "operation_completed_count", "call", "1")],
    )


# --- 候选审核 3 个操作 ---


async def op_candidate_list(
    tenant_app: FastAPI,
    *,
    space: dict[str, Any],
    request_id: str,
    attempt_id: str,
    raw_input: dict[str, Any],
    project_id: str | None = None,
    batch_id: str | None = None,
) -> tuple[int, dict[str, Any], list[dict[str, Any]]]:
    """candidate.list：只返回当前空间项目范围内的候选，待确认优先。"""
    inp = _parse_input(CandidateListInput, raw_input, request_id)
    store = _store_of(tenant_app)
    space_project_ids = [str(pid) for pid in (space.get("project_ids") or [])]
    if project_id is not None and project_id not in space_project_ids:
        raise GatewayContractError(
            status_code=403,
            code="PROJECT_SCOPE_DENIED",
            message="project_id is outside the memory space scope.",
            request_id=request_id,
        )
    if batch_id is not None:
        with store.connect() as connection:
            batch_row = connection.execute(
                "SELECT project_id FROM import_batches WHERE id = ?", (batch_id,)
            ).fetchone()
        if batch_row is None or str(batch_row["project_id"]) not in set(
            space_project_ids
        ):
            raise GatewayContractError(
                status_code=404,
                code="BATCH_NOT_FOUND",
                message="Import batch not found in this space.",
                request_id=request_id,
            )
    if not space_project_ids:
        return (
            200,
            {"items": [], "next_cursor": None},
            [_meter(request_id, attempt_id, "operation_completed_count", "call", "1")],
        )

    status_filter = inp.status or "all"
    placeholders = ",".join("?" for _ in space_project_ids)
    clauses = [f"COALESCE(c.target_project_id, b.project_id) IN ({placeholders})"]
    params: list[Any] = list(space_project_ids)
    if project_id is not None:
        clauses.append("COALESCE(c.target_project_id, b.project_id) = ?")
        params.append(project_id)
    if batch_id is not None:
        clauses.append("c.batch_id = ?")
        params.append(batch_id)
    if status_filter != "all":
        clauses.append("c.status = ?")
        params.append(status_filter)
    if inp.kind in {"profile", "preference"}:
        clauses.append("c.kind IN (?, ?)")
        params.extend(["profile", "preference"])
    elif inp.kind:
        clauses.append("c.kind = ?")
        params.append(inp.kind)
    if inp.origin:
        clauses.append("c.origin = ?")
        params.append(inp.origin)
    where = " AND ".join(clauses)
    with store.connect() as connection:
        rows = connection.execute(
            f"""SELECT c.id, c.batch_id, c.kind, c.memory_type, c.content,
                       c.status, c.revision, c.evidence_kind, c.external_use,
                       c.created_at, c.metadata_json,
                       c.origin, c.target_project_id, c.validity_days, c.valid_until,
                       b.original_filename AS filename,
                       b.project_id AS batch_project_id,
                       b.raw_relpath, b.file_sha256,
                       e.message_id, e.quote, m.role, m.timestamp_ms,
                       m.conversation_id,
                       m.content AS source_content, m.batch_id AS source_batch_id
                FROM candidates c
                JOIN import_batches b ON b.id = c.batch_id
                LEFT JOIN candidate_evidence e ON e.candidate_id = c.id
                LEFT JOIN normalized_messages m ON m.id = e.message_id
                WHERE {where}
                ORDER BY CASE c.status WHEN 'pending' THEN 0 ELSE 1 END,
                         c.created_at DESC, c.id, e.message_id""",
            params,
        ).fetchall()

    candidates: dict[str, dict[str, Any]] = {}
    archive_status_by_batch: dict[str, str] = {}
    source_texts_by_id: dict[str, list[str]] = {}
    has_linked_by_id: dict[str, bool] = {}
    for row in rows:
        candidate_id = str(row["id"])
        project_of_candidate = str(row["target_project_id"] or row["batch_project_id"])
        item = candidates.setdefault(
            candidate_id,
            {
                "candidate_id": candidate_id,
                "batch_id": str(row["batch_id"]),
                "space_id": str(space["space_id"]),
                "project_id": project_of_candidate,
                "filename": str(row["filename"] or ""),
                "kind": row["kind"],
                "memory_type": row["memory_type"],
                "content": row["content"],
                "status": row["status"],
                "revision": int(row["revision"]),
                "evidence_kind": row["evidence_kind"],
                "external_use": row["external_use"],
                "origin": row["origin"],
                "evidence_status": "missing",
                "validity_days": row["validity_days"],
                "valid_until": row["valid_until"],
                "created_at": row["created_at"],
                "evidence": [],
            },
        )
        source_texts_by_id.setdefault(candidate_id, [])
        has_linked_by_id.setdefault(candidate_id, False)
        batch_key = str(row["batch_id"])
        if row["origin"] == "manual":
            archive_status_by_batch[batch_key] = "not_required"
        elif batch_key not in archive_status_by_batch:
            archive_status_by_batch[batch_key] = archived_source_status(
                store.data_dir,
                store.evidence_dir,
                row["raw_relpath"],
                row["file_sha256"],
            )
        archive_status = archive_status_by_batch[batch_key]
        if row["message_id"] and row["source_batch_id"] == row["batch_id"]:
            has_linked_by_id[candidate_id] = True
            source_content = str(row["source_content"] or "")
            if row["quote"] and row["quote"] in source_content:
                source_texts_by_id[candidate_id].append(source_content)
            excerpt = select_evidence_excerpt(
                str(item["content"] or ""), source_content
            )
            quote = excerpt.quote if excerpt.matched else str(row["quote"] or "")
            item["evidence"].append(
                {
                    "message_id": str(row["message_id"]),
                    "quote": quote,
                    "available": archive_status == "available",
                }
            )
    for candidate_id, item in candidates.items():
        archive_status = archive_status_by_batch.get(str(item["batch_id"]), "missing")
        if item["origin"] == "manual":
            item["evidence_status"] = "not_required"
        elif item["origin"] == "import":
            item["evidence_status"] = (
                "valid"
                if archive_status == "available" and has_linked_by_id.get(candidate_id)
                else "mismatch"
                if archive_status == "hash_mismatch"
                else "missing"
            )
        else:
            item["evidence_status"] = evidence_status(
                str(item["content"] or ""),
                source_texts_by_id.get(candidate_id, []),
            )

    values = list(candidates.values())
    if inp.evidence == "valid":
        values = [item for item in values if item["evidence_status"] == "valid"]
    elif inp.evidence == "invalid":
        values = [
            item
            for item in values
            if item["evidence_status"] in {"missing", "mismatch"}
        ]
    elif inp.evidence == "not_required":
        values = [item for item in values if item["evidence_status"] == "not_required"]

    binding = canonical_sha256(
        {
            "op": "candidate.list",
            "space_id": str(space["space_id"]),
            "projects": sorted(space_project_ids),
            "project_id": project_id,
            "batch_id": batch_id,
            "status": status_filter,
            "kind": inp.kind,
            "origin": inp.origin,
            "evidence": inp.evidence,
        }
    )
    offset = _decode_cursor(inp.cursor, binding, request_id)
    limit = inp.limit
    page_items = values[offset : offset + limit]
    next_cursor = (
        _encode_cursor(offset + limit, binding)
        if (offset + limit) < len(values)
        else None
    )
    return (
        200,
        {"items": page_items, "next_cursor": next_cursor},
        [_meter(request_id, attempt_id, "operation_completed_count", "call", "1")],
    )


async def op_candidate_confirm(
    tenant_app: FastAPI,
    *,
    space: dict[str, Any],
    candidate_id: str,
    target_project_id: str,
    request_id: str,
    attempt_id: str,
    raw_input: dict[str, Any],
) -> tuple[int, dict[str, Any], list[dict[str, Any]]]:
    """candidate.confirm：按版本校验候选并发布为真实记忆。"""
    inp = _parse_input(CandidateConfirmInput, raw_input, request_id)
    store = _store_of(tenant_app)
    space_project_ids = {str(pid) for pid in (space.get("project_ids") or [])}
    if target_project_id not in space_project_ids:
        raise GatewayContractError(
            status_code=403,
            code="PROJECT_SCOPE_DENIED",
            message="target_project_id is outside the memory space scope.",
            request_id=request_id,
        )
    if not store.has_project(target_project_id):
        raise GatewayContractError(
            status_code=422,
            code="PROJECT_NOT_FOUND",
            message="Choose an existing target project.",
            request_id=request_id,
        )

    with store.connect() as connection:
        connection.execute("BEGIN IMMEDIATE")
        row = connection.execute(
            """SELECT c.*, b.app_id, b.project_id AS batch_project_id, b.user_id,
                      b.raw_relpath, b.file_sha256
               FROM candidates c JOIN import_batches b ON b.id = c.batch_id
               WHERE c.id = ?""",
            (candidate_id,),
        ).fetchone()
        if row is None:
            raise GatewayContractError(
                status_code=404,
                code="CANDIDATE_NOT_FOUND",
                message="Candidate does not exist.",
                request_id=request_id,
            )
        candidate_project = str(row["target_project_id"] or row["batch_project_id"])
        if candidate_project not in space_project_ids:
            # 不属于当前空间：按不存在处理，避免泄露其他空间候选
            raise GatewayContractError(
                status_code=404,
                code="CANDIDATE_NOT_FOUND",
                message="Candidate does not exist in this space.",
                request_id=request_id,
            )
        if row["status"] == "confirmed":
            # 幂等复用已确认结果，不重复创建记忆、不重复计量 created_memory_count
            return (
                200,
                {
                    "candidate_id": candidate_id,
                    "status": "confirmed",
                    "revision": int(row["revision"]),
                    "memory_id": candidate_id,
                },
                [
                    _meter(
                        request_id,
                        attempt_id,
                        "operation_completed_count",
                        "call",
                        "1",
                    )
                ],
            )
        if row["status"] != "pending":
            raise GatewayContractError(
                status_code=409,
                code="CANDIDATE_NOT_REVIEWABLE",
                message=f"Candidate status is {row['status']}.",
                request_id=request_id,
            )
        if int(row["revision"]) != inp.revision:
            raise GatewayContractError(
                status_code=409,
                code="CANDIDATE_REVISION_CONFLICT",
                message=(
                    "Candidate changed since it was loaded. Refresh before reviewing."
                ),
                request_id=request_id,
            )
        kind = "profile" if inp.kind == "preference" else inp.kind
        existing_kind = "profile" if row["kind"] == "preference" else row["kind"]
        if (
            (row["memory_type"] == "episode" and kind != "episode")
            or (row["memory_type"] == "profile" and kind != existing_kind)
            or (row["origin"] == "manual" and kind != existing_kind)
        ):
            raise GatewayContractError(
                status_code=422,
                code="CANDIDATE_TYPE_MISMATCH",
                message=(
                    "Episode and Profile candidates must keep their EverOS memory type."
                ),
                request_id=request_id,
            )
        source_rows = connection.execute(
            """SELECT m.id AS message_id, m.batch_id, m.content, e.quote
               FROM candidate_evidence e
               JOIN normalized_messages m ON m.id = e.message_id
               WHERE e.candidate_id = ? AND m.batch_id = ?""",
            (candidate_id, row["batch_id"]),
        ).fetchall()
        archive_status = (
            "not_required"
            if row["origin"] == "manual"
            else archived_source_status(
                store.data_dir,
                store.evidence_dir,
                row["raw_relpath"],
                row["file_sha256"],
            )
        )
        source_texts = (
            [
                source["content"]
                for source in source_rows
                if source["quote"] and source["quote"] in source["content"]
            ]
            if archive_status == "available"
            else []
        )
        approved_content = (inp.content or row["content"]).strip()
        if row["origin"] == "manual":
            candidate_evidence_status = "not_required"
        elif row["origin"] == "import":
            candidate_evidence_status = (
                "valid"
                if archive_status == "available" and bool(source_rows)
                else "mismatch"
                if archive_status == "hash_mismatch"
                else "missing"
            )
        else:
            candidate_evidence_status = evidence_status(approved_content, source_texts)
        if (
            candidate_evidence_status not in {"valid", "not_required"}
            and not inp.confirm_as_manual
        ):
            raise GatewayContractError(
                status_code=422,
                code="EVIDENCE_INVALID",
                message=(
                    "A linked message and an unchanged archived source file "
                    "are required before publication."
                ),
                request_id=request_id,
            )
        if not approved_content:
            raise GatewayContractError(
                status_code=422,
                code="EMPTY_APPROVED_MEMORY",
                message="Approved memory content cannot be empty.",
                request_id=request_id,
            )

        publish_metadata: dict[str, Any] | None = None
        if row["memory_type"] != "atomic_fact":
            try:
                publish_metadata = json.loads(row["metadata_json"] or "{}")
            except (TypeError, ValueError) as exc:
                raise GatewayContractError(
                    status_code=422,
                    code="INVALID_CANDIDATE_METADATA",
                    message="Candidate extraction metadata is invalid.",
                    request_id=request_id,
                ) from exc
            if not isinstance(publish_metadata, dict):
                raise GatewayContractError(
                    status_code=422,
                    code="INVALID_CANDIDATE_METADATA",
                    message="Candidate extraction metadata is invalid.",
                    request_id=request_id,
                )
            if row["memory_type"] == "profile":
                item_meta = publish_metadata.get("item")
                if not isinstance(item_meta, dict):
                    raise GatewayContractError(
                        status_code=422,
                        code="INVALID_CANDIDATE_METADATA",
                        message="Profile candidate item is invalid.",
                        request_id=request_id,
                    )
                publish_metadata["item"] = {
                    **item_meta,
                    "description": approved_content,
                }

        revision = int(row["revision"]) + int(
            approved_content != row["content"] or kind != row["kind"]
        )
        manual_review = row["origin"] == "manual" or (
            inp.confirm_as_manual
            and candidate_evidence_status not in {"valid", "not_required"}
        )
        evidence_kind = "human_authored" if manual_review else "human_verified"
        valid_until = (
            (datetime.now(UTC) + timedelta(days=inp.validity_days)).isoformat()
            if inp.validity_days
            else None
        )
        cursor = connection.execute(
            """UPDATE candidates SET content = ?, kind = ?, revision = ?,
               status = 'publishing', evidence_kind = ?, external_use = ?,
               target_project_id = ?, validity_days = ?, valid_until = ?,
               updated_at = CURRENT_TIMESTAMP
               WHERE id = ? AND status = 'pending' AND revision = ?""",
            (
                approved_content,
                kind,
                revision,
                evidence_kind,
                inp.external_use,
                target_project_id,
                inp.validity_days,
                valid_until,
                candidate_id,
                inp.revision,
            ),
        )
        if cursor.rowcount != 1:
            current = connection.execute(
                "SELECT status, revision FROM candidates WHERE id = ?",
                (candidate_id,),
            ).fetchone()
            if current is None:
                raise GatewayContractError(
                    status_code=404,
                    code="CANDIDATE_NOT_FOUND",
                    message="Candidate does not exist.",
                    request_id=request_id,
                )
            if current["status"] != "pending":
                raise GatewayContractError(
                    status_code=409,
                    code="CANDIDATE_NOT_REVIEWABLE",
                    message=f"Candidate status is {current['status']}.",
                    request_id=request_id,
                )
            raise GatewayContractError(
                status_code=409,
                code="CANDIDATE_REVISION_CONFLICT",
                message=(
                    "Candidate changed since it was loaded. Refresh before reviewing."
                ),
                request_id=request_id,
            )
        batch = dict(row)

    # 调用 EverOS 发布已确认记忆（复用适配器边界）
    adapter = _adapter_of(tenant_app)
    scope = f"{batch['app_id']}/{target_project_id}/users/{batch['user_id']}"
    publish_kwargs: dict[str, Any] = {
        "memory_id": candidate_id,
        "scope": scope,
        "content": approved_content,
    }
    if batch["memory_type"] != "atomic_fact":
        publish_kwargs.update(
            memory_type=batch["memory_type"], metadata=publish_metadata
        )
    try:
        memory = await adapter.publish_approved(**publish_kwargs)
    except EverOSAdapterError as exc:
        # 发布失败回退为待审核并记录事件
        with store.connect() as connection:
            connection.execute(
                "UPDATE candidates SET status = 'pending', "
                "updated_at = CURRENT_TIMESTAMP "
                "WHERE id = ? AND status = 'publishing'",
                (candidate_id,),
            )
            connection.execute(
                "INSERT INTO import_events (id, batch_id, event_type) "
                "VALUES (?, ?, 'candidate_publish_failed')",
                (uuid.uuid4().hex, batch["batch_id"]),
            )
        raise GatewayContractError(
            status_code=503,
            code=exc.code,
            message=str(exc),
            retryable=True,
            request_id=request_id,
        ) from exc

    with store.connect() as connection:
        connection.execute("BEGIN IMMEDIATE")
        connection.execute(
            """UPDATE candidates SET status = 'confirmed', everos_memory_id = ?,
               origin = CASE WHEN ? THEN 'manual' ELSE origin END,
               updated_at = CURRENT_TIMESTAMP
               WHERE id = ? AND status = 'publishing'""",
            (memory.memory_id, manual_review, candidate_id),
        )
        connection.execute(
            """INSERT OR IGNORE INTO memories
               (id, everos_memory_id, namespace, kind, memory_type, status, revision,
                evidence_kind, external_use, origin, valid_until)
               VALUES (?, ?, ?, ?, ?, 'confirmed', ?, ?, ?, ?, ?)""",
            (
                candidate_id,
                memory.memory_id,
                target_project_id,
                kind,
                batch["memory_type"],
                int(memory.revision),
                evidence_kind,
                inp.external_use,
                "manual" if manual_review else batch["origin"],
                valid_until,
            ),
        )
        if manual_review and batch["origin"] != "manual":
            connection.execute(
                "INSERT INTO import_events (id, batch_id, event_type) "
                "VALUES (?, ?, 'candidate_marked_manual')",
                (uuid.uuid4().hex, batch["batch_id"]),
            )
        connection.execute(
            "INSERT INTO import_events (id, batch_id, event_type) "
            "VALUES (?, ?, 'candidate_confirmed')",
            (uuid.uuid4().hex, batch["batch_id"]),
        )
    decision = {
        "candidate_id": candidate_id,
        "status": "confirmed",
        # Vault 记忆库 id 即确认后的 memories.id（与 candidate_id 一致）
        "memory_id": candidate_id,
        "revision": revision,
    }
    return (
        200,
        decision,
        [
            _meter(request_id, attempt_id, "operation_completed_count", "call", "1"),
            _meter(request_id, attempt_id, "created_memory_count", "item", "1"),
        ],
    )


async def op_candidate_reject(
    tenant_app: FastAPI,
    *,
    space: dict[str, Any],
    candidate_id: str,
    request_id: str,
    attempt_id: str,
    raw_input: dict[str, Any],
) -> tuple[int, dict[str, Any], list[dict[str, Any]]]:
    """candidate.reject：按版本原子拒绝候选并递增 revision。"""
    inp = _parse_input(CandidateRejectInput, raw_input, request_id)
    store = _store_of(tenant_app)
    space_project_ids = {str(pid) for pid in (space.get("project_ids") or [])}
    with store.connect() as connection:
        connection.execute("BEGIN IMMEDIATE")
        row = connection.execute(
            """SELECT c.id, c.batch_id, c.revision, c.status,
                      c.target_project_id, b.project_id AS batch_project_id
               FROM candidates c JOIN import_batches b ON b.id = c.batch_id
               WHERE c.id = ?""",
            (candidate_id,),
        ).fetchone()
        if (
            row is None
            or str(row["target_project_id"] or row["batch_project_id"])
            not in space_project_ids
        ):
            raise GatewayContractError(
                status_code=404,
                code="CANDIDATE_NOT_FOUND",
                message="Candidate does not exist in this space.",
                request_id=request_id,
            )
        if int(row["revision"]) != inp.revision:
            raise GatewayContractError(
                status_code=409,
                code="CANDIDATE_REVISION_CONFLICT",
                message=(
                    "Candidate changed since it was loaded. Refresh before reviewing."
                ),
                request_id=request_id,
            )
        if row["status"] != "pending":
            raise GatewayContractError(
                status_code=409,
                code="CANDIDATE_NOT_REVIEWABLE",
                message=f"Candidate status is {row['status']}.",
                request_id=request_id,
            )
        cursor = connection.execute(
            """UPDATE candidates SET status = 'rejected', revision = revision + 1,
               updated_at = CURRENT_TIMESTAMP
               WHERE id = ? AND status = 'pending' AND revision = ?""",
            (candidate_id, inp.revision),
        )
        if cursor.rowcount != 1:
            current = connection.execute(
                "SELECT status, revision FROM candidates WHERE id = ?",
                (candidate_id,),
            ).fetchone()
            if current is None:
                raise GatewayContractError(
                    status_code=404,
                    code="CANDIDATE_NOT_FOUND",
                    message="Candidate does not exist.",
                    request_id=request_id,
                )
            if current["status"] != "pending":
                raise GatewayContractError(
                    status_code=409,
                    code="CANDIDATE_NOT_REVIEWABLE",
                    message=f"Candidate status is {current['status']}.",
                    request_id=request_id,
                )
            raise GatewayContractError(
                status_code=409,
                code="CANDIDATE_REVISION_CONFLICT",
                message=(
                    "Candidate changed since it was loaded. Refresh before reviewing."
                ),
                request_id=request_id,
            )
        connection.execute(
            "INSERT INTO import_events (id, batch_id, event_type) "
            "VALUES (?, ?, 'candidate_rejected')",
            (uuid.uuid4().hex, row["batch_id"]),
        )
    decision = {
        "candidate_id": candidate_id,
        "status": "rejected",
        "revision": inp.revision + 1,
        "memory_id": None,
    }
    return (
        200,
        decision,
        [_meter(request_id, attempt_id, "operation_completed_count", "call", "1")],
    )
